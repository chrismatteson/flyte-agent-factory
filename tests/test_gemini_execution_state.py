import asyncio
import json

import pytest

from flyte_agent_factory._bridge import _write_atomic
from flyte_agent_factory._gemini import GeminiProcess


@pytest.mark.asyncio
async def test_execution_state_is_durable_before_launch(tmp_path, monkeypatch):
    from flyte_agent_factory import _unprivileged

    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_spawn(*args, **kwargs):
        entered.set()
        await release.wait()
        raise OSError("spawn failed")

    monkeypatch.setattr(_unprivileged, "spawn", blocked_spawn)
    path = tmp_path / "pending.json"
    process = GeminiProcess(cwd=tmp_path, env={}, pending_file=path)
    task = asyncio.create_task(process.submit("first"))
    await entered.wait()
    restored = GeminiProcess(cwd=tmp_path, env={}, pending_file=path)
    assert restored._execution == ["unstarted"]
    release.set()
    with pytest.raises(OSError, match="spawn failed"):
        await task


def test_old_or_mismatched_journal_is_ambiguous(tmp_path):
    path = tmp_path / "pending.json"
    path.write_text(json.dumps(["first"]))
    process = GeminiProcess(cwd=tmp_path, env={}, pending_file=path)
    assert process._execution == ["unknown"]
    process._execution = ["unstarted"]
    process._save_pending()
    path.write_text(json.dumps(["different"]))
    restored = GeminiProcess(cwd=tmp_path, env={}, pending_file=path)
    assert restored._execution == ["unknown"]


@pytest.mark.asyncio
async def test_running_turn_is_recorded_as_started(tmp_path):
    path = tmp_path / "pending.json"
    process = GeminiProcess(cwd=tmp_path, env={}, command="/bin/sleep", pending_file=path)
    await process.submit("first")
    restored = GeminiProcess(cwd=tmp_path, env={}, pending_file=path)
    assert restored._execution == ["started"]
    await process.stop(grace=0.1)


def test_interrupted_state_write_does_not_reuse_old_state(tmp_path, monkeypatch):
    from flyte_agent_factory import _gemini

    path = tmp_path / "pending.json"
    process = GeminiProcess(cwd=tmp_path, env={}, pending_file=path)
    process._queued = ["first"]
    process._execution = ["unstarted"]
    process._save_pending()
    write = _write_atomic
    calls = 0

    def interrupted_write(path, value):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError("interrupted")
        write(path, value)

    monkeypatch.setattr(_gemini, "_write_atomic", interrupted_write)
    process._execution[0] = "started"
    with pytest.raises(OSError, match="interrupted"):
        process._save_pending()
    restored = GeminiProcess(cwd=tmp_path, env={}, pending_file=path)
    assert restored._execution == ["unknown"]
