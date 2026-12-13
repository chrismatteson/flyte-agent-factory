"""Operator recovery of an ambiguous author handoff."""

import hashlib
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from typing import cast

import pytest

from flyte_agent_factory import _author, _author_handoff_recovery, _session_config, _timeline
from flyte_agent_factory._bridge import _write_atomic


def setup_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path)
    owner = tmp_path / "author-conversation.json"
    owner.write_text(
        json.dumps(
            {
                "engine": "claude",
                "handoff_required": {"engine": "gemini"},
                "handoff_delivery": "sending",
                "handoff_pending": ["briefing", "work"],
            }
        )
    )
    pending = tmp_path / "author-pending.json"
    pending.write_text(json.dumps(["later"]))
    decision = tmp_path / "author-handoff-recovery.json"
    decision.write_text(
        json.dumps(
            {
                "sha256": hashlib.sha256(owner.read_bytes()).hexdigest(),
                "pending_sha256": hashlib.sha256(pending.read_bytes()).hexdigest(),
                "operator": "reviewer",
                "reason": "inspected execution and queue",
            }
        )
    )
    return owner, pending, decision


def recover():
    return _author._record_author_choice(
        "claude", True, cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))
    )


def test_operator_recovery_archives_and_preserves_later_work(tmp_path, monkeypatch):
    owner, pending, decision = setup_recovery(tmp_path, monkeypatch)
    original = owner.read_text()
    assert recover() == {}
    assert json.loads(pending.read_text()) == ["later"]
    assert not decision.exists()
    saved = json.loads(owner.read_text())
    assert saved == {"engine": "claude", "handoff_reconciled": True}
    (archive,) = (tmp_path / "author-handoff-recovery").glob("*.json")
    audit = json.loads(archive.read_text())
    assert audit["owner"] == json.loads(original)
    assert audit["pending"] == ["later"]
    assert audit["operator"] == "reviewer"


@pytest.mark.parametrize("changed", ["owner", "pending", "batch"])
def test_stale_or_unreconciled_decision_blocks(tmp_path, monkeypatch, changed):
    owner, pending, decision = setup_recovery(tmp_path, monkeypatch)
    if changed == "owner":
        owner.write_text(owner.read_text() + " ")
    elif changed == "pending":
        pending.write_text(json.dumps(["new"]))
    else:
        pending.write_text(json.dumps(["briefing", "later"]))
        data = json.loads(decision.read_text())
        data["pending_sha256"] = hashlib.sha256(pending.read_bytes()).hexdigest()
        decision.write_text(json.dumps(data))
    with pytest.raises(RuntimeError, match="ambiguous"):
        recover()
    assert decision.exists()
    assert json.loads(owner.read_text())["handoff_required"]


def test_archive_failure_leaves_decision_and_owner(tmp_path, monkeypatch):
    owner, _, decision = setup_recovery(tmp_path, monkeypatch)
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("sync failed")))
    with pytest.raises(OSError, match="sync failed"):
        recover()
    assert decision.exists()
    assert json.loads(owner.read_text())["handoff_required"]


def test_interruption_after_consuming_decision_blocks_retry(tmp_path, monkeypatch):
    owner, _, decision = setup_recovery(tmp_path, monkeypatch)
    write = _write_atomic

    def fail_owner(path, payload):
        if path == owner:
            raise OSError("interrupted")
        write(path, payload)

    monkeypatch.setattr(_author_handoff_recovery, "_write_atomic", fail_owner)
    with pytest.raises(OSError, match="interrupted"):
        recover()
    assert not decision.exists()
    assert len(list((tmp_path / "author-handoff-recovery").glob("*.json"))) == 1
    with pytest.raises(RuntimeError, match="ambiguous"):
        recover()


def test_recovery_requires_recorded_destination(tmp_path, monkeypatch):
    owner, _, decision = setup_recovery(tmp_path, monkeypatch)
    with pytest.raises(RuntimeError, match="ambiguous"):
        _author._record_author_choice(
            "gemini", True, cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))
        )
    assert decision.exists()
    assert json.loads(owner.read_text())["handoff_required"]


def test_accepted_handoff_recovers_and_stays_reconciled(tmp_path, monkeypatch):
    owner, _, decision = setup_recovery(tmp_path, monkeypatch)
    data = json.loads(owner.read_text())
    data["handoff_delivery"] = "accepted"
    owner.write_text(json.dumps(data))
    approval = json.loads(decision.read_text())
    approval["sha256"] = hashlib.sha256(owner.read_bytes()).hexdigest()
    decision.write_text(json.dumps(approval))
    assert recover() == {}
    assert recover() == {}
    assert json.loads(owner.read_text())["handoff_reconciled"] is True
    assert len(list((tmp_path / "author-handoff-recovery").glob("*.json"))) == 1


@pytest.mark.parametrize("changed", ["owner", "pending"])
def test_journal_changed_during_archive_blocks_recovery(tmp_path, monkeypatch, changed):
    owner, pending, decision = setup_recovery(tmp_path, monkeypatch)
    write = _write_atomic

    def concurrent_write(path, payload):
        write(path, payload)
        if path.parent.name == "author-handoff-recovery":
            journal = owner if changed == "owner" else pending
            journal.write_bytes(journal.read_bytes() + b" ")

    monkeypatch.setattr(_author_handoff_recovery, "_write_atomic", concurrent_write)
    with pytest.raises(RuntimeError, match="ambiguous"):
        recover()
    assert decision.exists()
    assert json.loads(owner.read_text())["handoff_required"]


def test_empty_reviewed_queue_survives_restart(tmp_path, monkeypatch):
    owner, pending, decision = setup_recovery(tmp_path, monkeypatch)
    pending.write_text("[]")
    approval = json.loads(decision.read_text())
    approval["pending_sha256"] = hashlib.sha256(pending.read_bytes()).hexdigest()
    decision.write_text(json.dumps(approval))
    assert recover() == {}
    assert recover() == {}
    assert json.loads(pending.read_text()) == []
    assert json.loads(owner.read_text())["handoff_reconciled"] is True


def test_process_crash_after_consumption_blocks_fresh_process(tmp_path, monkeypatch):
    owner, _, decision = setup_recovery(tmp_path, monkeypatch)
    script = """
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from flyte_agent_factory import _author, _author_handoff_recovery, _session_config
_session_config.STATE_ROOT = Path(sys.argv[1])
write = _author_handoff_recovery._write_atomic
def crash(path, payload):
    if path.name == "author-conversation.json":
        os._exit(42)
    write(path, payload)
_author_handoff_recovery._write_atomic = crash
_author._record_author_choice("claude", True, SimpleNamespace(row=lambda *args: None))
"""
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path)], check=False)
    assert result.returncode == 42
    assert not decision.exists()
    assert json.loads(owner.read_text())["handoff_required"]
    with pytest.raises(RuntimeError, match="ambiguous"):
        recover()
    assert len(list((tmp_path / "author-handoff-recovery").glob("*.json"))) == 1


def test_gemini_recovery_is_still_required_after_handoff_review(tmp_path, monkeypatch):
    owner, _, decision = setup_recovery(tmp_path, monkeypatch)
    data = json.loads(owner.read_text())
    data["engine"] = "gemini"
    owner.write_text(json.dumps(data))
    approval = json.loads(decision.read_text())
    approval["sha256"] = hashlib.sha256(owner.read_bytes()).hexdigest()
    decision.write_text(json.dumps(approval))
    (tmp_path / "gemini-pending.json").write_text(json.dumps(["possibly executed"]))
    assert (
        _author._record_author_choice(
            "gemini", True, cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))
        )
        == {}
    )
    with pytest.raises(RuntimeError, match="interrupted Gemini turn"):
        _author._prepare_gemini_conversation(True)
    assert json.loads(owner.read_text())["handoff_reconciled"] is True
    assert not decision.exists()


def test_recovery_preserves_identical_later_message_with_durable_removal(tmp_path, monkeypatch):
    owner, pending, decision = setup_recovery(tmp_path, monkeypatch)
    data = json.loads(owner.read_text())
    data.update(handoff_delivery="accepted", handoff_batch_id="batch", handoff_queue_removed="batch")
    owner.write_text(json.dumps(data))
    pending.write_text(json.dumps(["briefing", "later"]))
    approval = json.loads(decision.read_text())
    approval.update(
        sha256=hashlib.sha256(owner.read_bytes()).hexdigest(),
        pending_sha256=hashlib.sha256(pending.read_bytes()).hexdigest(),
    )
    decision.write_text(json.dumps(approval))
    assert recover() == {}
    assert json.loads(pending.read_text()) == ["briefing", "later"]


@pytest.mark.parametrize("crash_after", ["queue", "owner"])
def test_removal_evidence_survives_transition_restart(tmp_path, monkeypatch, crash_after):
    from flyte_agent_factory import _author_session

    owner, pending, decision = setup_recovery(tmp_path, monkeypatch)
    data = json.loads(owner.read_text())
    data.update(
        handoff_delivery="accepted",
        handoff_batch_id="batch",
        handoff_queue_transition={"before": ["briefing", "work"], "after": [], "delivery": "accepted"},
    )
    owner.write_text(json.dumps(data))
    pending.write_text(json.dumps(["briefing", "work"]))
    write = _author_session._write_durable

    def crash(path, payload):
        write(path, payload)
        if path == (pending if crash_after == "queue" else owner):
            raise OSError("crash")

    monkeypatch.setattr(_author_session, "_write_durable", crash)
    with pytest.raises(OSError, match="crash"):
        _author_session.recover_handoff_queue(pending)
    monkeypatch.setattr(_author_session, "_write_durable", write)
    _author_session.recover_handoff_queue(pending)
    pending.write_text(json.dumps(["briefing"]))
    approval = json.loads(decision.read_text())
    approval.update(
        sha256=hashlib.sha256(owner.read_bytes()).hexdigest(),
        pending_sha256=hashlib.sha256(pending.read_bytes()).hexdigest(),
    )
    decision.write_text(json.dumps(approval))
    assert recover() == {}
    assert json.loads(pending.read_text()) == ["briefing"]


@pytest.mark.parametrize("state,marker", [("sending", "batch"), ("accepted", "other"), ("accepted", None)])
def test_identical_text_without_matching_removal_evidence_blocks(tmp_path, monkeypatch, state, marker):
    owner, pending, decision = setup_recovery(tmp_path, monkeypatch)
    data = json.loads(owner.read_text())
    data.update(handoff_delivery=state, handoff_batch_id="batch", handoff_queue_removed=marker)
    owner.write_text(json.dumps(data))
    pending.write_text(json.dumps(["briefing"]))
    approval = json.loads(decision.read_text())
    approval.update(
        sha256=hashlib.sha256(owner.read_bytes()).hexdigest(),
        pending_sha256=hashlib.sha256(pending.read_bytes()).hexdigest(),
    )
    decision.write_text(json.dumps(approval))
    with pytest.raises(RuntimeError, match="ambiguous"):
        recover()
    assert decision.exists()
    assert json.loads(pending.read_text()) == ["briefing"]
