"""`_seal_probe`: positive controls, the probe pod's verdict, the TTL cache, and what each outcome surfaces.

The probe pod is the real entry as a local subprocess (`seal_relay`). This sandbox has no NetworkPolicy, so a
"blocked" target is made so by construction: a closed local port is unreachable to the pod (enforced), a
listening one is reachable (not enforced). Whether a cluster really enforces its policy is the live test's job
(`ops/probes/seal_pod.py`).
"""

import asyncio
import json
import socket
from types import SimpleNamespace
from typing import Any

import flyte.errors
import pytest

from flyte_agent_factory import _factory_status, _seal_probe, _seal_session, _timeline
from flyte_agent_factory._seal_selfcheck import HostPort, Plan, Probes, SealUnavailable
from tests._seal_fakes import CLAUDE_CREDENTIAL, SPEC, FailingLauncher, local_launcher


class Rows:
    """A timeline that only records its rows."""

    def __init__(self) -> None:
        self.rows: list[tuple[str, str]] = []

    def row(self, icon: str, text: str) -> None:
        self.rows.append((icon, text))


class CountingLauncher:
    """The local launcher, counting launches."""

    def __init__(self) -> None:
        self.launched = 0
        self._local = local_launcher()

    async def launch(self, relay_url: str, claim: str) -> Any:
        self.launched += 1
        return await self._local.launch(relay_url, claim)


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", CLAUDE_CREDENTIAL)


def probe_for(
    blocked: list[HostPort], *, launcher=None, connect=None, clock=None, ttl_s=3600.0, canary=False
):
    """A probe whose plan asks the pod to find `blocked` unreachable and nothing else of the network."""

    async def plan() -> Plan:
        return Plan(blocked=blocked, sa_token_path="/nonexistent/token")

    return _seal_probe.SealProbe(
        launcher=launcher or CountingLauncher(),
        connect=connect or (lambda host, port, timeout: True),
        plan=plan,
        ttl_s=lambda: ttl_s,
        clock=clock or Clock(),
        session_timeout_s=60,
        canary=canary,
    )


async def test_a_blocked_target_the_pod_cannot_reach_is_enforced(seal_relay):
    rows = Rows()
    result = await probe_for([HostPort("127.0.0.1", free_port())]).get_verdict(timeline=rows)
    assert (result.verdict, result.reason, result.enforced) == ("enforced", "", True)
    assert rows.rows == [("🔒", f"seal: enforced (pod, checked {result.clock})")]
    assert result.clock.endswith("Z") and len(result.clock) == 6


async def test_a_blocked_target_the_pod_reaches_is_not_enforced_with_that_reason(seal_relay):
    async with await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        probe = probe_for([HostPort("127.0.0.1", port)], connect=Probes().connect)
        result = await probe.get_verdict(timeline=Rows())
    assert result.verdict == "not-enforced"
    assert result.reason == f"blocked 127.0.0.1:{port}: reachable from a pod that must have no route"


async def test_a_failed_positive_control_is_inconclusive_and_launches_no_pod(seal_relay):
    launcher = CountingLauncher()
    target = HostPort("127.0.0.1", free_port())
    probe = probe_for([target], launcher=launcher, connect=lambda host, port, timeout: port != target.port)
    result = await probe.get_verdict(timeline=Rows())
    assert result.verdict == "inconclusive" and not result.enforced
    assert result.reason == f"control failed: 127.0.0.1:{target.port} is not reachable from the harness"
    assert launcher.launched == 0


async def test_the_harness_also_controls_the_canary_the_pod_must_not_reach(seal_relay):
    seen: list[tuple[str, int]] = []

    def connect(host: str, port: int, timeout: float) -> bool:
        seen.append((host, port))
        return True

    probe = probe_for([HostPort("127.0.0.1", free_port())], connect=connect, canary=True)
    result = await probe.get_verdict(timeline=Rows())
    (_, blocked_port), (canary_host, canary_port) = seen
    assert canary_host == "127.0.0.1" and canary_port not in (blocked_port, seal_relay.port)
    # No policy here, so the local pod reaches the canary: the probe names it, as it would on a cluster.
    assert result.reason == f"blocked 127.0.0.1:{canary_port}: reachable from a pod that must have no route"


async def test_a_pod_that_fails_is_inconclusive_and_logs_no_traceback(seal_relay, caplog):
    class Evicted:
        """Fails the way a child action does: `wait` raises, whenever it is asked."""

        async def launch(self, relay_url: str, claim: str) -> Any:
            handle = await FailingLauncher().launch(relay_url, claim)
            handle._proc.kill()
            return handle

    result = await probe_for([HostPort("127.0.0.1", free_port())], launcher=Evicted()).get_verdict(
        timeline=Rows()
    )
    assert result.verdict == "inconclusive"
    assert result.reason == (
        "the probe pod did not run: the role pod failed before it opened its session: "
        "RuntimeError: child action failed: pod evicted"
    )
    assert not [r for r in caplog.records if r.exc_info]
    assert not seal_relay._entries


async def test_a_pod_that_cannot_be_launched_is_inconclusive(seal_relay):
    class Broken:
        async def launch(self, relay_url: str, claim: str) -> Any:
            raise RuntimeError("no capacity")

    result = await probe_for([HostPort("127.0.0.1", free_port())], launcher=Broken()).get_verdict(
        timeline=Rows()
    )
    assert result.verdict == "inconclusive"
    assert result.reason == "the probe pod did not run: RuntimeError: no capacity"
    assert not seal_relay._entries  # the probe's role is unregistered however it ended


async def test_the_verdict_is_cached_for_the_ttl_and_force_probes_again(seal_relay):
    launcher, clock, rows = CountingLauncher(), Clock(), Rows()
    probe = probe_for([HostPort("127.0.0.1", free_port())], launcher=launcher, clock=clock, ttl_s=100)
    first = await probe.get_verdict(timeline=rows)
    clock.now += 99
    assert await probe.get_verdict(timeline=rows) is first
    assert launcher.launched == 1
    await probe.get_verdict(timeline=rows, force=True)
    assert launcher.launched == 2
    clock.now += 100
    await probe.get_verdict(timeline=rows)
    assert launcher.launched == 3
    # One "enforced" row per probe that ran, none for a cached answer.
    assert len(rows.rows) == 3


async def test_require_refuses_with_the_reason_and_one_timeline_row(seal_relay):
    async with await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        probe = probe_for([HostPort("127.0.0.1", port)], connect=Probes().connect)
        rows = Rows()
        with pytest.raises(SealUnavailable) as refused:
            await probe.require(rows)
    reason = f"blocked 127.0.0.1:{port}: reachable from a pod that must have no route"
    assert refused.value.reason == reason
    assert rows.rows == [("🛑", f"seal: not enforced - {reason}; sealed roles refused")]


async def test_require_returns_the_verdict_when_enforced(seal_relay):
    result = await probe_for([HostPort("127.0.0.1", free_port())]).require(Rows())
    assert result.enforced


async def test_last_is_the_reports_seal_field(seal_relay):
    probe = probe_for([HostPort("127.0.0.1", free_port())], clock=Clock())
    assert probe.read_last_report() == {}
    await probe.get_verdict(timeline=Rows())
    assert probe.read_last_report() == {
        "mechanism": "pod",
        "verdict": "enforced",
        "reason": "",
        "checked_at": 1_000_000.0,
    }


def test_the_timeline_report_carries_the_seal_field(monkeypatch):
    monkeypatch.setattr(_seal_probe, "read_last_report", lambda: {"mechanism": "pod", "verdict": "enforced"})
    assert _timeline._Timeline().snapshot()["seal"] == {"mechanism": "pod", "verdict": "enforced"}
    monkeypatch.setattr(_seal_probe, "read_last_report", lambda: {})
    assert _timeline._Timeline().snapshot()["seal"] is None


def test_report_seal_fields_mirror_the_report_and_survive_a_garbled_one():
    seal = {
        "mechanism": "pod",
        "verdict": "not-enforced",
        "reason": "blocked 1.1.1.1:443: reachable",
        "checked_at": 5,
    }
    assert _factory_status.report_seal_fields({"seal": seal}) == {"seal": seal}
    garbled: list[dict[str, Any]] = [
        {},
        {"seal": None},
        {"seal": "yes"},
        {"seal": {}},
        {"seal": {"verdict": ""}},
    ]
    for data in garbled:
        assert _factory_status.report_seal_fields(data) == {"seal": None}


def test_the_status_line_is_verdict_and_reason():
    seal = {"verdict": "not-enforced", "reason": "blocked 1.1.1.1:443: reachable"}
    assert _factory_status.format_seal_line(seal) == "seal: not-enforced (blocked 1.1.1.1:443: reachable)"
    assert _factory_status.format_seal_line({"verdict": "enforced", "reason": ""}) == "seal: enforced"
    assert _factory_status.format_seal_line(None) == ""


def test_operate_status_prints_the_seal_line_for_a_sealed_project(monkeypatch, capsys):
    from tests.test_operate import operate

    run = SimpleNamespace(name="r1", phase="ActionPhase.RUNNING", url="u")
    seal = {
        "mechanism": "pod",
        "verdict": "inconclusive",
        "reason": "control failed: 1.1.1.1:443",
        "checked_at": 1,
    }
    monkeypatch.setattr(operate, "_conditions", lambda name: [])
    monkeypatch.setattr(operate.remote.Run, "get", staticmethod(lambda name: run))
    monkeypatch.setattr(operate._factory_base, "report_html", lambda r: "page")
    monkeypatch.setattr(operate._dashboard, "from_report", lambda page: {"seal": seal})
    operate.status(SimpleNamespace(run="r1", report=0))
    assert "seal: inconclusive (control failed: 1.1.1.1:443)" in capsys.readouterr().out
    monkeypatch.setattr(operate._dashboard, "from_report", lambda page: {"seal": None})
    operate.status(SimpleNamespace(run="r1", report=0))
    assert "seal:" not in capsys.readouterr().out


async def test_a_sealed_project_is_refused_before_its_author_starts_when_the_seal_is_not_enforced(
    tmp_path, monkeypatch
):
    from flyte_agent_factory import agent
    from tests.test_codex_author import project as project_fixture

    rig = project_fixture.__wrapped__(tmp_path, monkeypatch)  # type: ignore[attr-defined]  # the raw fixture
    reason = "blocked 1.1.1.1:443: reachable from a pod that must have no route"

    class NotEnforced:
        async def require(self, timeline: Any) -> None:
            timeline.row("🛑", f"seal: not enforced - {reason}; sealed roles refused")
            raise SealUnavailable(reason)

    begun: list[str] = []
    monkeypatch.setattr(_seal_probe, "_PROBE", NotEnforced())
    monkeypatch.setattr(_seal_session, "begin", lambda *a, **k: begun.append("begin"))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fresh-token")
    with pytest.raises(flyte.errors.NonRecoverableError, match="seal not enforced: " + reason):
        await agent.project.func("brief", browser=False, seal=SPEC.to_json())
    assert begun == [] and rig.seen["started"] == []


@pytest.mark.parametrize("error", [RuntimeError("no credential"), ValueError("bad plan"), KeyError("x")])
async def test_any_failure_of_the_probe_is_inconclusive_with_its_reason_and_require_refuses(
    seal_relay, error
):
    async def plan() -> Plan:
        raise error

    probe = _seal_probe.SealProbe(
        launcher=CountingLauncher(), plan=plan, clock=Clock(), session_timeout_s=60, canary=False
    )
    rows = Rows()
    with pytest.raises(SealUnavailable, match=type(error).__name__):
        await probe.require(rows)
    result = probe.read_last_report()
    assert result["verdict"] == "inconclusive" and type(error).__name__ in result["reason"]
    assert rows.rows[-1][0] == "🛑"


async def test_a_refused_sealed_project_flushes_the_report_with_the_refusal_and_the_seal_field(
    tmp_path, monkeypatch, seal_relay
):
    from flyte_agent_factory import agent
    from tests.test_codex_author import project as project_fixture

    project_fixture.__wrapped__(tmp_path, monkeypatch)  # type: ignore[attr-defined]  # the raw fixture
    # The real probe, whose pod reaches the target: not enforced, so `require` raises after its row.
    async with await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]

        async def reachable() -> Plan:
            return Plan(blocked=[HostPort("127.0.0.1", port)], sa_token_path="/nonexistent/token")

        monkeypatch.setattr(
            _seal_probe,
            "_PROBE",
            _seal_probe.SealProbe(
                launcher=CountingLauncher(),
                connect=Probes().connect,
                plan=reachable,
                clock=Clock(),
                session_timeout_s=60,
                canary=False,
            ),
        )
        flushed: list[dict[str, Any]] = []
        timeline = _timeline._Timeline()  # the rig's own instance, whose `flush` it has stubbed out

        async def spy(*, force: bool = False) -> None:
            if force:
                flushed.append(timeline.snapshot())

        monkeypatch.setattr(timeline, "flush", spy)
        monkeypatch.setattr(_seal_session, "begin", lambda *a, **k: None)
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fresh-token")
        with pytest.raises(flyte.errors.NonRecoverableError, match="127.0.0.1"):
            await agent.project.func("brief", browser=False, seal=SPEC.to_json())
    report = flushed[-1]
    assert report["seal"]["verdict"] == "not-enforced" and f"127.0.0.1:{port}" in report["seal"]["reason"]
    assert "seal: not enforced" in json.dumps(report)
