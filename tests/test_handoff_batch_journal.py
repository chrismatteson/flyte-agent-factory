import asyncio
import json
import os
from typing import Any, cast

import pytest

from flyte_agent_factory import _author, _session_config
from flyte_agent_factory._author_session import AuthorSession


class StubProcess:
    returncode = None

    async def stop(self, *, grace=20.0):
        pass


async def test_batch_is_selected_under_submission_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "claude", "handoff_required": {"engine": "gemini"}}))
    pending = tmp_path / "author-pending.json"
    pending.write_text(json.dumps(["briefing"]))
    started, release = asyncio.Event(), asyncio.Event()

    class Process(StubProcess):
        returncode = None

        async def submit(self, text, *, label=""):
            started.set()
            await release.wait()
            return True

    session = AuthorSession(cast(Any, Process()), pending)
    session.pause()
    sending = asyncio.create_task(_author._resume_author_pending(session, "claude"))
    await started.wait()
    queued = asyncio.create_task(session.submit("later"))
    await asyncio.sleep(0)
    journal = json.loads(owner.read_text())
    assert journal["handoff_delivery"] == "sending"
    assert journal["handoff_batch_id"]
    assert journal["handoff_destination"] == "claude"
    assert journal["handoff_pending"] == ["briefing"]
    assert journal["handoff_text"] == "Resume the pending work item.\n\nbriefing"
    assert not queued.done()
    release.set()
    await sending
    await queued
    assert json.loads(owner.read_text())["handoff_delivery"] == "accepted"


@pytest.mark.parametrize("state", ["sending", "accepted", "unknown"])
async def test_invalid_or_ambiguous_transition_does_not_submit(tmp_path, monkeypatch, state):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    (tmp_path / "author-conversation.json").write_text(
        json.dumps(
            {
                "engine": "claude",
                "handoff_required": {"engine": "gemini"},
                "handoff_delivery": state,
            }
        )
    )

    class Process(StubProcess):
        async def submit(self, text, *, label=""):
            pytest.fail("ambiguous handoff submitted")

    with pytest.raises(RuntimeError, match="handoff"):
        await _author._resume_author_pending(
            AuthorSession(cast(Any, Process()), tmp_path / "pending.json"), "claude"
        )


async def test_refused_batch_keeps_id_when_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "claude", "handoff_required": {"engine": "gemini"}}))
    pending = tmp_path / "author-pending.json"
    pending.write_text(json.dumps(["briefing"]))

    class Process(StubProcess):
        returncode = None

        async def submit(self, text, *, label=""):
            return False

    session = AuthorSession(cast(Any, Process()), pending)
    await _author._resume_author_pending(session, "claude")
    first = json.loads(owner.read_text())
    await _author._resume_author_pending(session, "claude")
    second = json.loads(owner.read_text())
    assert first["handoff_delivery"] == second["handoff_delivery"] == "pending"
    assert first["handoff_batch_id"] == second["handoff_batch_id"]
    assert first["handoff_text"] == second["handoff_text"]


async def test_concurrent_resumes_do_not_send_twice(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "claude", "handoff_required": {"engine": "gemini"}}))
    pending = tmp_path / "author-pending.json"
    pending.write_text(json.dumps(["briefing"]))
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    class Process(StubProcess):
        returncode = None

        async def submit(self, text, *, label=""):
            calls.append(text)
            started.set()
            await release.wait()
            return True

    session = AuthorSession(cast(Any, Process()), pending)
    first = asyncio.create_task(_author._resume_author_pending(session, "claude"))
    await started.wait()
    second = asyncio.create_task(_author._resume_author_pending(session, "claude"))
    await asyncio.sleep(0)
    release.set()
    await first
    with pytest.raises(RuntimeError, match="handoff"):
        await second
    assert len(calls) == 1


async def test_sending_journal_is_synced_before_submission(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "claude", "handoff_required": {"engine": "gemini"}}))
    pending = tmp_path / "author-pending.json"
    pending.write_text(json.dumps(["briefing"]))
    synced = []
    real_fsync = os.fsync

    def fsync(fd):
        synced.append(json.loads(owner.read_text()).get("handoff_delivery"))
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)

    class Process(StubProcess):
        returncode = None

        async def submit(self, text, *, label=""):
            assert synced.count("sending") >= 2
            return True

    await _author._resume_author_pending(AuthorSession(cast(Any, Process()), pending), "claude")


async def test_failed_journal_sync_does_not_submit(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "claude", "handoff_required": {"engine": "gemini"}}))
    pending = tmp_path / "author-pending.json"
    pending.write_text(json.dumps(["briefing"]))
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("sync failed")))

    class Process(StubProcess):
        async def submit(self, text, *, label=""):
            pytest.fail("submission must wait for durable journal")

    with pytest.raises(OSError, match="sync failed"):
        await _author._resume_author_pending(AuthorSession(cast(Any, Process()), pending), "claude")
    assert json.loads(owner.read_text())["handoff_delivery"] == "sending"
    assert json.loads(pending.read_text()) == ["briefing"]


async def test_refused_batch_retries_exactly_before_later_messages(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "claude", "handoff_required": {"engine": "gemini"}}))
    pending = tmp_path / "author-pending.json"
    pending.write_text(json.dumps(["same", "same"]))
    sent = []

    class Process(StubProcess):
        returncode = None

        async def submit(self, text, *, label=""):
            sent.append(text)
            return len(sent) > 1

    session = AuthorSession(cast(Any, Process()), pending)
    await _author._resume_author_pending(session, "claude")
    first = json.loads(owner.read_text())
    await session.submit("same")
    session = AuthorSession(cast(Any, Process()), pending)
    await _author._resume_author_pending(session, "claude")
    second = json.loads(owner.read_text())
    assert sent == [first["handoff_text"], first["handoff_text"]]
    assert second["handoff_batch_id"] == first["handoff_batch_id"]
    assert json.loads(pending.read_text()) == ["same"]


async def test_accepted_queue_removal_recovers_after_crash(tmp_path, monkeypatch):
    from flyte_agent_factory import _author_session

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "claude", "handoff_required": {"engine": "gemini"}}))
    pending = tmp_path / "author-pending.json"
    pending.write_text(json.dumps(["briefing", "same"]))

    class Process:
        returncode = None

        async def submit(self, text, *, label=""):
            return True

    original = _author_session._write_durable

    def crash(path, payload):
        if path == pending:
            raise OSError("crash before queue write")
        original(path, payload)

    monkeypatch.setattr(_author_session, "_write_durable", crash)
    with pytest.raises(OSError, match="crash"):
        await _author._resume_author_pending(AuthorSession(cast(Any, Process()), pending), "claude")
    with pytest.raises(OSError, match="crash"):
        AuthorSession(cast(Any, Process()), pending)
    monkeypatch.setattr(_author_session, "_write_durable", original)
    session = AuthorSession(cast(Any, Process()), pending)
    assert session.pending == []
    assert AuthorSession(cast(Any, Process()), pending).pending == []
    assert json.loads(owner.read_text())["handoff_delivery"] == "accepted"


async def test_refusal_restoration_survives_crash_without_duplicate(tmp_path, monkeypatch):
    from flyte_agent_factory import _author_session

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "claude", "handoff_required": {"engine": "gemini"}}))
    pending = tmp_path / "author-pending.json"
    pending.write_text(json.dumps(["same"]))

    class Process:
        returncode = None

        async def submit(self, text, *, label=""):
            return True

    session = AuthorSession(cast(Any, Process()), pending)
    await _author._resume_author_pending(session, "claude")
    session.pause()
    await session.submit("same")
    original = _author_session._write_durable

    def crash(path, payload):
        original(path, payload)
        if path == pending:
            raise OSError("crash after queue write")

    monkeypatch.setattr(_author_session, "_write_durable", crash)
    with pytest.raises(OSError, match="crash"):
        session.restore_drained()

    def crash_final_journal(path, payload):
        original(path, payload)
        if path == owner:
            raise OSError("crash after journal write")

    monkeypatch.setattr(_author_session, "_write_durable", crash_final_journal)
    with pytest.raises(OSError, match="crash"):
        AuthorSession(cast(Any, Process()), pending)
    monkeypatch.setattr(_author_session, "_write_durable", original)
    assert AuthorSession(cast(Any, Process()), pending).pending == ["same", "same"]
    assert AuthorSession(cast(Any, Process()), pending).pending == ["same", "same"]
    assert json.loads(owner.read_text())["handoff_delivery"] == "pending"


async def test_removal_evidence_tracks_restoration_and_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    owner.write_text(json.dumps({"engine": "claude", "handoff_required": {"engine": "gemini"}}))
    pending = tmp_path / "author-pending.json"
    pending.write_text(json.dumps(["same"]))

    class Process(StubProcess):
        async def submit(self, text, *, label=""):
            return True

    session = AuthorSession(cast(Any, Process()), pending)
    await _author._resume_author_pending(session, "claude")
    data = json.loads(owner.read_text())
    assert data["handoff_queue_removed"] == data["handoff_batch_id"]
    session.pause()
    await session.submit("same")
    session.restore_drained()
    data = json.loads(owner.read_text())
    assert data["handoff_delivery"] == "pending"
    assert "handoff_queue_removed" not in data
    assert json.loads(pending.read_text()) == ["same", "same"]
