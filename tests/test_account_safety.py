import threading
from concurrent.futures import ThreadPoolExecutor
from typing import cast

import pytest

from flyte_agent_factory import _account_safety, _state_bucket, _state_store, _state_volume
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


@pytest.mark.parametrize(
    "status,diagnostic",
    [
        (403, ""),
        (None, "Your account has been suspended"),
        (None, "This account was disabled"),
        (None, "Terms of Service refusal"),
        (None, "Refused due to Terms of Service"),
        (None, "Refusal due to Terms of Service"),
        (None, "HTTP 403"),
        (None, "PERMISSION_DENIED"),
        (None, "disabled for Terms of Service"),
        (None, "Your account has been disabled for violation of Terms of Service."),
        (None, "Account DISABLED FOR VIOLATION OF terms-of-service"),
        (None, "Account disabled for violation of the Terms of Service"),
    ],
)
def test_stop_persists_and_is_isolated(stores, status, diagnostic):
    _account_safety.observe(stores(), "account-a", status=status, diagnostic=diagnostic)
    assert not _account_safety.admit(stores(), "account-a")
    assert _account_safety.admit(stores(), "account-b")
    _account_safety.observe(stores(), "account-a", status=429, diagnostic="private credential")
    assert not _account_safety.admit(stores(), "account-a")
    body = stores().read(_account_safety._key("account-a"), fresh=True)
    assert b"private credential" not in body
    assert b"account-a" not in body


@pytest.mark.parametrize(
    "diagnostic",
    [
        "Account suspension may occur after repeated violations.",
        "Your account may be suspended.",
        "Your account was not suspended.",
        "The account suspension policy is described here.",
        "Terms of Service may cause a refusal.",
        "Please review the Terms of Service before continuing.",
        "A violation of Terms of Service may lead to an account being disabled.",
        "Account disabled for maintenance; see Terms of Service.",
    ],
)
def test_ordinary_terms_mentions_do_not_stop_account(stores, diagnostic):
    _account_safety.observe(stores(), "account-a", diagnostic=diagnostic)
    assert _account_safety.admit(stores(), "account-a")
    assert stores().read(_account_safety._key("account-a"), fresh=True) is None


@pytest.mark.parametrize("status,diagnostic", [(429, ""), (None, "HTTP 429")])
def test_rate_limit_does_not_stop_account(stores, status, diagnostic):
    _account_safety.observe(stores(), "account-a", status=status, diagnostic=diagnostic)
    assert _account_safety.admit(stores(), "account-a")
    assert stores().read(_account_safety._key("account-a"), fresh=True) is not None


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"null",
        b"{}",
        b'{"stopped": false, "rate_limited": 1}',
        b"broken",
        b'{"stopped": true, "stopped": false, "rate_limited": false}',
    ],
)
def test_malformed_state_fails_closed(stores, body):
    store = stores()
    key = _account_safety._key("account-a")
    store.write({key: body}, "test malformed safety state")
    with pytest.raises(_account_safety.SafetyStateError):
        _account_safety.admit(stores(), "account-a")
    with pytest.raises(_account_safety.SafetyStateError):
        _account_safety.observe(stores(), "account-a", status=429)
    assert store.read(key, fresh=True) == body


def test_concurrent_stop_and_rate_limit(stores):
    instances = [stores() for _ in range(4)]
    barrier = threading.Barrier(4)

    def observe(item):
        index, store = item
        barrier.wait()
        _account_safety.observe(store, "account-a", status=403 if index == 0 else 429)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(observe, enumerate(instances)))
    assert not _account_safety.admit(stores(), "account-a")
    assert (
        stores().read(_account_safety._key("account-a"), fresh=True)
        == b'{"stopped": true, "rate_limited": true}'
    )


def test_store_errors_propagate():
    class BrokenStore:
        def read(self, key, *, fresh=False):
            raise OSError("storage unavailable")

        def transact(self, decide, message):
            raise OSError("storage unavailable")

    with pytest.raises(OSError):
        _account_safety.admit(cast(_state_store.Store, BrokenStore()), "account-a")
    with pytest.raises(OSError):
        _account_safety.observe(cast(_state_store.Store, BrokenStore()), "account-a", status=403)


@pytest.mark.parametrize("account", ["", "   ", None])
def test_invalid_account_rejected(stores, account):
    with pytest.raises(ValueError):
        _account_safety.admit(stores(), account)
