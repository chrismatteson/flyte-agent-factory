"""Is the seal enforced on this cluster right now? The harness's side of detection (design §9.1).

A NetworkPolicy is intent; whether the cluster enforces it is only known by trying. The probe launches a role
pod that runs the same self-check every role pod runs (`_seal_selfcheck`) and reads its verdict. Before that
it runs the **positive controls** from the unlabelled harness pod: each target the labelled pod must not
reach has to be reachable from here, or a "blocked" connect would only prove the target is down (a dead NAT,
a wrong IP, a timeout that is too short) and not that the policy works. A control that fails makes the
verdict `inconclusive`, which is treated exactly like `not-enforced`: sealed roles are refused.

The verdict is cached for `[seal] probe_ttl_s`. `require` is the gate a sealed project passes before its
author starts: unavailable blocks, it never degrades to an unsealed run (a benchmark role run unsealed has
no result worth keeping). The same verdict feeds the timeline row, the report's `seal` field and
`ops/operate.py status`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import socket
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from . import _profile, _seal_pod_spec, _seal_relay, _seal_role
from ._errors import REMOTE_ERRORS
from ._seal_channel import Launcher, PodHost
from ._seal_selfcheck import HostPort, Plan, Probes, SealUnavailable
from ._seal_spec import SealSpec

logger = logging.getLogger(__name__)

#: What a probe can meet short of a bug: the backend (every `flyte.errors` is a RuntimeError), the session
#: channel (`ChannelError` is one too), the network and files, and a plan or verdict that does not parse.
PROBE_ERRORS: tuple[type[Exception], ...] = (*REMOTE_ERRORS, LookupError)

ENFORCED = "enforced"
NOT_ENFORCED = "not-enforced"
INCONCLUSIVE = "inconclusive"

#: The probe's one role id; its logs go to a scratch directory that is removed after the probe.
PROBE_ROLE = "probe"
#: A control is a plain connect from the harness: as short as the pod's own, since a reachable target answers
#: at once and a longer wait would only slow the probe when something is wrong.
CONTROL_TIMEOUT_S = 3.0
#: Targets besides `_seal_role.BLOCKED_TARGETS` that the labelled pod must not reach: the model API's current
#: addresses and the Flyte control plane. A name that does not resolve here is left out (it cannot be
#: controlled); an address that resolves but cannot be connected to fails its control.
_NAMED_TARGETS = (HostPort("api.anthropic.com", 443), HostPort("flyte-http.flyte.svc", 8090))
_PROBE_SPEC = SealSpec(
    task_repo="https://probe.invalid/probe.git", base_sha="0" * 40, index_cutoff="1970-01-01T00:00:00Z"
)


class _Timeline(Protocol):
    def row(self, icon: str, text: str) -> None: ...


@dataclass(frozen=True)
class Result:
    """One probe outcome. `verdict` is `enforced`, `not-enforced` or `inconclusive`; `reason` says why not."""

    verdict: str
    reason: str
    checked_at: float
    checks: tuple[dict[str, Any], ...] = field(default=(), compare=False)

    @property
    def enforced(self) -> bool:
        """True only for a measured, enforced seal: `inconclusive` is not."""
        return self.verdict == ENFORCED

    @property
    def clock(self) -> str:
        """The check time as `HH:MMZ` for the timeline."""
        return datetime.fromtimestamp(self.checked_at, UTC).strftime("%H:%MZ")

    def build_report(self) -> dict[str, Any]:
        """Return the report's `seal` field: `{mechanism, verdict, reason, checked_at}`."""
        return {
            "mechanism": "pod",
            "verdict": self.verdict,
            "reason": self.reason,
            "checked_at": self.checked_at,
        }


async def _resolve(target: HostPort) -> list[HostPort]:
    """Return the IPv4 endpoints `target` names (itself for an address); none when it does not resolve."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            target.host, target.port, family=socket.AF_INET, type=socket.SOCK_STREAM
        )
    except OSError:
        return []
    return [HostPort(str(info[4][0]), target.port) for info in infos[:2]]


async def _collect_blocked_targets() -> list[HostPort]:
    """Return what a labelled pod must not reach: a public address, the model API, the control plane."""
    targets = list(_seal_role.BLOCKED_TARGETS)
    for named in _NAMED_TARGETS:
        targets += await _resolve(named)
    kube_host, kube_port = (
        os.environ.get("KUBERNETES_SERVICE_HOST"),
        os.environ.get("KUBERNETES_SERVICE_PORT"),
    )
    if kube_host and kube_port and kube_port.isdigit():
        targets.append(HostPort(kube_host, int(kube_port)))
    return targets


async def _open_canary() -> tuple[asyncio.Server, int]:
    """Listen on a free port no policy admits: a labelled pod that connects reached us off the relay port."""

    async def refuse(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    server = await asyncio.start_server(refuse, "0.0.0.0", 0)
    return server, int(server.sockets[0].getsockname()[1])


class SealProbe:
    """Positive controls, one probe pod, a cached verdict.

    `get_verdict`, `require` and `read_last_report` are the interface.

    The constructor's arguments are the seams tests (and the live test) replace: the launcher, the harness's
    connect and the plan. Production uses the defaults, which are `_seal_role`'s launcher (the Flyte child
    action `agent.py` installs), a real TCP connect and the plan `_seal_role.build_selfcheck_plan` builds.
    """

    def __init__(
        self,
        *,
        launcher: Launcher | None = None,
        connect: Callable[[str, int, float], bool] | None = None,
        plan: Callable[[], Awaitable[Plan]] | None = None,
        ttl_s: Callable[[], float] | None = None,
        clock: Callable[[], float] = time.time,
        session_timeout_s: float = _seal_role.SESSION_TIMEOUT_S,
        canary: bool = True,
    ) -> None:
        """Build a probe; every argument defaults to what production uses."""
        self._launcher = launcher
        self._connect = connect or Probes().connect
        self._plan = plan or self._build_default_plan
        self._ttl_s = ttl_s or (
            lambda: float(_seal_pod_spec.build_shape_from_profile(_profile.current()).probe_ttl_s)
        )
        self._clock = clock
        self._session_timeout_s = session_timeout_s
        # Off only in tests: a machine with no policy reaches its own canary, which is the point of it.
        self._canary = canary
        self._last: Result | None = None
        self._lock = asyncio.Lock()

    async def get_verdict(self, *, timeline: _Timeline, force: bool = False) -> Result:
        """Return the cached verdict, or probe when it is older than `probe_ttl_s` (or `force`).

        A fresh `enforced` verdict puts one timeline row (so once per TTL, not once per call); a refusal is
        the row `require` writes.
        """
        async with self._lock:
            last = self._last
            if not force and last is not None and self._clock() - last.checked_at < self._ttl_s():
                return last
            result = await self._run_probe()
            self._last = result
            if result.enforced:
                timeline.row("🔒", f"seal: enforced (pod, checked {result.clock})")
            return result

    async def require(self, timeline: _Timeline) -> Result:
        """Return the verdict when enforced; else say so on the timeline and raise `SealUnavailable`.

        An unenforced seal is not retried here: the next call within the TTL gets the cached refusal, and the
        operator fixes the cluster and re-runs the probe (`ops/probes/seal_pod.py`).
        """
        result = await self.get_verdict(timeline=timeline)
        if not result.enforced:
            timeline.row("🛑", f"seal: not enforced - {result.reason}; sealed roles refused")
            raise SealUnavailable(result.reason)
        return result

    def read_last_report(self) -> dict[str, Any]:
        """Return the report's `seal` field for the latest verdict; empty before any probe ran."""
        return self._last.build_report() if self._last is not None else {}

    def _finish(self, verdict: str, reason: str, checks: tuple[dict[str, Any], ...] = ()) -> Result:
        return Result(verdict, reason, self._clock(), checks)

    async def _build_default_plan(self) -> Plan:
        shape = _seal_pod_spec.build_shape_from_profile(_profile.current())
        credential = _seal_role.get_model_credential("claude")
        plan = _seal_role.build_selfcheck_plan(shape, _seal_role._collect_secret_values(credential, None))
        storage = next(
            (name for _, names in shape.host_aliases for name in names if name == "storage.googleapis.com"),
            "",
        )
        if storage:
            plan = replace(plan, storage=HostPort(storage, shape.storage_port))
        return replace(plan, blocked=await _collect_blocked_targets())

    async def _run_controls(self, plan: Plan, relay_host: str, canary_port: int) -> str:
        """Connect to every blocked target and the canary from here; return the first that fails, or ""."""
        targets = [*plan.blocked, *([HostPort(relay_host, canary_port)] if canary_port else [])]
        loop = asyncio.get_running_loop()
        reached = await asyncio.gather(
            *(loop.run_in_executor(None, self._connect, t.host, t.port, CONTROL_TIMEOUT_S) for t in targets)
        )
        failed = next((t for t, ok in zip(targets, reached, strict=True) if not ok), None)
        return f"{failed.host}:{failed.port}" if failed else ""

    async def _run_probe(self) -> Result:
        """Run the controls, then the probe pod; a failure to measure is not-enforced, with why.

        Anything but a verdict must refuse sealed roles, never escape `require` as an error a retry would
        run past, so every failure a probe can meet (`PROBE_ERRORS`: I/O, the backend, the channel, a bad
        plan) is `inconclusive` and says what it was. An error of another type is a bug: it propagates, and
        the sealed project it gates fails rather than running unsealed.
        """
        try:
            return await self._measure()
        except PROBE_ERRORS as exc:  # "could not measure", never a crash and never unsealed
            logger.exception("seal probe failed")
            return self._finish(INCONCLUSIVE, f"the probe failed: {type(exc).__name__}: {exc}")

    async def _measure(self) -> Result:
        try:
            plan = await self._plan()
            relay = _seal_relay.get_relay()
            await relay.ensure_started()
            canary, canary_port = await _open_canary() if self._canary else (None, 0)
        except OSError as exc:
            return self._finish(INCONCLUSIVE, f"the probe could not start its controls: {exc}")
        try:
            relay_host = relay.relay_url.removeprefix("http://").rsplit(":", 1)[0]
            failed = await self._run_controls(plan, relay_host, canary_port)
            if failed:
                # The target is down or unroutable from the harness too, so a blocked connect proves nothing.
                return self._finish(
                    INCONCLUSIVE, f"control failed: {failed} is not reachable from the harness"
                )
            return await self._run_pod(relay, replace(plan, canary_port=canary_port))
        finally:
            if canary is not None:
                canary.close()
                await canary.wait_closed()

    async def _run_pod(self, relay: _seal_relay.Relay, plan: Plan) -> Result:
        """Launch the probe role pod, read its self-check verdict over the session, and stop it."""
        launcher = self._launcher or _seal_role.launcher
        if launcher is None:
            return self._finish(INCONCLUSIVE, "no launcher for role pods is configured")
        log_dir = Path(tempfile.mkdtemp(prefix="sealprobe"))
        loop = asyncio.get_running_loop()
        session: asyncio.Future[Any] = loop.create_future()

        async def on_session(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, _: Any) -> None:
            session.set_result(PodHost(reader, writer))

        credential = _seal_role.get_model_credential("claude")
        claim = relay.register(
            _seal_relay.RelayRole(
                role_id=PROBE_ROLE,
                spec=_PROBE_SPEC,
                kind="probe",
                engine="claude",
                log_dir=log_dir,
                credential=credential,
                push_auth=None,
                bridge_dir=None,
                on_session=on_session,
            )
        )
        handle = None
        host = None
        try:
            handle = await launcher.launch(claim.relay_url, claim.claim_token)
            host = await _seal_role._wait_for_session(session, handle, self._session_timeout_s)
            verdict = await host.start(claim.key, plan.to_json())
        except SealUnavailable as exc:
            return self._finish(INCONCLUSIVE, f"the probe pod did not run: {exc.reason}")
        except PROBE_ERRORS as exc:  # "could not measure", never a crash
            logger.warning("seal probe pod failed: %s", exc)
            return self._finish(INCONCLUSIVE, f"the probe pod did not run: {type(exc).__name__}: {exc}")
        finally:
            if host is not None:
                await host.close()
            relay.unregister(PROBE_ROLE)
            if handle is not None:
                await _seal_role._stop_pod(handle)
            shutil.rmtree(log_dir, ignore_errors=True)
        checks = tuple(verdict.get("checks", ()))
        if verdict.get("enforced"):
            return self._finish(ENFORCED, "", checks)
        return self._finish(NOT_ENFORCED, str(verdict.get("reason", "")), checks)


#: The process's probe: what a sealed project's launch and the report read.
_PROBE = SealProbe()


async def get_verdict(*, timeline: _Timeline, force: bool = False) -> Result:
    """Return the cached verdict of this process's probe (see `SealProbe.get_verdict`)."""
    return await _PROBE.get_verdict(timeline=timeline, force=force)


async def require(timeline: _Timeline) -> Result:
    """Raise `SealUnavailable` unless the seal is enforced (see `SealProbe.require`)."""
    return await _PROBE.require(timeline)


class _FlushedTimeline(_Timeline, Protocol):
    async def flush(self, *, force: bool = False) -> None: ...


async def gate_project(timeline: _FlushedTimeline) -> None:
    """Refuse a sealed project unless the seal is enforced: unavailable blocks, never degrades.

    The refusal row and the report's `seal` field are the only place an operator sees why the run stopped, so
    the timeline is flushed before the `NonRecoverableError` (a role run unsealed voids a benchmark's result).
    """
    import flyte.errors

    try:
        await require(timeline)
    except SealUnavailable as exc:
        await timeline.flush(force=True)
        raise flyte.errors.NonRecoverableError(str(exc)) from exc


def read_last_report() -> dict[str, Any]:
    """Return the report's `seal` field; empty when this process has not probed."""
    return _PROBE.read_last_report()


__all__ = [
    "ENFORCED",
    "INCONCLUSIVE",
    "NOT_ENFORCED",
    "Result",
    "SealProbe",
    "SealUnavailable",
    "gate_project",
    "get_verdict",
    "read_last_report",
    "require",
]
