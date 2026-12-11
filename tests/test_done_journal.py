from concurrent.futures import ThreadPoolExecutor

import pytest

from flyte_agent_factory import _done_journal as journal
from tests.state_git import make_remote, make_store


def test_restart_retry_and_atomic_next(tmp_path):
    remote = make_remote(tmp_path)
    a = journal.Journal(make_store(tmp_path, remote=remote, name="a"), "done/project")
    first, second = journal.create_request_id(), journal.create_request_id()
    a.enqueue(first, "same")
    a.enqueue(first, "same")
    a.enqueue(second, "same")
    activated = a.activate()
    assert activated is not None and activated.id == first
    a.retry(first, 2, 1234.5)
    b = journal.Journal(make_store(tmp_path, remote=remote, name="b"), "done/project")
    active = b.activate()
    assert active is not None
    assert (active.id, active.attempts, active.due_at) == (first, 2, 1234.5)
    following = b.finish(first, "superseded")
    assert following is not None and following.id == second
    assert b.finish(second, "done") is None
    state = b.read()
    assert [r.id for r in state.terminal] == [first, second]
    assert [r.outcome for r in state.terminal] == ["superseded", "done"]
    with pytest.raises(ValueError):
        b.enqueue(first, "different")


def test_concurrent_enqueues_and_activation(tmp_path):
    remote = make_remote(tmp_path)
    stores = [make_store(tmp_path, remote=remote, name=f"s{i}") for i in range(4)]
    journals = [journal.Journal(s, "done/project") for s in stores]
    ids = [journal.create_request_id() for _ in journals]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda pair: pair[0].enqueue(pair[1], "same"), zip(journals, ids, strict=True)))
        active = list(pool.map(lambda j: j.activate(), journals))
    assert all(r is not None for r in active)
    assert len({r.id for r in active if r is not None}) == 1
    state = journals[0].read()
    assert state.active is not None
    assert {state.active.id, *(r.id for r in state.queue)} == set(ids)


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b'{"version":1,"version":1,"queue":[],"active":null,"terminal":[]}',
        b"{}",
        b'{"version":1,"queue":[],"active":null,"terminal":[],"extra":1}',
    ],
)
def test_corrupt_state_fails_closed(tmp_path, body):
    store = make_store(tmp_path)
    store.write({"done/project": body}, "corrupt")
    j = journal.Journal(store, "done/project")
    with pytest.raises(journal.JournalError):
        j.enqueue("id", "note")
    assert store.read("done/project", fresh=True) == body


def test_selection_supersedes_waiting_request_atomically(tmp_path):
    j = journal.Journal(make_store(tmp_path), "done/project")
    j.enqueue("first", "first")
    j.activate()
    j.retry("first", 1, 100)
    j.enqueue("second", "second")
    selected = j.select()
    assert selected is not None and selected.id == "second"
    assert [(r.id, r.outcome) for r in j.read().terminal] == [("first", "superseded")]


def test_review_identity_survives_restart(tmp_path):
    j = journal.Journal(make_store(tmp_path), "done/project")
    j.enqueue("first", "done")
    j.activate()
    j.start_review("first", 3)
    active = j.read().active
    assert active is not None and active.review_round == 3


def test_concurrent_selection_supersedes_only_once(tmp_path):
    remote = make_remote(tmp_path)
    journals = [
        journal.Journal(make_store(tmp_path, remote=remote, name=f"s{i}"), "done/project") for i in range(4)
    ]
    journals[0].enqueue("first", "first")
    journals[0].activate()
    journals[0].retry("first", 1, 100)
    journals[0].enqueue("second", "second")
    with ThreadPoolExecutor(max_workers=4) as pool:
        selected = list(pool.map(lambda j: j.select(), journals))
    assert all(r is not None and r.id == "second" for r in selected)
    state = journals[0].read()
    assert [(r.id, r.outcome) for r in state.terminal] == [("first", "superseded")]


def test_enqueue_redacts_before_persisting_and_compares_safe_notes(tmp_path):
    store = make_store(tmp_path)
    j = journal.Journal(store, "done/project")
    token = "ghp_" + "a" * 36
    first = j.enqueue("id", f"credential {token}")
    assert token not in first.note
    stored = store.read("done/project", fresh=True)
    assert stored is not None and token.encode() not in stored
    assert j.enqueue("id", f"credential {token}") == first
    with pytest.raises(ValueError):
        j.enqueue("id", "different")


def test_review_and_retry_response_loss_and_stale_updates(tmp_path):
    j = journal.Journal(make_store(tmp_path), "done/project")
    j.enqueue("id", "note")
    j.activate()
    review = j.start_review("id", 1)
    assert j.start_review("id", 1) == review
    with pytest.raises(ValueError):
        j.start_review("id", 2)
    retry = j.retry("id", 2, 100)
    assert j.retry("id", 2, 100) == retry
    with pytest.raises(ValueError):
        j.retry("id", 1, 50)
    with pytest.raises(ValueError):
        j.retry("id", 2, 50)
    with pytest.raises(ValueError):
        j.start_review("id", 1)


def test_invalid_lifecycle_fails_closed(tmp_path):
    store = make_store(tmp_path)
    body = (
        b'{"version":1,"queue":[{"id":"id","note":"x","attempts":1,"due_at":5,"outcome":null}],'
        b'"active":null,"terminal":[]}'
    )
    store.write({"done/project": body}, "corrupt")
    j = journal.Journal(store, "done/project")
    with pytest.raises(journal.JournalError):
        j.activate()
    assert store.read("done/project", fresh=True) == body


def test_bounds_reject_without_dropping_requests(tmp_path, monkeypatch):
    j = journal.Journal(make_store(tmp_path), "done/project")
    monkeypatch.setattr(journal, "MAX_REQUESTS", 1)
    j.enqueue("first", "note")
    with pytest.raises(journal.JournalError):
        j.enqueue("second", "note")
    assert [r.id for r in j.read().queue] == ["first"]
    j.activate()
    for due in (float("nan"), float("inf"), 10**1000):
        with pytest.raises(ValueError):
            j.retry("first", 1, due)
    with pytest.raises(ValueError):
        j.start_review("first", journal.MAX_NUMBER + 1)
