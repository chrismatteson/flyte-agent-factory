import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from flyte_agent_factory import _account_lease, _state_bucket


@pytest.fixture
def store():
    return _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"), retries=100)


def test_one_acquirer_and_no_expired_takeover(store):
    barrier = threading.Barrier(2)

    def acquire():
        barrier.wait()
        return _account_lease.acquire_gemini(store, "account", 0)

    with ThreadPoolExecutor(max_workers=2) as pool:
        holders = list(pool.map(lambda _: acquire(), range(2)))
    assert len([holder for holder in holders if holder]) == 1
    assert _account_lease.acquire_gemini(store, "account", 1000) is None


def test_reset_journal_and_fence_old_holder(store):
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    _account_lease.reset_gemini(store, "account", holder, "operator", "confirmed dead", 301)
    snapshot = store.snapshot(fresh=True)
    journal = [json.loads(snapshot.read(key)) for key in snapshot.list("gemini-lease-journal")]
    assert any(item["transition"] == "reset" and item["holder"] == holder for item in journal)
    new_holder = _account_lease.acquire_gemini(store, "account", 302)
    assert new_holder and new_holder != holder
    assert not _account_lease.renew_gemini(store, "account", holder, 303)
    assert not _account_lease.release_gemini(store, "account", holder, 303)


def test_reset_refuses_concurrent_renewal(store, monkeypatch):
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    transact = store.transact

    def renew_before_reset(decide, message):
        if message == "reset Gemini account lease":
            assert _account_lease.renew_gemini(store, "account", holder, 301)
        return transact(decide, message)

    monkeypatch.setattr(store, "transact", renew_before_reset)
    with pytest.raises(_account_lease.LeaseError, match="changed"):
        _account_lease.reset_gemini(store, "account", holder, "operator", "confirmed dead", 301)


def test_fenced_write_and_journal(store):
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    assert _account_lease.renew_gemini(store, "account", holder, 1)
    assert _account_lease.fence_gemini(store, "account", "other", 2) is None
    fence = _account_lease.fence_gemini(store, "account", holder, 2)
    assert fence
    assert not _account_lease.renew_gemini(store, "account", holder, 3)
    assert not _account_lease.release_gemini(store, "account", holder, 3)
    assert _account_lease.acquire_gemini(store, "account", 3) is None
    assert not _account_lease.finish_gemini(store, "account", holder, "wrong", "written", 3)
    assert _account_lease.finish_gemini(store, "account", holder, fence, "written", 3, "abc123")
    snapshot = store.snapshot(fresh=True)
    bodies = [snapshot.read(key) for key in snapshot.list()]
    assert all(body is not None and b"secret-token" not in body for body in bodies)
    journal = [json.loads(snapshot.read(key)) for key in snapshot.list("gemini-lease-journal")]
    assert {item["transition"] for item in journal} == {"acquire", "renew", "fence", "finish"}
    assert next(item for item in journal if item["transition"] == "finish")["outcome"] == "written"
    assert _account_lease.read_gemini(store, "account")["state"] == "free"


def test_ambiguous_reset(store):
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    fence = _account_lease.fence_gemini(store, "account", holder, 1)
    assert fence
    assert _account_lease.mark_ambiguous_gemini(store, "account", holder, fence, 2)
    assert not _account_lease.finish_gemini(store, "account", holder, fence, "written", 3)
    assert _account_lease.acquire_gemini(store, "account", 500) is None
    with pytest.raises(_account_lease.LeaseError, match="not expired"):
        _account_lease.reset_gemini(store, "account", holder, "operator", "checked", 301)
    _account_lease.reset_gemini(store, "account", holder, "operator", "checked", 302)
    snapshot = store.snapshot(fresh=True)
    journal = [json.loads(snapshot.read(key)) for key in snapshot.list("gemini-lease-journal")]
    reset = next(item for item in journal if item["transition"] == "reset")
    assert reset["prior_state"] == "fenced" and reset["ambiguous"] is True


@pytest.mark.parametrize("winner", ["finish", "reset"])
def test_finish_reset_race(store, monkeypatch, winner):
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    fence = _account_lease.fence_gemini(store, "account", holder, 0)
    assert fence
    if winner == "finish":
        transact = store.transact

        def finish_before_reset(decide, message):
            if message == "reset Gemini account lease":
                assert _account_lease.finish_gemini(store, "account", holder, fence, "written", 301)
            return transact(decide, message)

        monkeypatch.setattr(store, "transact", finish_before_reset)
        with pytest.raises(_account_lease.LeaseError, match="changed"):
            _account_lease.reset_gemini(store, "account", holder, "operator", "checked", 301)
    else:
        _account_lease.reset_gemini(store, "account", holder, "operator", "checked", 301)
        assert not _account_lease.finish_gemini(store, "account", holder, fence, "written", 301)


def test_legacy_and_gemini_coexist(store):
    legacy = _account_lease.acquire(store, "account")
    assert legacy
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    assert _account_lease.release(store, "account", legacy)
    assert _account_lease.acquire(store, "account")
    assert _account_lease.release_gemini(store, "account", holder, 1)


@pytest.mark.parametrize("state", ["free", "held", "fenced"])
def test_malformed_gemini_record(store, state):
    key = _account_lease._gemini_key("account")
    store.write(
        {
            key: json.dumps(
                {"state": state, "holder": "bad", "operation": "bad", "expires": 0, "generation": "bad"}
            ).encode()
        },
        "bad record",
    )
    with pytest.raises(_account_lease.LeaseError):
        _account_lease.read_gemini(store, "account")
