"""The two launchers of one request share the child-action concurrency limit (`LANE_CONCURRENCY`).

The cap is held in the request's durable admission record (`_lane_admission.Admission`), which the
production launcher's controller (`_lane_controller.Controller`) acquires before it submits a shard and
releases only on terminal evidence for that shard's child.
"""

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from flyte_agent_factory import _lane_admission, _lane_recovery, _lane_remote, _slow_lane
from tests.state_git import make_remote, make_store
from tests.test_lane_launcher import launch
from tests.test_lane_launcher import service as service

HEAD = "a" * 40


def _remote(name: str) -> _lane_recovery.RemoteExecution:
    return _lane_recovery.RemoteExecution(
        name, "project", "domain", "s3://bucket/tree", "s3://bucket/history", (), "pytest", "image"
    )


def _slot_is_free(store: object) -> bool:
    """Whether another lane of the request could take a slot under the fixture's cap of one now."""
    admission = _lane_admission.Admission(store, "request", 1, recover=True)  # type: ignore[arg-type]
    return admission.acquire("request", HEAD, "probe", 0, 1, "probe", _remote("probe"))


def test_permit_module_needs_no_project_dependencies():
    result = subprocess.run(
        [sys.executable, "-S", "-c", "import flyte_agent_factory._lane_permit"],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("cap, expected", [(1, 1), (None, 2)])
def test_separate_launchers_share_the_cap_and_default_remains_parallel(
    tmp_path: Path, cap: int | None, expected: int
):
    """Each launcher has its own clone of the state store; the cap still holds across the two."""
    repo = make_remote(tmp_path)
    fast = _lane_admission.Admission(make_store(tmp_path, remote=repo, name="fast"), "request", cap)
    slow = _lane_admission.Admission(
        make_store(tmp_path, remote=repo, name="slow"), "request", cap, recover=True
    )

    held = [
        fast.acquire("run", HEAD, "not slow", 0, 1, "fast", _remote("fast-0")),
        slow.acquire("run", HEAD, "slow", 0, 1, "slow", _remote("slow-0")),
    ]

    assert sum(held) == expected
    assert held[0], "the first launcher to ask always gets a slot"
    # The fast shard's child ends: its slot goes to the slow launcher, which now runs.
    fast.release(
        "run",
        HEAD,
        "not slow",
        0,
        1,
        "fast",
        terminal=_lane_recovery.TerminalEvidence(_remote("fast-0"), "succeeded"),
    )
    assert slow.acquire("run", HEAD, "slow", 0, 1, "slow", _remote("slow-0"))
    assert slow.list_owned("run", HEAD, "slow", "slow") == [(0, 1, _remote("slow-0"))]


@pytest.mark.parametrize("value", ["0", "-1", "abc", "1.5"])
def test_invalid_cap_is_rejected(service, tmp_path, monkeypatch, value):
    """The launcher refuses an invalid cap before it uploads or submits anything.

    `_capacity.parse_lane_concurrency` rejects it as a configuration error naming the variable: a setup
    outcome, never infrastructure, capacity or an uncapped run.
    """
    monkeypatch.setenv("AGENT_FACTORY_LANE_CONCURRENCY", value)

    code, record = launch(tmp_path)

    assert code not in (0, 69, 70) and record["outcome"] == "setup"
    assert "AGENT_FACTORY_LANE_CONCURRENCY" in record["reason"]
    assert "infrastructure" not in record["reason"]
    assert service.uploads == [] and service.sent == []


def test_permit_released_after_success(service, tmp_path):
    """With a cap of one, the fast lane's finished child frees the slot the slow lane then takes."""
    assert launch(tmp_path, ["-m", "not slow"])[0] == 0
    assert launch(tmp_path, ["-m", "slow"])[0] == 0

    assert len(service.sent) == 2
    assert _slot_is_free(service.store)


def test_a_shard_that_fails_frees_its_slot(service, tmp_path):
    """A child that fails (here: pytest exits 1 in it) has ended: its slot is free for the next lane."""
    service.codes = [1]
    assert launch(tmp_path, ["-m", "not slow"])[0] == 1
    service.codes = [0]
    assert launch(tmp_path, ["-m", "slow"])[0] == 0

    assert _slot_is_free(service.store)


def test_an_exception_in_flight_frees_the_slot_once_the_child_is_stopped(service, tmp_path):
    """An unexpected error while a shard's child runs stops that child and then frees its slot."""
    service.observations = [_lane_remote.Observation(_lane_remote.State.RUNNING)]
    result = tmp_path / "result.json"

    def fail_once_submitted() -> None:
        service.after_lookup = None
        raise ZeroDivisionError("unexpected")

    service.after_lookup = fail_once_submitted

    with pytest.raises(ZeroDivisionError):
        _slow_lane._run_remote(tmp_path / "junit.xml", ["-m", "not slow"], result=result)

    assert len(service.sent) == 1
    assert service.states[service.sent[0]].state == _lane_remote.State.ABORTED
    assert _slot_is_free(service.store)


def test_launcher_preserves_policy(monkeypatch):
    from flyte_agent_factory import _gate_tests

    monkeypatch.setenv("AGENT_FACTORY_LANE_CONCURRENCY", "2")
    assert _gate_tests._launcher_env()["AGENT_FACTORY_LANE_CONCURRENCY"] == "2"


@pytest.mark.parametrize("abort_confirmed", [True, False])
def test_interrupted_permit_is_not_reused(service, tmp_path, abort_confirmed):
    """A cancelled in-flight shard re-raises CancelledError; its slot is freed only once its child stopped.

    Owner direction 2026-12-06: fail-closed where a child may still be running: with the abort unconfirmed
    the slot stays held, so no other shard can take it while the child may run.
    """
    service.observations = [_lane_remote.Observation(_lane_remote.State.RUNNING)]
    if not abort_confirmed:
        service.abort_result = _lane_remote.Observation(_lane_remote.State.RUNNING)
    result = tmp_path / "result.json"
    knobs = _slow_lane.Knobs(1, 1, 300, 1100)

    async def run_and_cancel_in_flight() -> None:
        task = asyncio.current_task()
        assert task is not None

        def cancel_once_submitted() -> None:
            if service.sent and not task.cancelling():
                task.cancel()

        service.after_lookup = cancel_once_submitted
        await _slow_lane._run_lane(tmp_path / "junit.xml", ["-m", "not slow"], None, result, knobs)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_and_cancel_in_flight())

    assert len(service.sent) == 1
    assert json.loads(result.read_text())["outcome"] == "infrastructure"
    stopped = service.states[service.sent[0]].state == _lane_remote.State.ABORTED
    assert stopped is abort_confirmed
    assert _slot_is_free(service.store) is abort_confirmed


def test_a_killed_launchers_slot_does_not_block_the_next_run(service, tmp_path, monkeypatch):
    """A launcher that dies with its child unresolved leaves the slot held, as a SIGKILL would.

    The gate's next run of the same request reattaches to that child by name, finds it ended, frees the
    slot and reports its result; the slow lane then gets the slot. Nothing is submitted twice.
    """
    from flyte_agent_factory import _lane_controller

    service.observations = [_lane_remote.Observation(_lane_remote.State.UNKNOWN)]
    # The launcher's deadline passes with the child's state unknown: it ends holding the slot.
    service.after_lookup = lambda: monkeypatch.setattr(
        _lane_controller, "time", SimpleNamespace(time=lambda: 10**12)
    )
    code, record = launch(tmp_path, ["-m", "not slow"])
    assert code == 70 and record["outcome"] == "infrastructure"
    assert not _slot_is_free(service.store)

    service.after_lookup = None
    service.observations = []  # children submitted from here on succeed
    monkeypatch.setattr(_lane_controller, "time", time)
    service.states[service.sent[0]] = _lane_remote.Observation(_lane_remote.State.SUCCEEDED)
    assert launch(tmp_path, ["-m", "not slow"])[0] == 0
    assert launch(tmp_path, ["-m", "slow"])[0] == 0

    assert len(service.sent) == 2
    assert _slot_is_free(service.store)


def test_standalone_launcher_with_cap_needs_no_shared_scope(service, tmp_path, monkeypatch):
    """A capped launcher needs only its request's durable record: no permit directory or scope variable."""
    monkeypatch.delenv("AGENT_FACTORY_LANE_SCOPE", raising=False)

    code = _slow_lane._run_remote(None, [], result=tmp_path / "result.json", command=["fake"])

    assert code == 0 and len(service.sent) == 1
    assert _slot_is_free(service.store)
