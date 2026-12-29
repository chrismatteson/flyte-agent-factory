"""Run one role (author, sub-agent, plain arm) sealed: relay, role pod, guard and record in one place.

`sealed_role` is the one thing every sealed launch goes through. It registers the role with this process's
relay (`_seal_relay`), launches the role's pod through a `Launcher`, reads the pod's self-check verdict over
the session channel (`_seal_channel`) and hands back a `SealedRole`: the environment to start the engine with,
the guard settings, and `spawn`, which starts the engine's processes *in the pod*. The work and the engine's
config dir are shipped into the pod on the first spawn (callers prepare them after `open`) and collected back
on exit, together with the engine's transcripts, which are copied into the record.

The author's pod outlives any one call (`AuthorRole`): it is opened by `ensure_open`, synced on a timer and
collected on close, and replaced when lost.

The pod is the only thing that ever runs the role. A pod whose self-check says it is not sealed is never
used: `SealUnavailable`, and nothing runs unsealed. Everything the pod sends back is untrusted (the channel
extracts it into a fresh staging directory); the record is written here and never shipped.

Also here: the caller's side of the record for a sub-agent (`register_subagent`, `merge_result`), and
`close_author_record`, the hook the DONE path calls before review.
"""

from __future__ import annotations

import asyncio
import contextlib
import glob
import hashlib
import json
import logging
import os
import shlex
import shutil
import tempfile
import urllib.parse
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import (
    _codex_auth,
    _profile,
    _seal_guard,
    _seal_model,
    _seal_pod_spec,
    _seal_record,
    _seal_relay,
    _secret_env,
    _union_identity,
    _workspace_archive,
)
from ._errors import REMOTE_ERRORS
from ._seal_channel import ChannelError, Launcher, LaunchHandle, PodHost, PodProcess
from ._seal_selfcheck import HostPort, Plan, SealUnavailable, Verdict
from ._seal_spec import SealSpec
from ._workspace_archive import UnsafeArchive

_log = logging.getLogger(__name__)

#: Where a clone's pushes point before the author's pod has a key. Once it has one, `_seal_session` re-routes
#: them to the relay's keyed push route (`_seal_git.set_push_route`).
PUSH_ROUTE = "http://127.0.0.1:8118/push/"
#: Turns off Codex's web search. `web_search` is Codex's own config key (`disabled`, `cached`, `indexed`,
#: `live`; checked against codex-cli 0.163: an unknown value is refused when the config loads), and it is
#: what `tools_off` means for a Codex role. Codex has no other tool that reaches the network by itself.
CODEX_TOOLS_OFF_ARGS = ("-c", 'web_search="disabled"')

#: `PATH` for the harness's own helper commands in the pod (the engine's `PATH` is its caller's).
_POD_PATH = "/usr/local/bin:/usr/bin:/bin"
#: How long a launched pod may take to dial the relay: a cold node pulls an image and may wait for capacity.
SESSION_TIMEOUT_S = 15 * 60
#: How long the pod gets to exit after BYE before it is cancelled.
EXIT_GRACE_S = 30.0
#: What a self-check blocks. The pod must not reach it: it is a public address nothing in the seal admits.
BLOCKED_TARGETS = (HostPort("1.1.1.1", 443),)
DNS_MUST_FAIL = "example.com"

#: The production launcher: importing `_seal_task` installs the child-action one; tests set the local one.
launcher: Launcher | None = None

#: What a sub-agent's `purpose` (a judge name, `planner`, ...) is recorded as; anything else is `subagent`.
_KIND_FOR_PURPOSE = {"delegate": "delegate", "judgement": "judge", "arbiter": "reviewer"}
_REVIEWER_PURPOSES = ("correctness", "completeness", "craft")


@dataclass
class SealedRole:
    """What a caller needs to start an engine sealed. Set `exit_code` before leaving the `with` block."""

    role_id: str
    env: dict[str, str]
    settings_extra: dict[str, Any]
    host: PodHost
    engine: str = "claude"
    exit_code: int | None = None
    role_dir: Path = field(default_factory=Path)
    #: The pod's `-c` options that point Codex at the relay (and turn its web search off); empty for Claude.
    codex_args: tuple[str, ...] = ()
    #: The pod's own guard hook log after collection, and where the record keeps its copy (`guard.pod.jsonl`).
    pod_guard_log: Path | None = None
    record_pod_guard_log: Path | None = None
    #: Roots shipped into the pod at the first spawn, and collected back at the end.
    roots: list[Path] = field(default_factory=list)
    #: Shipped with `roots` and never collected: what the harness runs from (the author's `PATH` directory)
    #: must not be replaced by what the pod returns.
    ship_only: list[Path] = field(default_factory=list)
    forbidden: list[str] = field(default_factory=list)
    #: Files of the harness's inside `roots` (a push token, a login): never shipped, and put back over the
    #: collected tree, so neither the pod's copy of them nor their absence replaces the harness's.
    keep: list[Path] = field(default_factory=list)
    #: What `sync` and the end of the role collect into, and from.
    record_root: Path = field(default_factory=Path)
    config_dir: Path | None = None
    #: Links the pod returned that were not extracted (absolute, or leaving their root), as collected paths.
    dropped: list[str] = field(default_factory=list)
    _shipped: bool = field(default=False, repr=False)
    _ship_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    #: One collect at a time: replies on the channel are not tagged, and two swaps would race.
    _collect_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    async def ensure_open(self) -> None:
        """Make sure the pod is up. A role `sealed_role` yielded is; the author's reopens a lost pod."""

    async def sync(self) -> None:
        """Collect the pod's roots now and replace the harness's copies, while the role keeps running.

        The author's DONE and its timer use it, so the preflight, the record and the checkpoint read what
        the pod holds. Nothing to collect before the first ship, or from a lost pod.
        """
        async with self._collect_lock:
            if self._shipped and not self.host.lost:
                await _collect_back(self, self.record_root, self.engine, self.config_dir)

    async def spawn(self, what: str, *argv: Any, **kwargs: Any) -> PodProcess:
        """Start `argv` in the pod and return a process the engine drivers use as an `asyncio` one.

        Takes `_unprivileged.spawn`'s arguments (`what`, the argv words, then `cwd`, `env`, `stdin`...) so it
        is a drop-in `spawner`, and also an argv list as one argument. `env` is filtered to what a pod may
        see (`_seal_channel.ENV_ALLOW`) and a value that holds a registered secret refuses the spawn. A
        `claude` command also gets the web tools taken away. What the pod has no use for is not accepted:
        a descriptor (`pass_fds`) would be a credential, so it is refused.
        """
        if len(argv) == 1 and isinstance(argv[0], (list, tuple)):
            argv = tuple(argv[0])
        words = [str(word) for word in argv]
        if kwargs.get("pass_fds"):
            raise ChannelError(
                f"{what}: a sealed spawn takes no file descriptors; the key is in its environment"
            )
        if words and Path(words[0]).name == "claude":
            words += _seal_guard.cli_deny_args()
        await self._ship_once()
        proc = await self.host.spawn(
            words,
            env=kwargs.get("env") or {},
            cwd=kwargs.get("cwd") or self.roots[0],
            files=kwargs.get("files"),
            extra_env=("SEAL_KEY", *kwargs.get("extra_env", ())),
        )
        if kwargs.get("stdin") == asyncio.subprocess.DEVNULL:
            proc.stdin.close()
        return proc

    async def read_file(self, path: Path) -> str:
        """Return the text of `path` in the pod ("" when it is not there): what an engine wrote with `-o`.

        The pod's files reach the harness only when the role closes, and some answers are needed before.
        """
        proc = await self.spawn(
            "reading a file from the role's pod",
            ["cat", str(path)],
            env={"PATH": _POD_PATH},
            cwd=self.roots[0],
        )
        out, _ = await proc.communicate()
        return out.decode(errors="replace") if proc.returncode == 0 else ""

    async def _ship_once(self) -> None:
        async with self._ship_lock:
            if not self._shipped:
                await self.host.ship(
                    [*self.roots, *self.ship_only],
                    skip=_workspace_archive.REGENERABLE,
                    forbidden=self.forbidden,
                )
                self._shipped = True

    def sync_guard_log(self) -> None:
        """Copy the pod's guard hook log into the record as `guard.pod.jsonl` (the harness writes the record).

        The relay's `guard.jsonl` is the authoritative log; this one is the role's own hook's, informational.
        A pod that returned nothing has none. A log the role replaced with a link or anything but a regular
        file is not followed: the record gets a line saying so.
        """
        pod, record = self.pod_guard_log, self.record_pod_guard_log
        if pod is None or record is None or not os.path.lexists(pod):
            return
        if not _seal_record.copy_regular(pod, record, pod.parent):
            record.write_text("guard log refused: the pod's log was not a regular file\n")


def kind_for(purpose: str) -> str:
    """Return the record kind of a sub-agent called for `purpose`."""
    if purpose in _KIND_FOR_PURPOSE:
        return _KIND_FOR_PURPOSE[purpose]
    if purpose in _REVIEWER_PURPOSES or purpose.endswith("-check"):
        return "reviewer"
    return "subagent"


def seal_flags(
    spec: SealSpec,
    engine: str,
    *,
    shape: _seal_pod_spec.PodShape | None = None,
    selfcheck: dict[str, Any] | None = None,
    probe: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the `seal` entry of a role's record: what protected it (design section 6).

    `selfcheck` is the pod's verdict (`enforced`, `checks`, `at`); until it is known the role is not sealed
    as far as the audit is concerned. `guard` names who judges the tool calls: the relay (always, from the
    model traffic) and, for Claude, the in-pod hook as well.
    """
    shape = shape or _seal_pod_spec.PodShape()
    return {
        "mechanism": "pod",
        "net": True,
        "tools_off": True,
        "record_outside": True,
        "guard": "relay+hook" if engine == "claude" else "relay",
        "selfcheck": selfcheck,
        "probe": probe,
        "pod": {
            "label": shape.egress_label,
            "service_account": shape.service_account,
            "runtime_class": shape.runtime_class,
        },
        "spec_sha256": spec.sha256(),
    }


CODEX_REFUSAL = "seal: codex cannot run sealed without holding its token"


class CodexSealRefused(SealUnavailable):
    """A sealed Codex role has no ChatGPT token for the relay to inject, it could only fail."""

    def __init__(self) -> None:
        # Not `SealUnavailable.__init__`: its "seal not enforced ... unsealed" wrapper would bury the message.
        RuntimeError.__init__(self, CODEX_REFUSAL)
        self.reason = CODEX_REFUSAL


def _codex_has_token() -> bool:
    # The same errors `_collect_secret_values` treats as "no credential yet".
    try:
        return bool(get_model_credential("codex")().bearer)
    except (RuntimeError, ValueError, LookupError, AttributeError, OSError):
        return False


def get_model_credential(engine: str) -> Callable[[], _seal_model.Credential]:
    """Return what the relay calls, per model request, for the real credential of `engine`.

    Read from this (harness) process's environment each time, so a refreshed token is seen. The role never
    holds it: the pod has the role's key, and the relay swaps this in.
    """

    def read_claude_credential() -> _seal_model.Credential:
        token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
        if not token:
            raise RuntimeError("no Claude setup-token available for the sealed role ([secrets] claude_token)")
        return _seal_model.Credential(token)

    def read_codex_credential() -> _seal_model.Credential:
        raw = os.environ.get(_secret_env.CODEX_TOKEN_ENV_VAR, "").strip()
        if not raw:
            raise RuntimeError("no Codex credential available for the sealed role")
        if not _codex_auth.is_login(raw):
            return _seal_model.Credential(raw)
        tokens = json.loads(raw).get("tokens") or {}
        return _seal_model.Credential(str(tokens.get("access_token", "")), str(tokens.get("account_id", "")))

    return read_codex_credential if engine == "codex" else read_claude_credential


def _collect_secret_values(
    credential: Callable[[], _seal_model.Credential], push_auth: Callable[[], str] | None
) -> list[str]:
    """Return the harness's secret values a pod must never hold: the credential, the push token, the env's."""
    values = [
        os.environ.get(name, "") for name in _secret_env.list_credential_names(os.environ, _profile.current())
    ]

    def omit_push_auth() -> str:
        return ""

    reads: list[Callable[[], str]] = [
        lambda: credential().bearer,
        lambda: credential().account_id,
        push_auth or omit_push_auth,
    ]
    for read in reads:
        # No credential yet is not this function's error: the relay says so.
        with contextlib.suppress(RuntimeError, ValueError, LookupError, AttributeError, OSError):
            values.append(read())
    return sorted({value for value in values if len(value) >= 8})


def build_selfcheck_plan(shape: _seal_pod_spec.PodShape, secret_values: Sequence[str]) -> Plan:
    """Return what a role pod verifies about itself: no route out, no secret it was not given, no DNS.

    With `[seal] dns = "cluster"` the policy admits kube-dns, so a resolving name is expected and not checked.
    """
    names = _secret_env.list_credential_names(os.environ, _profile.current())
    return Plan(
        blocked=list(BLOCKED_TARGETS),
        dns_must_fail=DNS_MUST_FAIL if shape.dns == "none" else "",
        expected_identity=shape.expected_identity,
        secret_names=sorted(names),
        platform_names=sorted(set(_union_identity.INJECTED_VARS) & set(names)),
        secret_sha256=sorted({hashlib.sha256(v.encode()).hexdigest() for v in secret_values}),
    )


def _collect(root: Path, role_id: str, engine: str, config_dir: Path | None) -> None:
    role_dir = _seal_record.role_paths(root, role_id).dir
    if config_dir is None:
        return
    if engine == "codex":
        _seal_record.collect_codex(config_dir, role_dir)
    else:
        _seal_record.collect_claude(config_dir, role_dir)


def _check_record_apart(root: Path, shipped_roots: Sequence[Path | str]) -> None:
    """Refuse a shipped root that holds the record: the record is never sent to the pod."""
    record = root.resolve()
    for shipped in shipped_roots:
        top = Path(shipped).resolve()
        if record.is_relative_to(top):
            raise RuntimeError(
                f"the record root {record} is inside the shipped root {top}; the record never goes to a pod"
            )


def _expand_forbidden(forbidden_paths: Sequence[str]) -> list[str]:
    """Return the existing paths the forbidden globs name, for the ship filter and the log.

    The guard still matches the globs themselves (a path created later is denied and recorded), and the
    ship filter matches the globs too; this is the readable list, and a `**` over a big tree is cut at the
    directory.
    """
    found = sorted({p for pattern in forbidden_paths for p in glob.glob(pattern, recursive=True)})
    # Sorted, so a directory comes before what is below it.
    kept: list[str] = []
    for path in found:
        if not any(os.path.isdir(d) and path.startswith(d.rstrip("/") + "/") for d in kept):
            kept.append(path)
    return kept


def build_guard_hook_settings(
    guard_dir: Path, spec: SealSpec, role_id: str, workdir_roots: Sequence[Path | str]
) -> dict[str, Any]:
    """Return the in-pod hook's settings: it tells the model "denied"; the relay's guard is the record."""
    config = _seal_guard.write_config(
        guard_dir / "guard.json",
        task_project=spec.task_project,
        forbidden_paths=spec.forbidden_paths,
        local_roots=[str(p) for p in workdir_roots],
        guard_log=guard_dir / "guard.jsonl",
        role_id=role_id,
    )
    settings = _seal_guard.settings_extra(config)
    # The pod runs the same image: the package is where it is here. The role could rewrite all of this, which
    # is why the hook is advice.
    package_parent = str(Path(__file__).resolve().parent.parent)
    for entry in settings["hooks"]["PreToolUse"]:
        for hook in entry["hooks"]:
            hook["command"] = f"PYTHONPATH={shlex.quote(package_parent)} {hook['command']}"
    return settings


def _put_back_kept(keep: Sequence[Path], target: Path, staged: Path) -> None:
    """Put the harness's own paths (`keep`) under `target` into `staged`, over what the pod returned there.

    A file or a directory: the pod was never sent a forbidden path, so what it returns is its own idea of
    it (nothing, or what it wrote there), and swapping that in would delete the harness's copy.
    """
    for path in keep:
        if not path.is_relative_to(target):
            continue
        copy = staged / path.relative_to(target)
        if copy.is_dir() and not copy.is_symlink():
            shutil.rmtree(copy)
        else:
            copy.unlink(missing_ok=True)
        if path.is_symlink():
            continue
        if path.is_dir():
            shutil.copytree(path, copy, symlinks=True)
        elif path.is_file():
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, copy)


def _swap_in(staged: Path, target: Path) -> None:
    """Replace `target` with `staged` (what the pod returned); an absent `staged` leaves an empty `target`.

    The new tree is first brought next to `target` (the staging dir may be on another file system) and
    renamed into place, so a reader (the supervisor's git, running while the author's timer syncs) finds a
    whole tree, or none for the length of two renames, never a half-copied one.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    incoming, old = (target.with_name(f".{target.name}.{tag}") for tag in ("incoming", "replaced"))
    for leftover in (incoming, old):
        shutil.rmtree(leftover, ignore_errors=True)
    if staged.exists():
        shutil.move(str(staged), str(incoming))
    else:
        incoming.mkdir()
    if target.exists() or target.is_symlink():
        target.rename(old)
    incoming.rename(target)
    shutil.rmtree(old, ignore_errors=True)


async def _wait_for_session(
    session: asyncio.Future[PodHost], handle: LaunchHandle, timeout_s: float
) -> PodHost:
    """Return the pod's session, or raise `SealUnavailable` when the pod exits or never dials."""
    gone = asyncio.ensure_future(handle.wait())
    try:
        waiting: set[asyncio.Future[Any]] = {session, gone}
        done, _ = await asyncio.wait(waiting, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED)
        if session in done:
            return session.result()
        if gone in done:
            try:
                code = gone.result()
            except REMOTE_ERRORS as exc:  # the child action failed: evicted, preempted, image not pulled
                raise SealUnavailable(
                    f"the role pod failed before it opened its session: {type(exc).__name__}: {exc}"
                ) from exc
            raise SealUnavailable(f"the role pod exited {code} before it opened its session")
        raise SealUnavailable(f"the role pod did not open its session within {timeout_s:g}s")
    finally:
        if not gone.done():
            gone.cancel()


@contextlib.asynccontextmanager
async def sealed_role(
    spec: SealSpec,
    record_root: Path,
    role_id: str,
    kind: str,
    engine: str,
    *,
    workdir_roots: Sequence[Path | str],
    push_auth: Callable[[], str] | None = None,
    config_dir: Path | None = None,
    parent: str = "",
    action: str = "",
    bridge_dir: Path | None = None,
    launcher: Launcher | None = None,
    shape: _seal_pod_spec.PodShape | None = None,
    plan: Plan | None = None,
    session_timeout_s: float = SESSION_TIMEOUT_S,
    guard: tuple[Path, dict[str, Any]] | None = None,
    into: SealedRole | None = None,
    ship_only: Sequence[Path] = (),
    keep: Sequence[Path] = (),
    on_note: Callable[[str], Awaitable[None]] | None = None,
    prepare: Callable[[_seal_relay.Claim], None] | None = None,
) -> AsyncIterator[SealedRole]:
    """Seal a role for the length of the `async with` block, or raise `SealUnavailable` when it cannot be.

    `config_dir` is Claude's `CLAUDE_CONFIG_DIR` or Codex's `CODEX_HOME`; its transcripts are copied into
    the record on exit, however the block ends. A role the caller registered before launching it (the
    usual case for a sub-agent) is not registered again. `bridge_dir` turns on the relay's bridge routes
    (the author's). `launcher` defaults to this module's (importing `_seal_task` sets the production one).

    The author's pod is opened again after a loss, and its caller holds the role before the pod exists, so:
    `guard` is the hook's directory and settings the caller made (they are baked into the engine's settings
    file, and are the caller's to delete); `into` is the role object to fill rather than a new one;
    `ship_only` and `keep` are the role's fields of those names; `on_note` is the relay's hook; and `prepare`
    is called with the claim once the pod passed its self-check, before anything is shipped (the push URL
    carries the key, which exists only now).
    """
    use = launcher or globals()["launcher"]
    if use is None:
        raise SealUnavailable("no launcher for role pods is configured")
    # Claude's missing token is tolerated (the relay answers 502); Codex's is refused before any pod.
    if engine == "codex" and not _codex_has_token():
        raise CodexSealRefused
    shape = shape or _seal_pod_spec.build_shape_from_profile(_profile.current())
    root = Path(record_root)
    roots = [Path(p) for p in workdir_roots]
    if config_dir is not None:
        # The pod is shipped this path whole, so it must exist; the engine would create it anyway.
        config_dir.mkdir(parents=True, exist_ok=True)
        roots.append(config_dir)
    _check_record_apart(root, roots)
    paths = _seal_record.role_paths(root, role_id)
    if not (paths.dir / "role.json").is_file():
        _seal_record.register(
            root,
            role_id,
            kind,
            engine=engine,
            parent=parent,
            action=action,
            seal=seal_flags(spec, engine, shape=shape),
        )
    # The pod's guard hook config and log: shipped and collected like the work, never part of the record.
    guard_dir, settings = guard or (Path(tempfile.mkdtemp(prefix="sealg")), {})
    if guard is None and engine == "claude":
        settings = build_guard_hook_settings(guard_dir, spec, role_id, workdir_roots)
    roots.append(guard_dir)

    credential = get_model_credential(engine)
    secret_values = _collect_secret_values(credential, push_auth)
    relay = _seal_relay.get_relay()
    await relay.ensure_started()
    session: asyncio.Future[PodHost] = asyncio.get_running_loop().create_future()

    async def on_session(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter, _: _seal_relay.RelayRole
    ) -> None:
        session.set_result(PodHost(reader, writer, secrets=secret_values))

    relay_role = _seal_relay.RelayRole(
        role_id=role_id,
        spec=spec,
        kind=kind,
        engine=engine,
        log_dir=paths.dir,
        credential=credential,
        push_auth=push_auth,
        bridge_dir=bridge_dir,
        on_note=on_note,
        on_session=on_session,
        guard_config={
            "task_project": spec.task_project,
            "forbidden_paths": list(spec.forbidden_paths),
            "local_roots": [str(p) for p in workdir_roots],
        },
        work_dir=str(workdir_roots[0]) if workdir_roots else "",
    )
    claim = relay.register(relay_role)
    handle: LaunchHandle | None = None
    host: PodHost | None = None
    role: SealedRole | None = None
    failure: BaseException | None = None
    collect_error: Exception | None = None
    collected = False
    try:
        handle = await use.launch(claim.relay_url, claim.claim_token)
        host = await _wait_for_session(session, handle, session_timeout_s)
        plan = plan or build_selfcheck_plan(shape, secret_values)
        verdict = Verdict.from_json(await host.start(claim.key, plan.to_json()))
        selfcheck = {**verdict.to_json(), "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
        _seal_record.set_seal(root, role_id, seal_flags(spec, engine, shape=shape, selfcheck=selfcheck))
        if relay_role.claim_reused:
            raise SealUnavailable("the role's claim was presented twice; the attempt is aborted")
        if not verdict.enforced:
            raise SealUnavailable(verdict.reason)
        if prepare is not None:
            await asyncio.to_thread(prepare, claim)
        role = SealedRole(
            role_id=role_id,
            env=_build_role_env(spec, engine, claim.relay_url, claim.key, bridge=bridge_dir is not None),
            settings_extra=settings,
            host=host,
            engine=engine,
            role_dir=paths.dir,
            codex_args=_build_codex_args(claim.relay_url) if engine == "codex" else (),
            record_pod_guard_log=paths.dir / "guard.pod.jsonl",
            roots=roots,
            ship_only=list(ship_only),
            forbidden=[*_expand_forbidden(spec.forbidden_paths), *(str(path) for path in keep)],
            keep=list(keep),
            record_root=root,
            config_dir=config_dir,
        )
        if into is not None:
            # The caller keeps this object across pods; what it filled in for an earlier pod is replaced.
            into.__dict__.update(role.__dict__)
            role = into
        yield role
    except BaseException as exc:
        failure = exc
        if role is not None and role.exit_code is None:
            role.exit_code = 1
        raise
    finally:
        # Whatever happened: bring back what the pod holds, stop it, kill the key, then write the record.
        # The record and the scratch dir come last, in their own `finally`, whatever the teardown raised.
        try:
            if role is not None and role._shipped and host is not None and not host.lost:
                try:
                    async with role._collect_lock:
                        collected = await _collect_back(role, root, engine, config_dir)
                except (ChannelError, UnsafeArchive, OSError) as exc:
                    collect_error = exc
            if host is not None:
                await host.close()
            relay.unregister(role_id)
            if handle is not None:
                await _stop_pod(handle)
            if not collected:  # a pod that never ran, or was lost: the harness's own copy is all there is
                _collect(root, role_id, engine, config_dir)
        finally:
            if guard is None:
                shutil.rmtree(guard_dir, ignore_errors=True)
            exit_code = (
                role.exit_code
                if role is not None and role.exit_code is not None
                else int(failure is not None)
            )
            _finish(root, role_id, exit_code if collect_error is None else 1)
        if collect_error is not None and failure is None:
            raise collect_error


def _note_dropped(role: SealedRole, root: Path, dropped: list[str]) -> None:
    """Log the unsafe links the collect left out, and keep them in the role's record as `collect.dropped`."""
    if not dropped:
        return
    role.dropped = sorted({*role.dropped, *(f"/{name}" for name in dropped)})
    _log.warning("sealed role %s: not collected, unsafe links: %s", role.role_id, ", ".join(role.dropped))
    role_dir = _seal_record.role_paths(root, role.role_id).dir
    if role_dir.is_dir():
        (role_dir / "collect.dropped").write_text("\n".join(role.dropped) + "\n")


async def _collect_back(role: SealedRole, root: Path, engine: str, config_dir: Path | None) -> bool:
    """Collect the pod's roots into a staging dir, copy the record's share out, then replace our copies.

    Transcripts and the pod's guard log come from the staged copy (what came out of the pod, extracted by the
    channel with the untrusted filter); the roots then replace the harness's own. The guard dir is scratch.
    """
    staging = Path(tempfile.mkdtemp(prefix="seal-collect-"))
    try:
        dropped: list[str] = []
        await role.host.collect(role.roots, staging=staging, dropped=dropped)
        _note_dropped(role, root, dropped)
        staged = {root_: staging / str(root_).lstrip("/") for root_ in role.roots}
        role.pod_guard_log = staged[role.roots[-1]] / "guard.jsonl"
        role.sync_guard_log()
        _collect(root, role.role_id, engine, staged[config_dir] if config_dir is not None else None)
        for target in role.roots[:-1]:
            _put_back_kept([*role.keep, *map(Path, role.forbidden)], target, staged[target])
            _swap_in(staged[target], target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return True


async def _stop_pod(handle: LaunchHandle) -> None:
    """Let the pod exit after BYE; cancel it when it does not.

    A pod that itself failed (evicted, preempted, image not pulled) makes `wait` raise: it is only logged,
    since a stopped pod is all this wants, and the role's own outcome is already decided.
    """
    try:
        await asyncio.wait_for(handle.wait(), EXIT_GRACE_S)
    except TimeoutError:  # before REMOTE_ERRORS: a TimeoutError is an OSError
        await handle.cancel()
    except REMOTE_ERRORS as exc:
        _log.warning("%s: %s", type(exc).__name__, exc)


def _build_role_env(
    spec: SealSpec, engine: str, relay_url: str, key: str, *, bridge: bool = False
) -> dict[str, str]:
    """Return the environment a sealed engine process starts with: the relay, and the key as its token.

    `bridge` (the author's): the bridge CLIs reach the supervisor through the relay's bridge routes.
    """
    index = f"{relay_url}/k/{key}/index/simple/"
    env = {
        "UV_INDEX_URL": index,
        "PIP_INDEX_URL": index,
        "UV_EXCLUDE_NEWER": spec.index_cutoff,
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    if bridge:
        env["AGENT_FACTORY_BRIDGE_RELAY"] = f"{relay_url}/k/{key}/bridge"
    if engine == "claude":
        env |= {"ANTHROPIC_BASE_URL": relay_url, "CLAUDE_CODE_OAUTH_TOKEN": key}
    else:
        env["SEAL_KEY"] = key
    return env


def _build_codex_args(relay_url: str) -> tuple[str, ...]:
    """Return Codex's options for the relay as its model provider (the key is in `SEAL_KEY`), search off."""
    base_url = f"{relay_url}/codex"
    fields = f'name="sealed",base_url="{base_url}",env_key="SEAL_KEY",wire_api="responses"'
    provider = f"model_providers.sealed={{{fields}}}"
    return (*CODEX_TOOLS_OFF_ARGS, "-c", 'model_provider="sealed"', "-c", provider)


def _finish(root: Path, role_id: str, exit_code: int) -> None:
    """Write `end.json` for the role, replacing one an earlier close wrote."""
    _seal_record.role_paths(root, role_id).end.unlink(missing_ok=True)
    _seal_record.finish(root, role_id, exit_code)


#: How often the author's work is collected into the project pod while its session runs (design section 4.2).
AUTHOR_SYNC_S = 300.0


@dataclass
class AuthorRole(SealedRole):
    """The author's role: the project holds it from `begin` on, and its pod comes and goes under it.

    `sealed_role` is a block one task enters and leaves; the author's pod outlives any one call and is
    replaced when it is lost, so `ensure_open` enters `sealed_role` on this object (`into=self`) and keeps
    the block open until `close`. The key, the relay address and the host change with each pod; the
    engine's argv and environment are read from the role after `ensure_open`.
    """

    host: PodHost = field(default=None, repr=False)  # type: ignore[assignment]  # set once a pod is open
    #: `sealed_role`'s arguments, fixed at `begin`.
    open_args: dict[str, Any] = field(default_factory=dict, repr=False)
    sync_every_s: float = AUTHOR_SYNC_S
    _stack: contextlib.AsyncExitStack | None = field(default=None, repr=False)
    _timer: asyncio.Task[None] | None = field(default=None, repr=False)
    _open_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    async def spawn(self, what: str, *argv: Any, **kwargs: Any) -> PodProcess:
        """As `SealedRole.spawn`; refused while no pod is open (the caller forgot `ensure_open`)."""
        if self.host is None:
            raise ChannelError(f"{what}: the author's pod is not open")
        return await super().spawn(what, *argv, **kwargs)

    async def ensure_open(self) -> None:
        """Launch the author's pod unless one is up; a lost pod is closed first and replaced.

        The new pod is shipped the harness's copy of the work as of the last sync. Raises what `sealed_role`
        raises (`SealUnavailable` when the pod cannot be sealed).
        """
        async with self._open_lock:
            if self._stack is not None and not self.host.lost:
                return
            await self._close_pod()
            stack = contextlib.AsyncExitStack()
            await stack.enter_async_context(
                sealed_role(**self.open_args, into=self, on_note=self.collect_before_note)
            )
            self._stack = stack
            self._timer = asyncio.create_task(self._sync_every())

    async def close(self) -> None:
        """Collect the work and the transcripts, stop the pod and the relay's role. Idempotent."""
        async with self._open_lock:
            await self._close_pod()

    async def collect_before_note(self, message: str) -> None:
        """Collect the work before a DONE note is recorded, so the supervisor reads it fresh (relay hook)."""
        # Imported here: `_supervise_support` imports `_seal_session`, which imports this module.
        from . import _supervise_support

        if _supervise_support._declares_done(message):
            await self.sync()

    async def _close_pod(self) -> None:
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)
        stack, self._stack = self._stack, None
        if stack is not None:
            if self.host.lost:
                self.exit_code = 1  # a lost pod is a failed run of this role, not a clean end
            await stack.aclose()

    async def _sync_every(self) -> None:
        while True:
            await asyncio.sleep(self.sync_every_s)
            try:
                await self.sync()
            except (ChannelError, UnsafeArchive, OSError) as exc:
                # The next tick tries again; a lost pod is noticed by the session's own restart path.
                _log.warning("the author's periodic sync failed: %s", exc)


def close_author_record(record_root: Path, config_dir: Path, role: SealedRole | None = None) -> None:
    """Copy the author's transcripts (and pod guard log, from `role`) into its role dir; (re)write `end.json`.

    Called from the DONE path before review, and again when the project ends: the author's session is
    still running at DONE, so each call records what exists then. The audit is added next to this call.
    """
    root = Path(record_root)
    paths = _seal_record.role_paths(root, "author")
    if role is not None:
        role.sync_guard_log()
    engine = json.loads((paths.dir / "role.json").read_text())["engine"]
    _collect(root, "author", engine, Path(config_dir))
    _finish(root, "author", 0)


# --- the caller's side of a sub-agent ---------------------------------------------------------- #


def register_subagent(
    spec: SealSpec, record_root: Path, kind: str, engine: str, *, action: str = "", parent: str = "author"
) -> str:
    """Register a sub-agent's role before it is launched, and return its id.

    There is no dir yet: a role whose bundle never comes back stays this way, which is how the audit sees
    a lost sub-agent as incomplete.
    """
    role_id = _seal_record.new_role_id(kind)
    _seal_record.register(
        record_root,
        role_id,
        kind,
        engine=engine,
        parent=parent,
        action=action,
        seal=seal_flags(spec, engine),
        create_dir=False,
    )
    return role_id


async def fetch_bundle(out: Any, dest: Path) -> None:
    """Download only the `.seal-record/` part of a sub-agent's returned `Dir` into `dest`.

    The rest of the `Dir` is a whole workspace, and a caller that wants it (a delegate) downloads it on its
    own: a reviewer's result is never downloaded at all.
    """
    marker = f"/{_seal_record.BUNDLE_DIR}/"
    async for file in out.walk(recursive=True):
        path = urllib.parse.unquote(str(file.path))
        if marker not in path:
            continue
        target = Path(dest) / _seal_record.BUNDLE_DIR / path.split(marker, 1)[1]
        target.parent.mkdir(parents=True, exist_ok=True)
        await file.download(str(target))


def merge_result(downloaded: Path, record_root: Path) -> list[str]:
    """Merge the `.seal-record/` inside a downloaded sub-agent result into the project's record."""
    return _seal_record.merge(downloaded, record_root)
