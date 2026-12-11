"""Backend-independent checks for the submission/reclaim boundary."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, local

import pytest

from flyte_agent_factory import _lane_controller as controller
from flyte_agent_factory import _lane_dynamic_remote as dynamic
from flyte_agent_factory import _lane_recovery as recovery
from flyte_agent_factory import _state_bucket, _state_store, _state_volume
from tests.state_git import make_store
from tests.test_lane_controller import inputs


@pytest.fixture(params=["git", "volume", "bucket"])
def stores(request, tmp_path):
    first: _state_store.Store
    second: _state_store.Store
    if request.param == "git":
        first = make_store(tmp_path, retries=50)
        second = make_store(tmp_path, remote=tmp_path / "remote.git", name="second", retries=50)
    elif request.param == "volume":
        first = _state_volume.open_store(str(tmp_path / "volume"))
        second = _state_volume.open_store(str(tmp_path / "volume"))
    else:
        adapter = _state_bucket.open_adapter("memory://")
        first = _state_bucket.BucketStore(adapter)
        second = _state_bucket.BucketStore(adapter)
    return first, second


def setup_attempt(stores, *, acquire=True):
    first, second = stores
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    a = controller.Controller(first, snap, binding, "owner", 1)
    b = controller.Controller(second, snap, binding, "owner", 1, recover=True)
    execution = recovery.RemoteExecution(
        "name", "project", "domain", "tree", "history", (), "pytest", "image"
    )
    a.journal.start(0, 1, 1, remote=execution)
    if acquire:
        assert a.admission.acquire(snap.request_id, snap.head, snap.lane, 0, 1, "owner", execution)
    return a, b, execution


def test_reclaim_races_claim_across_independent_controllers(stores, monkeypatch):
    a, b, execution = setup_attempt(stores)
    barrier = Barrier(2)
    for store in stores:
        original = store.transact
        thread = local()

        def transact(decide, message, original=original, thread=thread):
            if message not in ("claim lane submission", "abandon unclaimed lane attempt"):
                return original(decide, message)

            def synchronized(view):
                result = decide(view)
                if not getattr(thread, "seen", False):
                    thread.seen = True
                    barrier.wait(timeout=10)
                return result

            return original(synchronized, message)

        monkeypatch.setattr(store, "transact", transact)

    def claim():
        try:
            return a.journal.claim(0, 1, "owner")
        except ValueError as exc:
            assert "finished" in str(exc)
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed = pool.submit(claim)
        reclaimed = pool.submit(b.admission.reclaim_unclaimed, b.journal, 0, 1, "owner", execution)
        won = claimed.result(timeout=20)
        reclaimed.result(timeout=20)
    attempt = b.journal.read().attempts[0]
    other = recovery.RemoteExecution("other", "project", "domain", "tree", "history", (), "pytest", "image")
    available = b.admission.acquire(a.snapshot.request_id, a.snapshot.head, "slow", 0, 1, "other", other)
    assert available is not won
    assert (attempt.submission_owner, attempt.charged) == (("owner", None) if won else (None, 0))


@pytest.mark.parametrize("message", ["abandon unclaimed lane attempt", "reclaim unclaimed lane admission"])
@pytest.mark.parametrize("after", [False, True])
def test_reclaim_recovers_from_interrupted_transaction(stores, monkeypatch, message, after):
    a, b, execution = setup_attempt(stores)
    original = stores[0].transact
    injected = False

    def interrupted(decide, current):
        nonlocal injected
        if current == message and not injected:
            injected = True
            if after:
                original(decide, current)
            raise OSError("lost response")
        return original(decide, current)

    monkeypatch.setattr(stores[0], "transact", interrupted)
    with pytest.raises(OSError, match="lost response"):
        a.admission.reclaim_unclaimed(a.journal, 0, 1, "owner", execution)
    assert injected
    b.admission.reclaim_unclaimed(b.journal, 0, 1, "owner", execution)
    with pytest.raises(ValueError, match="finished"):
        b.journal.claim(0, 1, "owner")
    other = recovery.RemoteExecution("other", "project", "domain", "tree", "history", (), "pytest", "image")
    assert b.admission.acquire(a.snapshot.request_id, a.snapshot.head, "slow", 0, 1, "other", other)


def test_lost_claim_reply_cannot_reclaim_or_claim_again(stores, monkeypatch):
    a, b, execution = setup_attempt(stores)
    original = stores[0].transact

    def lost(decide, message):
        result = original(decide, message)
        if message == "claim lane submission":
            raise OSError("lost claim reply")
        return result

    monkeypatch.setattr(stores[0], "transact", lost)
    with pytest.raises(OSError, match="lost claim reply"):
        a.journal.claim(0, 1, "owner")
    assert not b.journal.claim(0, 1, "owner")
    b.admission.reclaim_unclaimed(b.journal, 0, 1, "owner", execution)
    other = recovery.RemoteExecution("other", "project", "domain", "tree", "history", (), "pytest", "image")
    assert not b.admission.acquire(a.snapshot.request_id, a.snapshot.head, "slow", 0, 1, "other", other)


def test_late_acquisition_after_tombstone_is_released(stores):
    a, b, execution = setup_attempt(stores, acquire=False)
    b.admission.reclaim_unclaimed(b.journal, 0, 1, "owner", execution)
    assert a._acquire(0, 1, execution)
    with pytest.raises(ValueError, match="finished"):
        b.journal.claim(0, 1, "owner")
    other = recovery.RemoteExecution("other", "project", "domain", "tree", "history", (), "pytest", "image")
    assert b.admission.acquire(a.snapshot.request_id, a.snapshot.head, "slow", 0, 1, "other", other)
