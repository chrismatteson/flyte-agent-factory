"""Offline coverage of author ownership across checkpoint boundaries."""

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest

from flyte_agent_factory import _author, _session_config, _timeline, _usage
from flyte_agent_factory._author_session import AuthorSession


async def test_restart_during_gemini_handoff_keeps_one_briefing(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("gemini", "claude"))
    monkeypatch.setattr(_author, "_handoff_prompt", lambda *args: _prompt())
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "gemini"}))
    timeline = cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))
    previous = _author._record_author_choice("claude", True, timeline)
    # A checkpoint can occur before the briefing is queued.
    previous = _author._record_author_choice("claude", True, timeline)
    assert previous == {"engine": "gemini"}
    await _author._queue_resume_handoff(previous, "claude", "brief", timeline)
    assert json.loads((tmp_path / "author-pending.json").read_text()) == ["handoff"]
    assert _author._record_author_choice("claude", True, timeline) == previous


async def _prompt():
    return "handoff"


def test_switching_away_from_interrupted_gemini_is_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "gemini"}))
    pending = tmp_path / "gemini-pending.json"
    pending.write_text(json.dumps(["unfinished work"]))
    with pytest.raises(RuntimeError, match="interrupted Gemini"):
        _author._record_author_choice(
            "claude", True, cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))
        )
    assert json.loads(owner.read_text()) == {"engine": "gemini"}
    assert json.loads(pending.read_text()) == ["unfinished work"]


async def test_restart_after_handoff_journal_write_does_not_duplicate(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("gemini", "claude"))
    monkeypatch.setattr(_author, "_handoff_prompt", lambda *args: _prompt())
    owner = tmp_path / "author-conversation.json"
    previous = {"engine": "gemini"}
    owner.write_text(
        json.dumps({"engine": "claude", "handoff_required": previous, "handoff_prompt": "handoff"})
    )
    (tmp_path / "author-pending.json").write_text(json.dumps(["handoff", "work"]))
    timeline = cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))
    recovered = _author._record_author_choice("claude", True, timeline)
    await _author._queue_resume_handoff(recovered, "claude", "brief", timeline)
    assert json.loads((tmp_path / "author-pending.json").read_text()) == ["handoff", "work"]
    assert _author._record_author_choice("claude", True, timeline) == recovered


async def test_rejected_handoff_keeps_fresh_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "gemini", "fresh": True}))

    class RejectedSession:
        _paused = True

        async def resume(self, *args, **kwargs):
            pass

    await _author._resume_author_pending(cast(AuthorSession, RejectedSession()), "gemini")
    assert json.loads(owner.read_text()) == {"engine": "gemini", "fresh": True}


async def test_single_credential_takeover_queues_briefing(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("claude",))
    monkeypatch.setattr(_author, "_handoff_prompt", lambda *args: _prompt())
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "gemini"}))
    timeline = cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))

    previous = _author._record_author_choice("claude", True, timeline)
    await _author._queue_resume_handoff(previous, "claude", "brief", timeline)

    assert json.loads((tmp_path / "author-pending.json").read_text()) == ["handoff"]


async def test_single_credential_queued_briefing_reaches_session(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(_usage, "_author_engines", lambda: ("claude",))
    monkeypatch.setattr(_author, "_handoff_prompt", lambda *args: _prompt())
    (tmp_path / "author-conversation.json").write_text(json.dumps({"engine": "gemini"}))
    timeline = cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))
    previous = _author._record_author_choice("claude", True, timeline)
    await _author._queue_resume_handoff(previous, "claude", "brief", timeline)

    class Process:
        returncode = None

        def __init__(self):
            self.messages = []

        async def submit(self, text, *, label=""):
            self.messages.append(text)
            return True

        async def stop(self, *, grace: float = 20.0) -> None:
            pass

    process = Process()
    session = AuthorSession(cast(Any, process), tmp_path / "author-pending.json")
    await _author._resume_author_pending(session, "claude")
    assert len(process.messages) == 1
    assert "handoff" in process.messages[0]


def test_invalid_gemini_journal_blocks_takeover(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    (tmp_path / "author-conversation.json").write_text(json.dumps({"engine": "gemini"}))
    (tmp_path / "gemini-pending.json").write_text(json.dumps({}))
    with pytest.raises(RuntimeError, match="Gemini journal"):
        _author._record_author_choice(
            "claude", True, cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))
        )


def test_operator_resolves_interrupted_turn_before_takeover(tmp_path, monkeypatch):
    import hashlib

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "gemini"}))
    pending = tmp_path / "gemini-pending.json"
    original = json.dumps(["possibly executed", "later direction"])
    pending.write_text(original)
    resolution = tmp_path / "gemini-recovery.json"
    resolution.write_text(
        json.dumps(
            {
                "sha256": hashlib.sha256(original.encode()).hexdigest(),
                "reason": "Inspected workspace and reconciled both directions",
                "operator": "reviewer",
            }
        )
    )

    previous = _author._record_author_choice(
        "claude", True, cast(Any, SimpleNamespace(row=lambda *args: None))
    )
    assert previous == {"engine": "gemini"}
    assert not pending.exists()
    assert not resolution.exists()
    (archive,) = (tmp_path / "gemini-recovery").glob("*.json")
    record = json.loads(archive.read_text())
    assert record["pending"] == ["possibly executed", "later direction"]
    assert record["reason"] == "Inspected workspace and reconciled both directions"


def test_stale_operator_resolution_does_not_clear_journal(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    pending = tmp_path / "gemini-pending.json"
    pending.write_text(json.dumps(["new work"]))
    (tmp_path / "gemini-recovery.json").write_text(
        json.dumps({"sha256": "0" * 64, "reason": "reviewed", "operator": "reviewer"})
    )
    with pytest.raises(RuntimeError, match="interrupted Gemini"):
        _author._prepare_gemini_conversation(True)
    assert json.loads(pending.read_text()) == ["new work"]


async def test_process_restart_does_not_replay_saved_queue(tmp_path):
    import asyncio

    from flyte_agent_factory._gemini import GeminiProcess

    pending = tmp_path / "pending.json"
    pending.write_text(json.dumps(["possibly executed"]))
    process = GeminiProcess(cwd=tmp_path, env={}, command="/does-not-exist", pending_file=pending)
    await asyncio.sleep(0)
    assert process._queued == ["possibly executed"]
    assert not process.running
    assert not await process.submit("new work")


def test_recovery_interruption_never_reuses_decision(tmp_path, monkeypatch):
    import hashlib
    from pathlib import Path

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    pending = tmp_path / "gemini-pending.json"
    original = json.dumps(["possibly executed"])
    pending.write_text(original)
    resolution = tmp_path / "gemini-recovery.json"
    resolution.write_text(
        json.dumps(
            {
                "sha256": hashlib.sha256(original.encode()).hexdigest(),
                "reason": "reviewed",
                "operator": "reviewer",
            }
        )
    )
    unlink = Path.unlink

    def fail_pending(path, *args, **kwargs):
        if path == pending:
            raise OSError("interrupted")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_pending)
    with pytest.raises(OSError, match="interrupted"):
        _author._prepare_gemini_conversation(True)
    assert pending.read_text() == original
    assert not resolution.exists()
    assert len(list((tmp_path / "gemini-recovery").glob("*.json"))) == 1
    with pytest.raises(RuntimeError, match="interrupted Gemini"):
        _author._prepare_gemini_conversation(True)


async def test_live_handoff_carries_gemini_journal_like_other_engines(tmp_path):
    """A refusal or limit handoff moves the journal to the next engine, as Claude and Codex do (#87).

    Only a journal surviving a crash needs operator acknowledgement (test_recovery_* below).
    """
    from flyte_agent_factory._gemini import GeminiAdapter, GeminiProcess

    pending = tmp_path / "gemini-pending.json"
    process = GeminiProcess(cwd=tmp_path, env={}, pending_file=pending)
    process._queued = ["possibly executed", "later direction"]
    process._save_pending()
    saves = []
    session = SimpleNamespace(current=process, pending=["already paused"])
    session._save = lambda: saves.append(list(session.pending))
    await GeminiAdapter().preserve_interrupted(session, "possibly executed")
    expected = ["possibly executed", "later direction", "already paused"]
    assert session.pending == expected
    # The destination's queue is saved before the Gemini journal is emptied, so a crash loses neither.
    assert saves == [expected]
    assert json.loads(pending.read_text()) == []


def test_recovery_keeps_decision_and_journal_when_archive_sync_fails(tmp_path, monkeypatch):
    import hashlib
    import os

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    pending = tmp_path / "gemini-pending.json"
    original = json.dumps(["possibly executed"])
    pending.write_text(original)
    resolution = tmp_path / "gemini-recovery.json"
    resolution.write_text(
        json.dumps(
            {
                "sha256": hashlib.sha256(original.encode()).hexdigest(),
                "reason": "reviewed",
                "operator": "reviewer",
            }
        )
    )

    def fail_sync(fd):
        raise OSError("sync failed")

    monkeypatch.setattr(os, "fsync", fail_sync)
    with pytest.raises(OSError, match="sync failed"):
        _author._prepare_gemini_conversation(True)
    assert pending.read_text() == original
    assert resolution.exists()


def test_invalid_handoff_record_does_not_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    (tmp_path / "author-conversation.json").write_text(
        json.dumps({"engine": "claude", "handoff_required": "invalid"})
    )
    with pytest.raises(RuntimeError, match="handoff"):
        _author._record_author_choice("claude", True, cast(Any, SimpleNamespace(row=lambda *args: None)))


async def test_accepted_handoff_fails_closed_after_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    previous = {"engine": "gemini"}
    owner.write_text(
        json.dumps({"engine": "claude", "handoff_required": previous, "handoff_prompt": "handoff"})
    )
    pending = tmp_path / "author-pending.json"
    pending.write_text(json.dumps(["handoff", "direction"]))

    class Process:
        returncode = None

        async def stop(self, *, grace=20.0):
            pass

        async def submit(self, text, *, label=""):
            return True

    await _author._resume_author_pending(AuthorSession(Process(), pending), "claude")
    saved = json.loads(owner.read_text())
    assert saved["handoff_required"] == previous
    assert saved["handoff_delivery"] == "accepted"
    timeline = cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))
    with pytest.raises(RuntimeError, match="ambiguous"):
        _author._record_author_choice("claude", True, timeline)


async def test_submission_error_preserves_handoff_for_inspection(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "claude", "handoff_required": {"engine": "gemini"}}))
    pending = tmp_path / "author-pending.json"
    pending.write_text(json.dumps(["briefing", "direction"]))

    class Process:
        returncode = None

        async def stop(self, *, grace=20.0):
            pass

        async def submit(self, text, *, label=""):
            raise OSError("connection lost")

    with pytest.raises(OSError, match="connection lost"):
        await _author._resume_author_pending(AuthorSession(Process(), pending), "claude")
    saved = json.loads(owner.read_text())
    assert saved["handoff_delivery"] == "sending"
    assert saved["handoff_pending"] == ["briefing", "direction"]
    assert json.loads(pending.read_text()) == ["briefing", "direction"]
