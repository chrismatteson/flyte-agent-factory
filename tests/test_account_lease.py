import threading
from concurrent.futures import ThreadPoolExecutor
from typing import cast

import pytest

from flyte_agent_factory import _account_lease, _state_bucket, _state_store, _state_volume
from tests.state_git import make_remote, make_store


@pytest.fixture(params=["git", "memory", "volume"])
def stores(request, tmp_path):
    if request.param == "git":
        remote = make_remote(tmp_path)
        count = iter(range(100))
        return lambda: make_store(tmp_path, remote=remote, name=str(next(count)), retries=100)
    if request.param == "memory":
        adapter = _state_bucket.open_adapter("memory://")
        return lambda: _state_bucket.BucketStore(adapter, retries=100)
    return lambda: _state_volume.open_store(str(tmp_path / "volume"), retries=100)


def test_contention_and_stale_release(stores):
    start = threading.Barrier(4)
    instances = [stores() for _ in range(4)]

    def acquire(store):
        start.wait()
        return _account_lease.acquire(store, "account-a")

    with ThreadPoolExecutor(max_workers=4) as pool:
        tokens = list(pool.map(acquire, instances))
    winners = [token for token in tokens if token is not None]
    assert len(winners) == 1
    first = winners[0]
    assert _account_lease.release(stores(), "account-a", first)
    second = _account_lease.acquire(stores(), "account-a")
    assert second and second != first
    assert not _account_lease.release(stores(), "account-a", first)
    assert _account_lease.acquire(stores(), "account-a") is None
    assert _account_lease.release(stores(), "account-a", second)


def test_independent_accounts(stores):
    a = _account_lease.acquire(stores(), "account-a")
    b = _account_lease.acquire(stores(), "account-b")
    assert a and b and a != b
    assert not _account_lease.release(stores(), "account-b", a)
    assert _account_lease.acquire(stores(), "account-b") is None


@pytest.mark.parametrize("body", [b"", b"null", b"{}", b'{"holder": ""}', b'{"holder": 1}', b"broken"])
def test_malformed_state_fails_closed(stores, body):
    store = stores()
    key = _account_lease._key("account-a")
    store.write({key: body}, "test malformed lease")
    with pytest.raises(_account_lease.LeaseError):
        _account_lease.acquire(store, "account-a")
    with pytest.raises(_account_lease.LeaseError):
        _account_lease.release(store, "account-a", "a" * 64)
    assert store.read(key, fresh=True) == body


def test_storage_error_propagates():
    class BrokenStore:
        def transact(self, decide, message):
            raise OSError("storage unavailable")

    with pytest.raises(OSError):
        _account_lease.acquire(cast(_state_store.Store, BrokenStore()), "account-a")
    with pytest.raises(OSError):
        _account_lease.release(cast(_state_store.Store, BrokenStore()), "account-a", "a" * 64)


@pytest.mark.parametrize("account", ["", "   ", None])
def test_invalid_account_rejected(stores, account):
    with pytest.raises(ValueError):
        _account_lease.acquire(stores(), account)
