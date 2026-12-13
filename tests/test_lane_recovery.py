from __future__ import annotations

import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event

import pytest

from flyte_agent_factory import _lane_recovery as recovery
from flyte_agent_factory import _state_store
from tests.state_git import make_remote, make_store

HEAD = "a" * 40


def plan(run="run-1"):
    return recovery.Plan(run, HEAD, "slow", (("tests/a.py",), ("tests/b.py",)), 100, 100)


def remote(shard=0):
    return recovery.RemoteExecution(
        f"run-{shard}", "project", "domain", "tree-uri", "history-uri", ("-q",), "pytest", "image"
    )


def test_identity_and_frozen_plan(tmp_path):
    journal = recovery.Journal(make_store(tmp_path), plan())
    first = journal.start(0, 1, 40, remote=remote(0))
    assert first == journal.start(0, 1, 40, remote=remote(0))
    assert first != journal.start(1, 1, 40, remote=remote(1))
    assert recovery.build_shard_id("run-1", HEAD, "slow", 0) != recovery.build_shard_id(
        "run-1", HEAD, "slow", 1
    )
    assert first != recovery.build_attempt_id("run-2", HEAD, "slow", 0, 1)
    with pytest.raises(ValueError, match="plan"):
        recovery.Journal(journal.store, recovery.Plan("run-1", HEAD, "slow", (("other",),), 100, 100))


def test_restart_budget_and_idempotent_completion(tmp_path):
    remote_repo = make_remote(tmp_path)
    a = recovery.Journal(make_store(tmp_path, remote=remote_repo, name="a"), plan())
    a.start(0, 1, 70, remote=remote(0))
    b = recovery.Journal(make_store(tmp_path, remote=remote_repo, name="b"), plan(), recover=True)
    assert b.read().remaining == 30
    with pytest.raises(ValueError, match="budget"):
        b.start(1, 1, 31, remote=remote(1))
    b.finish(0, 1, 50)
    b.finish(0, 1, 50)
    assert a.read().remaining == 50
    with pytest.raises(ValueError):
        b.finish(0, 1, 49)


def test_concurrent_reservations_do_not_overspend(tmp_path):
    remote_repo = make_remote(tmp_path)
    journals = [
        recovery.Journal(make_store(tmp_path, remote=remote_repo, name=str(i)), plan()) for i in range(2)
    ]

    def start(i):
        try:
            journals[i].start(i, 1, 60, remote=remote(i))
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(start, range(2))) == [False, True]
    assert journals[0].read().remaining == 40


def test_corrupt_journal_is_an_error(tmp_path):
    store = make_store(tmp_path)
    journal = recovery.Journal(store, plan())
    store.write({journal.key: b'{"version": 1}'}, "corrupt")
    with pytest.raises(recovery.JournalError):
        journal.read()


def test_new_process_reopens_journal(tmp_path):
    remote_repo = make_remote(tmp_path)
    store = make_store(tmp_path, remote=remote_repo, name="parent")
    journal = recovery.Journal(store, plan())
    journal.start(0, 1, 75, remote=remote(0))
    script = """
from pathlib import Path
from flyte_agent_factory import _lane_recovery as r, _state_store as s
import sys
store = s.StateStore(sys.argv[1], sys.argv[2], Path(sys.argv[3]), ttl=0)
p = r.Plan('run-1', 'a' * 40, 'slow', (('tests/a.py',), ('tests/b.py',)), 100, 100)
j = r.Journal(store, p, recover=True)
assert j.read().remaining == 25
j.finish(0, 1, 60)
"""
    subprocess.run(
        [sys.executable, "-c", script, str(remote_repo), store.branch, str(tmp_path / "child")],
        check=True,
    )
    assert journal.read().remaining == 40


def test_deadline_survives_restart_and_parallel_attempts(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    store = make_store(tmp_path)
    journal = recovery.Journal(store, plan())
    journal.start(0, 1, 40, remote=remote(0))
    journal.start(1, 1, 40, remote=remote(1))
    assert journal.read().compute_remaining_time() == 100
    clock[0] += 80
    reopened = recovery.Journal(store, plan(), recover=True)
    assert reopened.read().compute_remaining_time() == 20
    clock[0] += 20
    with pytest.raises(ValueError, match="deadline"):
        reopened.start(0, 2, 10, remote=remote(2))
    assert reopened.read().compute_remaining_time() == 0


def test_recovery_requires_existing_state_and_matching_remote_binding(tmp_path):
    store = make_store(tmp_path)
    with pytest.raises(recovery.JournalError, match="missing"):
        recovery.Journal(store, plan(), recover=True)
    journal = recovery.Journal(store, plan())
    binding = remote()
    journal.start(0, 1, 40, remote=binding)
    reopened = recovery.Journal(store, plan(), recover=True)
    assert reopened.read().attempts[0].remote == binding
    with pytest.raises(ValueError, match="belongs"):
        reopened.start(1, 1, 40, remote=binding)
    for field in ("name", "project", "domain", "tree", "history", "pytest_args", "mode", "image"):
        value = ("different",) if field == "pytest_args" else "different"
        with pytest.raises(ValueError, match="different"):
            reopened.start(0, 1, 40, remote=replace(binding, **{field: value}))
    store.write({journal.key: None}, "remove journal")
    with pytest.raises(recovery.JournalError, match="missing"):
        recovery.Journal(store, plan(), recover=True)


def test_submission_claim_has_one_winner_and_survives_restart(tmp_path):
    remote_repo = make_remote(tmp_path)
    journals = [
        recovery.Journal(make_store(tmp_path, remote=remote_repo, name=str(i)), plan()) for i in range(2)
    ]
    journals[0].start(0, 1, 40, remote=remote())
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda i: journals[i].claim(0, 1, f"owner-{i}"), range(2)))
    assert sorted(results) == [False, True]
    winner = f"owner-{results.index(True)}"
    reopened = recovery.Journal(make_store(tmp_path, remote=remote_repo, name="reopen"), plan(), recover=True)
    assert reopened.read().attempts[0].submission_owner == winner
    assert reopened.claim(0, 1, winner) is False
    assert reopened.claim(0, 1, "another") is False
    reopened.finish(0, 1, 20, terminal=recovery.TerminalEvidence(remote(), "succeeded"))
    assert reopened.read().attempts[0].submission_owner == winner


def test_claim_requires_live_existing_unfinished_attempt(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    store = make_store(tmp_path)
    journal = recovery.Journal(store, plan())
    with pytest.raises(ValueError, match="not found"):
        journal.claim(0, 1, "owner")
    journal.start(0, 1, 40, remote=remote())
    assert journal.claim(0, 1, "owner")
    clock[0] += 100
    assert journal.claim(0, 1, "owner") is False
    assert journal.start(0, 1, 40, remote=remote()) == recovery.build_attempt_id("run-1", HEAD, "slow", 0, 1)
    store.write({journal.key: None}, "remove")
    with pytest.raises(recovery.JournalError, match="missing"):
        journal.claim(0, 1, "owner")


def test_legacy_journal_is_never_reset(tmp_path):
    store = make_store(tmp_path)
    journal = recovery.Journal(store, plan())
    body = b'{"version": 1}'
    store.write({journal.key: body}, "legacy")
    with pytest.raises(recovery.JournalError, match="version 1.*uncertain.*migration"):
        recovery.Journal(store, plan())
    assert store.read(journal.key, fresh=True) == body


def test_lost_claim_response_never_reauthorizes(tmp_path, monkeypatch):
    journal = recovery.Journal(make_store(tmp_path), plan())
    journal.start(0, 1, 40, remote=remote())
    transact = journal.store.transact

    def lose_response(decide, message):
        transact(decide, message)
        raise ConnectionError("response lost")

    monkeypatch.setattr(journal.store, "transact", lose_response)
    with pytest.raises(ConnectionError, match="response lost"):
        journal.claim(0, 1, "owner")
    monkeypatch.setattr(journal.store, "transact", transact)
    assert not journal.claim(0, 1, "owner")
    assert journal.read().attempts[0].submission_owner == "owner"


def test_claimed_attempt_cannot_release_budget_without_matching_terminal_evidence(tmp_path):
    journal = recovery.Journal(make_store(tmp_path), plan())
    journal.start(0, 1, 70, remote=remote())
    assert journal.claim(0, 1, "paused")
    for terminal in (
        None,
        recovery.TerminalEvidence(remote(1), "succeeded"),
        recovery.TerminalEvidence(remote(), "running"),
    ):
        with pytest.raises(ValueError, match="terminal"):
            journal.finish(0, 1, 0, terminal=terminal)
        with pytest.raises(ValueError, match="budget"):
            journal.start(1, 1, 31, remote=remote(1))
    assert journal.read().remaining == 30
    journal.finish(0, 1, 50, terminal=recovery.TerminalEvidence(remote(), "failed"))
    assert journal.read().remaining == 50


def test_claim_crossing_deadline_is_uncertain_and_never_reauthorized(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    journal = recovery.Journal(make_store(tmp_path), plan())
    journal.start(0, 1, 70, remote=remote())
    transact = journal.store.transact

    def cross_deadline(decide, message):
        result = transact(decide, message)
        clock[0] += 100
        return result

    monkeypatch.setattr(journal.store, "transact", cross_deadline)
    assert journal.claim(0, 1, "owner") is False
    monkeypatch.setattr(journal.store, "transact", transact)
    assert journal.claim(0, 1, "owner") is False
    assert journal.read().attempts[0].submission_owner == "owner"
    with pytest.raises(ValueError, match="terminal"):
        journal.finish(0, 1, 0)
    assert journal.read().remaining == 30


def test_cancellation_is_durable_and_preserves_uncertain_claims(tmp_path):
    store = make_store(tmp_path)
    journal = recovery.Journal(store, plan())
    journal.start(0, 1, 70, remote=remote())
    assert journal.claim(0, 1, "owner")
    journal.begin_cancel("shutdown")
    journal.begin_cancel("another reason")
    reopened = recovery.Journal(store, plan(), recover=True)
    state = reopened.read()
    assert state.status == "CANCELLING"
    assert state.cancel_reason == "shutdown"
    assert state.attempts[0].submission_owner == "owner"
    assert state.attempts[0].charged is None
    assert state.remaining == 30
    with pytest.raises(ValueError, match="cancel"):
        reopened.start(0, 1, 70, remote=remote())
    with pytest.raises(ValueError, match="cancel"):
        reopened.claim(0, 1, "owner")
    with pytest.raises(ValueError, match="terminal"):
        reopened.finish(0, 1, 0)
    reopened.finish(0, 1, 50, terminal=recovery.TerminalEvidence(remote(), "aborted"))
    assert reopened.read().status == "CANCELLING"
    assert reopened.read().remaining == 50


def test_version_three_journal_can_be_cancelled_without_losing_claim(tmp_path):
    store = make_store(tmp_path)
    journal = recovery.Journal(store, plan())
    journal.start(0, 1, 70, remote=remote())
    assert journal.claim(0, 1, "owner")
    body = store.read(journal.key, fresh=True)
    assert body is not None
    data = json.loads(body)
    data["version"] = 3
    data.pop("status")
    data.pop("cancel_reason")
    store.write({journal.key: json.dumps(data).encode()}, "old journal")
    assert journal.read().status == "ACTIVE"
    journal.begin_cancel("shutdown")
    state = recovery.Journal(store, plan(), recover=True).read()
    assert state.status == "CANCELLING"
    assert state.attempts[0].submission_owner == "owner"
    assert state.attempts[0].charged is None


@pytest.mark.parametrize("operation", ["start", "claim"])
def test_cancel_race_never_authorizes_after_cancel(tmp_path, operation):
    remote_repo = make_remote(tmp_path)
    journals = [
        recovery.Journal(make_store(tmp_path, remote=remote_repo, name=str(i)), plan()) for i in range(2)
    ]
    if operation == "claim":
        journals[0].start(0, 1, 40, remote=remote())
    barrier = Barrier(2)

    def authorize():
        barrier.wait()
        try:
            if operation == "start":
                journals[0].start(0, 1, 40, remote=remote())
            else:
                journals[0].claim(0, 1, "owner")
        except ValueError as exc:
            assert "cancel" in str(exc)

    def cancel():
        barrier.wait()
        journals[1].begin_cancel("shutdown")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(authorize), pool.submit(cancel)]
        for future in futures:
            future.result()
    before = journals[1].read()
    assert before.status == "CANCELLING"
    with pytest.raises(ValueError, match="cancel"):
        journals[0].start(1, 1, 10, remote=remote(1))
    with pytest.raises(ValueError, match="cancel"):
        journals[0].claim(0, 1, "other")
    assert journals[1].read() == before


def test_concurrent_cancellation_keeps_first_committed_reason(tmp_path):
    remote_repo = make_remote(tmp_path)
    journals = [
        recovery.Journal(make_store(tmp_path, remote=remote_repo, name=str(i)), plan()) for i in range(2)
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda i: journals[i].begin_cancel(f"reason-{i}"), range(2)))
    state = journals[0].read()
    assert state.status == "CANCELLING"
    assert state.cancel_reason in {"reason-0", "reason-1"}
    journals[1].begin_cancel("later")
    assert journals[1].read() == state


def test_invalid_cancellation_state_fails_closed(tmp_path):
    store = make_store(tmp_path)
    journal = recovery.Journal(store, plan())
    with pytest.raises(ValueError, match="reason"):
        journal.begin_cancel("")
    body = store.read(journal.key, fresh=True)
    assert body is not None
    data = json.loads(body)
    data["status"] = "CANCELLING"
    store.write({journal.key: json.dumps(data).encode()}, "invalid cancellation")
    with pytest.raises(recovery.JournalError):
        journal.start(0, 1, 10, remote=remote())


@pytest.mark.parametrize("operation", ["start", "claim"])
def test_cancel_wins_against_stale_authorization(tmp_path, monkeypatch, operation):
    remote_repo = make_remote(tmp_path)
    authorizer = recovery.Journal(make_store(tmp_path, remote=remote_repo, name="authorizer"), plan())
    canceller = recovery.Journal(make_store(tmp_path, remote=remote_repo, name="canceller"), plan())
    if operation == "claim":
        authorizer.start(0, 1, 40, remote=remote())
    ready, resume = Event(), Event()
    assert isinstance(authorizer.store, _state_store.StateStore)
    push = authorizer.store._push

    def pause_push(commit, tip):
        ready.set()
        assert resume.wait(30)
        return push(commit, tip)

    monkeypatch.setattr(authorizer.store, "_push", pause_push)

    def authorize():
        with pytest.raises(ValueError, match="cancel"):
            if operation == "start":
                authorizer.start(0, 1, 40, remote=remote())
            else:
                authorizer.claim(0, 1, "owner")

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(authorize)
        try:
            assert ready.wait(30)
            canceller.begin_cancel("shutdown")
        finally:
            resume.set()
        future.result()
    state = canceller.read()
    assert state.status == "CANCELLING"
    if operation == "start":
        assert not state.attempts
    else:
        assert state.attempts[0].submission_owner is None


def test_queue_intent_resets_when_queue_observation_ends(tmp_path):
    journal = recovery.Journal(make_store(tmp_path), plan())
    journal.start(0, 1, 70, remote=remote())
    journal.observe_queue(0, 1, queued=True, cancel=True)
    stopped = journal.observe_queue(0, 1, queued=False)
    assert stopped.queued_since is None
    assert not stopped.cancel_requested
    restarted = journal.observe_queue(0, 1, queued=True)
    assert restarted.queued_since is not None
    assert not restarted.cancel_requested
