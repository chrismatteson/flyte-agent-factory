import asyncio
from typing import Any, cast

import pytest

from flyte_agent_factory import (
    _author,
    _claude_worker,
    _context_guard,
    _engine,
    _session_setup,
    _subagent_run,
)


@pytest.mark.asyncio
async def test_registered_adapter_starts_without_provider_branch(monkeypatch):
    class Adapter:
        async def start(self, **kwargs):
            return kwargs["model"]

    monkeypatch.setitem(_engine.ADAPTERS, "third", Adapter())
    result: Any = await _engine.start_author(
        "third", candidates=[], timeline=None, model="chosen", effort="", grant_env={}, stop=asyncio.Event()
    )
    assert result == "chosen"


def test_unknown_adapter_is_rejected():
    with pytest.raises(ValueError, match="unknown engine"):
        _engine.adapter("missing")


@pytest.mark.asyncio
async def test_claude_start_is_cancelled_when_stopped(monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def start_session(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(_author, "_start_session", start_session)
    monkeypatch.setattr(_session_setup, "_export_runtime_env", lambda: {})
    monkeypatch.setattr(_session_setup, "_session_env", lambda env: env)
    monkeypatch.setattr(_context_guard, "session_env", lambda: {})
    stop = asyncio.Event()
    task = asyncio.create_task(
        _engine.start_author(
            "claude", candidates=[], timeline=None, model="", effort="", grant_env={}, stop=stop
        )
    )
    await started.wait()
    stop.set()
    process = await task
    assert cancelled.is_set()
    assert not await process.submit("message")


@pytest.mark.asyncio
async def test_codex_start_passes_session_options(monkeypatch):
    expected = object()
    seen: dict[str, Any] = {}

    def start(timeline, **kwargs):
        seen.update(timeline=timeline, **kwargs)
        return expected

    monkeypatch.setattr(_author, "_start_codex_author", start)
    process = await _engine.start_author(
        "codex",
        candidates=[],
        timeline="timeline",
        model="model",
        effort="high",
        grant_env={"A": "B"},
        stop=asyncio.Event(),
    )
    assert process is expected
    assert seen == {"timeline": "timeline", "model": "model", "effort": "high", "extra_env": {"A": "B"}}


@pytest.mark.asyncio
async def test_worker_dispatch_uses_registered_adapter(monkeypatch):
    class Adapter:
        async def run_worker(self, **kwargs):
            return kwargs["brief"]

    monkeypatch.setitem(_engine.ADAPTERS, "third", Adapter())
    assert await _engine.run_worker("third", brief="worker task") == "worker task"


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex"])
async def test_worker_adapters_forward_session_options(monkeypatch, engine):
    seen = {}

    async def runner(**kwargs):
        seen.update(kwargs)
        return "answer"

    monkeypatch.setattr(_subagent_run, "_run_codex_session", runner)
    monkeypatch.setattr(_claude_worker, "run", runner)
    options = dict(
        work="work",
        base="base",
        bridge_dir="bridge",
        brief="brief",
        sealed=None,
        role="build",
        model="model",
        effort="high",
        answer_only=False,
        verdict_followup=True,
        max_turns=80,
        partial_base="partial",
    )
    assert await _engine.run_worker(engine, **options) == "answer"
    assert seen["brief"] == "brief"
    assert seen["role"] == "build"
    assert seen["verdict_followup"] is True
    if engine == "claude":
        assert seen["max_turns"] == 80
        assert seen["partial_base"] == "partial"


@pytest.mark.asyncio
async def test_claude_worker_is_owned_by_adapter(monkeypatch):
    seen = {}

    async def run(**kwargs):
        seen.update(kwargs)
        return "finished"

    monkeypatch.setattr(_claude_worker, "run", run)
    options = dict(
        work="work",
        base="base",
        bridge_dir="bridge",
        brief="task",
        sealed=None,
        role="build",
        model="model",
        effort="high",
        answer_only=False,
        verdict_followup=True,
        max_turns=10,
        partial_base="partial",
    )
    assert await _engine.run_worker("claude", **options) == "finished"
    assert seen == options


@pytest.mark.asyncio
async def test_third_engine_session_uses_adapter_for_delivery_resume_and_stop(tmp_path):
    from flyte_agent_factory._author_session import AuthorSession

    class Process:
        returncode = None
        limit_hit_at = None

    class Adapter:
        def __init__(self):
            self.messages = []
            self.stopped = False

        async def send(self, process, text, *, label=""):
            self.messages.append((text, label))
            return True

        async def resume(self, process, text, *, label=""):
            self.messages.append((text, label))
            return True

        async def stop(self, process, *, grace=20.0):
            self.stopped = True

    adapter = Adapter()
    session = AuthorSession(cast(Any, Process()), tmp_path / "pending.json", adapter=cast(Any, adapter))
    assert await session.submit("first", label="direction")
    session.pause()
    assert await session.submit("queued")
    await session.resume("continue", label="reset")
    await session.stop()
    assert adapter.messages == [("first", "direction"), ("continue\n\nqueued", "reset")]
    assert session.pending == []
    assert adapter.stopped


@pytest.mark.asyncio
async def test_third_engine_refused_resume_keeps_pending_messages(tmp_path):
    from flyte_agent_factory._author_session import AuthorSession

    class Process:
        returncode = None
        limit_hit_at = None

    class Adapter:
        async def resume(self, process, text, *, label=""):
            return False

    pending = tmp_path / "pending.json"
    session = AuthorSession(cast(Any, Process()), pending, adapter=cast(Any, Adapter()))
    session.pause()
    await session.submit("queued")
    await session.resume("continue")
    restored = AuthorSession(cast(Any, Process()), pending, adapter=cast(Any, Adapter()))
    assert session._paused
    assert restored.pending == ["queued"]


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex"])
async def test_adapter_preserves_interrupted_messages(tmp_path, engine):
    from flyte_agent_factory._author_session import AuthorSession

    class Process:
        returncode = None
        limit_hit_at = None
        _held = [("held", "direction")]
        _queued = ["interrupted", "held"]
        _queue_lock = asyncio.Lock()

        def _save_pending(self):
            pass

    process: Any = Process()
    session = AuthorSession(process, tmp_path / "pending.json", adapter=_engine.adapter(engine))
    session.pending = ["later"]
    await _engine.adapter(engine).preserve_interrupted(session, "interrupted")
    restored = AuthorSession(process, tmp_path / "pending.json")
    assert restored.pending == ["interrupted", "held", "later"]
    assert not (process._held if engine == "claude" else process._queued)


def test_coordinator_process_rearms_underlying_process_after_limit():
    class Process:
        _submitted_since_limit = False

    process = Process()
    coordinator = _engine.CoordinatorProcess(cast(Any, process), _engine.adapter("claude"))
    coordinator._submitted_since_limit = True
    assert process._submitted_since_limit is True


def test_author_session_rearms_underlying_process_after_limit(tmp_path):
    from flyte_agent_factory._author_session import AuthorSession

    class Process:
        _submitted_since_limit = False

    process = Process()
    session = AuthorSession(cast(Any, process), tmp_path / "pending.json")
    session._submitted_since_limit = True
    assert process._submitted_since_limit is True


@pytest.mark.asyncio
async def test_coordinator_process_uses_adapter_for_delivery_resume_and_stop():
    class Process:
        _submitted_since_limit = False

    class Adapter:
        def __init__(self):
            self.calls = []

        async def send(self, process, text, *, label=""):
            self.calls.append(("send", process, text, label))
            return True

        async def resume(self, process, text, *, label=""):
            self.calls.append(("resume", process, text, label))
            return True

        async def stop(self, process, *, grace=None):
            self.calls.append(("stop", process, grace))

    process = Process()
    adapter = Adapter()
    coordinator = _engine.CoordinatorProcess(cast(Any, process), cast(Any, adapter))
    assert await coordinator.submit("direction", label="inbox")
    assert await coordinator.resume("continue", label="reset")
    coordinator._submitted_since_limit = True
    await coordinator.stop(grace=3)
    assert process._submitted_since_limit
    assert adapter.calls == [
        ("send", process, "direction", "inbox"),
        ("resume", process, "continue", "reset"),
        ("stop", process, 3),
    ]


@pytest.mark.asyncio
async def test_claude_worker_passes_token_by_fd_and_answer_instruction(tmp_path, monkeypatch):
    import os

    from flyte_agent_factory import _auth, _unprivileged

    token = "test-worker-token"
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", token)
    monkeypatch.delenv(_auth.TOKEN_IN_ENV_VAR, raising=False)
    seen: dict[str, Any] = {}

    class Process:
        returncode = 0

        async def communicate(self):
            return b"garbage", b""

    async def spawn(description, *argv, **kwargs):
        seen.update(argv=argv, env=kwargs["env"])
        assert token not in kwargs["env"].values()
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in kwargs["env"]
        assert os.read(kwargs["pass_fds"][0], 1024).decode() == token
        return Process()

    async def summary(*args, **kwargs):
        return "answer"

    monkeypatch.setattr(_unprivileged, "spawn", spawn)
    monkeypatch.setattr(_subagent_run, "_claude_summary", summary)
    result = await _engine.ClaudeAdapter().run_worker(
        work=tmp_path,
        base=tmp_path / "base",
        bridge_dir=tmp_path / "bridge",
        brief="task",
        sealed=None,
        role="",
        model="",
        effort="",
        answer_only=True,
        verdict_followup=False,
        max_turns=10,
        partial_base="",
    )
    assert result == "answer"
    assert "Your final message is your entire answer" in seen["argv"][2]
