import asyncio
import time
from types import SimpleNamespace
from typing import cast

import flyte.errors
import pytest

from flyte_agent_factory import (
    _author,
    _gemini,
    _gemini_runtime,
    _meter,
    _pins,
    _session_config,
    _state,
    _timeline,
    _usage,
)


@pytest.mark.parametrize(
    "outcome", [_gemini_runtime.Outcome.DISABLED, _gemini_runtime.Outcome.BAD_CREDENTIAL]
)
def test_startup_refusal_excludes_gemini_and_records_route(monkeypatch, outcome):
    records = []
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("gemini", "claude"))
    monkeypatch.setattr(_author, "_author_meter", lambda engine: None)
    monkeypatch.setattr(_pins, "author_pin", lambda: _pins.Pin("gemini", False, "engine input"))
    monkeypatch.setattr(_usage, "_record_route", lambda decision, timeline: records.append(decision))
    decision = _author._gemini_startup_route(_gemini.GeminiUnavailable("refused", outcome), None)
    assert decision.engine == "claude"
    assert "gemini refused" in decision.reason
    assert records == [decision]


@pytest.mark.parametrize("hard", [True, False])
@pytest.mark.parametrize("meter", [None, "stale"])
def test_startup_limit_uses_real_reset_and_pin(monkeypatch, hard, meter):
    now = time.time()
    reset = now + 3600
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("gemini", "claude"))
    stale = _meter.Meter("gemini", "old", now - 100000, limit_noted_at=now - 100000)
    monkeypatch.setattr(
        _author, "_author_meter", lambda engine: stale if engine == "gemini" and meter else None
    )
    monkeypatch.setattr(_pins, "author_pin", lambda: _pins.Pin("gemini", hard, "engine input"))
    monkeypatch.setattr(_usage, "_record_route", lambda decision, timeline: None)
    refusal = _gemini.GeminiUnavailable("limited", _gemini_runtime.Outcome.RATE_LIMITED, retry_at=reset)
    decision = _author._gemini_startup_route(refusal, None)
    assert decision.engine == (None if hard else "claude")
    candidate = next(c for c in decision.candidates if c.engine == "gemini")
    assert candidate.usable_at == reset
    if hard:
        assert decision.retry_at == reset


def test_startup_limit_without_reset_still_excludes_gemini(monkeypatch):
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("gemini", "claude"))
    monkeypatch.setattr(_author, "_author_meter", lambda engine: None)
    monkeypatch.setattr(_pins, "author_pin", lambda: _pins.Pin("gemini", False, "input"))  # soft: may move
    monkeypatch.setattr(_usage, "_record_route", lambda decision, timeline: None)
    refusal = _gemini.GeminiUnavailable("limited", _gemini_runtime.Outcome.RATE_LIMITED)
    decision = _author._gemini_startup_route(refusal, None)
    assert decision.engine == "claude"
    assert next(c for c in decision.candidates if c.engine == "gemini").usable_at is None


def test_startup_limit_does_not_shorten_existing_reset(monkeypatch):
    now = time.time()
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("gemini",))
    monkeypatch.setattr(
        _author, "_author_meter", lambda _: _meter.Meter("gemini", "test", now, limited_until=now + 7200)
    )
    monkeypatch.setattr(_pins, "author_pin", lambda: _pins.Pin("gemini", True, "direction"))
    monkeypatch.setattr(_usage, "_record_route", lambda decision, timeline: None)
    refusal = _gemini.GeminiUnavailable("limited", _gemini_runtime.Outcome.RATE_LIMITED, retry_at=now + 3600)
    assert _author._gemini_startup_route(refusal, None).retry_at == now + 7200


def test_hard_pin_keeps_disabled_gemini_from_fallback(monkeypatch):
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("gemini", "claude"))
    monkeypatch.setattr(_author, "_author_meter", lambda engine: None)
    monkeypatch.setattr(_pins, "author_pin", lambda: _pins.Pin("gemini", True, "direction"))
    monkeypatch.setattr(_usage, "_record_route", lambda decision, timeline: None)
    decision = _author._gemini_startup_route(
        _gemini.GeminiUnavailable("disabled", _gemini_runtime.Outcome.DISABLED), None
    )
    assert decision.engine is None
    assert decision.pin == "gemini"
    assert next(c for c in decision.candidates if c.engine == "gemini").usable_at is None


@pytest.mark.asyncio
async def test_startup_handoff_checkpoints_destination_before_restart(monkeypatch, tmp_path):
    import json
    from types import SimpleNamespace

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(_pins, "author_pin", lambda: _pins.Pin("gemini", False, "input"))
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("gemini", "claude"))
    monkeypatch.setattr(_author, "_author_meter", lambda _: None)
    monkeypatch.setattr(_usage, "_record_route", lambda *args: None)
    monkeypatch.setattr(_author, "_handoff_allowance", lambda _: (0, False))
    saved = []

    async def save(*args, **kwargs):
        saved.append(json.loads((tmp_path / "author-conversation.json").read_text()))

    monkeypatch.setattr(_state, "save_checkpoint", save)
    timeline = cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None, open_findings=[]))
    refusal = _gemini.GeminiUnavailable("disabled", _gemini_runtime.Outcome.DISABLED)
    with pytest.raises(_author.AuthorHandoffRestart):
        await _author._startup_refusal(refusal, object(), timeline, __import__("asyncio").Event())
    assert saved[0]["startup_destination"] == "claude"
    assert list((tmp_path / "author-handoffs").glob("*.json"))


@pytest.mark.asyncio
async def test_startup_handoff_checkpoint_failure_does_not_restart(monkeypatch, tmp_path):
    from types import SimpleNamespace

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(_pins, "author_pin", lambda: _pins.Pin("", False, ""))
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("gemini", "claude"))
    monkeypatch.setattr(_author, "_author_meter", lambda _: None)
    monkeypatch.setattr(_usage, "_record_route", lambda *args: None)
    monkeypatch.setattr(_author, "_handoff_allowance", lambda _: (0, False))

    async def fail(*args, **kwargs):
        raise TimeoutError("checkpoint")

    monkeypatch.setattr(_state, "save_checkpoint", fail)
    refusal = _gemini.GeminiUnavailable("disabled", _gemini_runtime.Outcome.DISABLED)
    with pytest.raises(flyte.errors.NonRecoverableError, match="checkpoint failed"):
        await _author._startup_refusal(
            refusal,
            object(),
            cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None)),
            __import__("asyncio").Event(),
        )


@pytest.mark.asyncio
async def test_startup_destination_survives_soft_pin_and_hard_pin_wins(monkeypatch, tmp_path):
    import json
    from types import SimpleNamespace

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    (tmp_path / "author-conversation.json").write_text(
        json.dumps({"engine": "gemini", "startup_destination": "claude"})
    )
    monkeypatch.setattr(_usage, "_read_meters", _no_meters)
    monkeypatch.setattr(_usage, "_record_route", lambda *args: None)
    timeline = cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))
    available = ("gemini", "claude")
    assert (
        await _author._choose_author_engine(_pins.Pin("gemini", False, "input"), available, True, timeline)
        == "claude"
    )
    assert (
        await _author._choose_author_engine(_pins.Pin("gemini", True, "direction"), available, True, timeline)
        == "gemini"
    )


async def _no_meters(*args):
    pass


@pytest.mark.asyncio
async def test_hard_pin_disabled_is_nonrecoverable(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    monkeypatch.setattr(_pins, "author_pin", lambda: _pins.Pin("gemini", True, "direction"))
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("gemini", "claude"))
    monkeypatch.setattr(_author, "_author_meter", lambda _: None)
    monkeypatch.setattr(_usage, "_record_route", lambda *args: None)
    monkeypatch.setattr(_author, "_handoff_allowance", lambda _: (0, False))
    refusal = _gemini.GeminiUnavailable("disabled", _gemini_runtime.Outcome.DISABLED)
    with pytest.raises(flyte.errors.NonRecoverableError, match="Fix the Gemini login"):
        await _author._startup_refusal(
            refusal,
            object(),
            cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None)),
            asyncio.Event(),
        )


@pytest.mark.asyncio
async def test_hard_pin_rate_limit_waits_for_real_reset_and_stop(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    monkeypatch.setattr(_pins, "author_pin", lambda: _pins.Pin("gemini", True, "direction"))
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("gemini", "claude"))
    monkeypatch.setattr(_author, "_author_meter", lambda _: None)
    monkeypatch.setattr(_usage, "_record_route", lambda *args: None)
    monkeypatch.setattr(_author, "_handoff_allowance", lambda _: (0, False))
    stop = asyncio.Event()
    stop.set()
    refusal = _gemini.GeminiUnavailable(
        "limited", _gemini_runtime.Outcome.RATE_LIMITED, retry_at=time.time() + 3600
    )
    assert not await _author._startup_refusal(
        refusal, object(), cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None)), stop
    )
    refusal.retry_at = None
    with pytest.raises(flyte.errors.NonRecoverableError, match="without a reset"):
        await _author._startup_refusal(
            refusal, object(), cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None)), stop
        )


@pytest.mark.asyncio
async def test_stopped_startup_refusal_does_not_checkpoint_or_restart(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    stop = asyncio.Event()
    stop.set()
    monkeypatch.setattr(_pins, "author_pin", lambda: _pins.Pin("", False, ""))
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("gemini", "claude"))
    monkeypatch.setattr(_author, "_author_meter", lambda _: None)
    monkeypatch.setattr(_usage, "_record_route", lambda *args: None)
    monkeypatch.setattr(_author, "_handoff_allowance", lambda _: (0, False))
    refusal = _gemini.GeminiUnavailable("disabled", _gemini_runtime.Outcome.DISABLED)
    assert not await _author._startup_refusal(
        refusal, object(), cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None)), stop
    )


def test_gemini_never_resumes_a_claude_transcript(monkeypatch, tmp_path):
    monkeypatch.setattr(_author, "has_conversation", lambda _: True)
    assert not _author._resume_claude_conversation("gemini", True, tmp_path)
    assert _author._resume_claude_conversation("claude", True, tmp_path)


@pytest.mark.asyncio
async def test_refusal_checkpoint_restores_destination_and_previous_owner(monkeypatch, tmp_path):
    import asyncio
    import json
    from types import SimpleNamespace

    root = tmp_path / "first"
    root.mkdir()
    monkeypatch.setattr(_session_config, "STATE_ROOT", root)
    monkeypatch.setattr(_pins, "author_pin", lambda: _pins.Pin("gemini", False, "input"))
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("gemini", "claude"))
    monkeypatch.setattr(_author, "_author_meter", lambda _: None)
    monkeypatch.setattr(_usage, "_record_route", lambda *args: None)
    monkeypatch.setattr(_author, "_handoff_allowance", lambda _: (0, False))
    (root / "author-conversation.json").write_text(json.dumps({"engine": "gemini", "thread": "old"}))
    checkpoint = {}

    async def save(*args, **kwargs):
        checkpoint.update({p.name: p.read_bytes() for p in root.glob("*.json")})

    monkeypatch.setattr(_state, "save_checkpoint", save)
    timeline = cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))
    refusal = _gemini.GeminiUnavailable("disabled", _gemini_runtime.Outcome.DISABLED)
    with pytest.raises(_author.AuthorHandoffRestart):
        await _author._startup_refusal(refusal, object(), timeline, asyncio.Event())

    restored = tmp_path / "restored"
    restored.mkdir()
    for name, data in checkpoint.items():
        (restored / name).write_bytes(data)
    monkeypatch.setattr(_session_config, "STATE_ROOT", restored)
    engine = await _author._choose_author_engine(
        _pins.Pin("gemini", False, "input"), ("gemini", "claude"), True, timeline
    )
    assert engine == "claude"
    previous = _author._record_author_choice(engine, True, timeline)
    assert previous == {"engine": "gemini", "thread": "old"}
    owner = json.loads((restored / "author-conversation.json").read_text())
    assert owner["engine"] == "claude"
    assert owner["previous"] == previous
    assert owner["startup_destination"] == "claude"


@pytest.mark.asyncio
async def test_an_unpinned_author_is_never_gemini_even_when_it_is_all_a_slot_holds(monkeypatch, tmp_path):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    timeline = cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))
    assert (
        await _author._choose_author_engine(_pins.Pin("", False, ""), ("gemini",), False, timeline)
        == "claude"
    )
    monkeypatch.setattr(_usage, "_read_meters", _no_meters)
    monkeypatch.setattr(_usage, "_record_route", lambda *args: None)
    monkeypatch.setenv("AGENT_FACTORY_ADMITTED_ENGINE", "gemini")
    available = ("claude", "gemini")
    assert (
        await _author._choose_author_engine(_pins.Pin("", False, ""), available, False, timeline) == "claude"
    )


def test_gemini_resume_requires_current_owner(monkeypatch, tmp_path):
    import json

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    conversation = tmp_path / "gemini-pending.json-conversation"
    conversation.write_text(json.dumps("old-gemini"))
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "claude"}))
    timeline = cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))
    _author._record_author_choice("gemini", True, timeline)
    assert not _author._resume_gemini_conversation(True)
    owner.write_text(json.dumps({"engine": "gemini"}))
    assert _author._resume_gemini_conversation(True)
    assert not _author._resume_gemini_conversation(False)


def test_gemini_fresh_selection_preserves_interrupted_journal(monkeypatch, tmp_path):
    import json

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    (tmp_path / "author-conversation.json").write_text(json.dumps({"engine": "gemini", "fresh": True}))
    pending = tmp_path / "gemini-pending.json"
    pending.write_text(json.dumps(["interrupted"]))
    with pytest.raises(RuntimeError, match="interrupted Gemini"):
        _author._prepare_gemini_conversation(False)
    assert json.loads(pending.read_text()) == ["interrupted"]


async def test_a_busy_account_waits_and_never_hands_off_even_when_fallback_is_allowed(monkeypatch, tmp_path):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(_author, "_GEMINI_BUSY_POLL_S", 0)
    monkeypatch.setenv("AGENT_FACTORY_ENGINE_FALLBACK", "allow")
    monkeypatch.setenv(_session_config.GEMINI_ACCOUNT_ENV, "account-a")
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("gemini", "codex"))
    monkeypatch.setattr(_usage, "_record_route", lambda *args: pytest.fail("a busy account is not routed"))
    timeline = _timeline._Timeline()
    stop = asyncio.Event()
    for _ in range(3):
        assert await _author._startup_refusal(_gemini.GeminiAccountBusy(), object(), timeline, stop)
    assert len(timeline._rows) == 1 and "account-a" in timeline._rows[0][2]
    assert not (tmp_path / "author-handoffs").exists()
    stop.set()
    assert not await _author._startup_refusal(_gemini.GeminiAccountBusy(), object(), timeline, stop)
