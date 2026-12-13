"""The supervisor waits for a session, not an individual engine turn."""

import asyncio

import pytest

from flyte_agent_factory._codex_process import CodexAuthor


@pytest.mark.asyncio
async def test_codex_session_waits_through_idle_until_a_crash(tmp_path):
    process = CodexAuthor(thread_file=tmp_path / "thread", cwd=tmp_path, env={})
    waiter = asyncio.create_task(process.wait_for_exit())
    await asyncio.sleep(0)
    assert not waiter.done()
    process._returncode = 7
    assert await asyncio.wait_for(waiter, 2) == 7
