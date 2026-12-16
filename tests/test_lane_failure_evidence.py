import asyncio
from types import SimpleNamespace

import pytest
from flyteidl2.workflow import run_definition_pb2  # type: ignore[import-untyped]

from flyte_agent_factory import _lane_remote as remote


@pytest.mark.parametrize(
    ("code", "kind", "expected"),
    [
        ("QUEUED_TIMEOUT_EXCEEDED", 1, remote.Failure.QUEUE_TIMEOUT),
        ("MAX_RUNTIME_EXCEEDED", 1, remote.Failure.RUNTIME_TIMEOUT),
        ("OOMKilled", 1, remote.Failure.OOM),
        ("TaskInterruptedError", 1, remote.Failure.INTERRUPTED),
        ("unrecognized", 1, remote.Failure.UNKNOWN),
    ],
)
def test_failed_run_uses_sdk_error_info(monkeypatch, code, kind, expected):
    from flyte import remote as sdk_remote

    info = run_definition_pb2.ErrorInfo(code=code, kind=kind, message="failure")

    async def details():
        return SimpleNamespace(action_details=SimpleNamespace(error_info=info))

    async def get(*, name):
        return SimpleNamespace(phase="failed", details=SimpleNamespace(aio=details))

    monkeypatch.setattr(sdk_remote, "Run", SimpleNamespace(get=SimpleNamespace(aio=get)))
    observed = asyncio.run(remote.FlyteBackend().lookup("run"))
    assert observed.failure == expected


def test_queued_is_distinct_from_running(monkeypatch):
    from flyte import remote as sdk_remote

    async def get(*, name):
        return SimpleNamespace(phase="queued")

    monkeypatch.setattr(sdk_remote, "Run", SimpleNamespace(get=SimpleNamespace(aio=get)))
    assert asyncio.run(remote.FlyteBackend().lookup("run")).queued


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("QUEUED_TIMEOUT_EXCEEDED", remote.Failure.QUEUE_TIMEOUT),
        ("MAX_RUNTIME_EXCEEDED", remote.Failure.RUNTIME_TIMEOUT),
    ],
)
def test_failed_run_reads_root_action_error_when_run_details_carry_none(monkeypatch, code, expected):
    # Union leaves the run's details without error_info for a lane that timed out; only the root action's
    # details carry it (#190). Without it a capacity timeout read as an unknown, harness-fault failure.
    from flyte import remote as sdk_remote

    info = run_definition_pb2.ErrorInfo(code=code, kind=1, message="timed out")
    asked: list[tuple[str, str]] = []

    async def details():
        return SimpleNamespace(action_details=SimpleNamespace(error_info=None))

    async def get(*, name):
        return SimpleNamespace(phase="timed_out", details=SimpleNamespace(aio=details))

    async def action(*, run_name, name):
        asked.append((run_name, name))
        return SimpleNamespace(error_info=info)

    monkeypatch.setattr(sdk_remote, "Run", SimpleNamespace(get=SimpleNamespace(aio=get)))
    monkeypatch.setattr(sdk_remote, "ActionDetails", SimpleNamespace(get=SimpleNamespace(aio=action)))
    observed = asyncio.run(remote.FlyteBackend().lookup("lane-1"))
    assert observed.failure == expected
    assert asked == [("lane-1", "a0")]


def test_failed_run_without_any_error_info_is_unknown(monkeypatch):
    from flyte import remote as sdk_remote

    async def details():
        return SimpleNamespace(action_details=SimpleNamespace(error_info=None))

    async def get(*, name):
        return SimpleNamespace(phase="failed", details=SimpleNamespace(aio=details))

    async def action(*, run_name, name):
        raise RuntimeError("action details unavailable")

    monkeypatch.setattr(sdk_remote, "Run", SimpleNamespace(get=SimpleNamespace(aio=get)))
    monkeypatch.setattr(sdk_remote, "ActionDetails", SimpleNamespace(get=SimpleNamespace(aio=action)))
    assert asyncio.run(remote.FlyteBackend().lookup("lane-1")).failure == remote.Failure.UNKNOWN
