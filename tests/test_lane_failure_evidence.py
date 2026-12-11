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
