"""The Gemini account lease in the factory state store: one live process per Google account.

Run against every backend that carries a single-key compare-and-set: the git state store, the bucket store
(in memory) and the volume store.
"""

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from flyte_agent_factory import _account_lease, _state_bucket, _state_volume
from tests.state_git import make_store

TTL = _account_lease.GEMINI_TTL_SECONDS


@pytest.fixture(params=["git", "bucket", "volume"])
def store(request, tmp_path):
    if request.param == "git":
        return make_store(tmp_path, retries=100)
    if request.param == "bucket":
        return _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"), retries=100)
    return _state_volume.open_store(str(tmp_path / "volume"), retries=100)


def test_one_acquirer_wins_a_race(store):
    barrier = threading.Barrier(2)

    def acquire():
        barrier.wait()
        return _account_lease.acquire_gemini(store, "account", 0)

    with ThreadPoolExecutor(max_workers=2) as pool:
        holders = list(pool.map(lambda _: acquire(), range(2)))
    assert len([holder for holder in holders if holder]) == 1


def test_a_second_holder_is_refused_while_the_first_is_live(store):
    first = _account_lease.acquire_gemini(store, "account", 0)
    assert first and first.generation == 1
    assert _account_lease.acquire_gemini(store, "account", 1) is None
    assert _account_lease.acquire_gemini(store, "account", TTL - 1) is None


def test_takeover_after_expiry_bumps_the_generation_and_fences_the_old_holder(store):
    old = _account_lease.acquire_gemini(store, "account", 0)
    assert old
    new = _account_lease.acquire_gemini(store, "account", TTL + 1)
    assert new and new.generation == old.generation + 1 and new.holder != old.holder
    # The old holder is refused everything: renewing, releasing and the write-back fence.
    assert not _account_lease.renew_gemini(store, "account", old, TTL + 2)
    assert not _account_lease.holds_gemini(store, "account", old, TTL + 1)
    assert not _account_lease.release_gemini(store, "account", old)
    assert _account_lease.holds_gemini(store, "account", new, TTL + 2)


def test_renewing_keeps_the_lease_live_past_its_first_expiry(store):
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    assert _account_lease.renew_gemini(store, "account", holder, TTL - 10)
    assert _account_lease.acquire_gemini(store, "account", TTL + 1) is None
    assert _account_lease.acquire_gemini(store, "account", 2 * TTL - 10 + 1) is not None


def test_release_frees_the_lease_and_keeps_the_generation_moving(store):
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    assert _account_lease.release_gemini(store, "account", holder)
    assert not _account_lease.holds_gemini(store, "account", holder, 1)
    again = _account_lease.acquire_gemini(store, "account", 1)
    assert again and again.generation == holder.generation + 1


def test_a_non_holder_cannot_renew_or_release(store):
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    stranger = _account_lease.GeminiLease("0" * 64, holder.generation)
    wrong_generation = _account_lease.GeminiLease(holder.holder, holder.generation + 1)
    for impostor in (stranger, wrong_generation):
        assert not _account_lease.renew_gemini(store, "account", impostor, 1)
        assert not _account_lease.release_gemini(store, "account", impostor)
        assert not _account_lease.holds_gemini(store, "account", impostor, 1)
    assert _account_lease.holds_gemini(store, "account", holder, 1)


def test_different_accounts_do_not_contend(store):
    one = _account_lease.acquire_gemini(store, "account-one", 0)
    two = _account_lease.acquire_gemini(store, "account-two", 0)
    assert one and two
    assert _account_lease.release_gemini(store, "account-one", one)
    assert _account_lease.holds_gemini(store, "account-two", two, 1)


def test_the_record_holds_no_credential(store):
    _account_lease.acquire_gemini(store, "account", 0)
    snapshot = store.snapshot(fresh=True)
    [key] = [k for k in snapshot.list() if k.startswith("gemini/account-leases/")]
    assert set(json.loads(snapshot.read(key))) == {"holder", "expires", "generation"}


def test_reset_frees_an_expired_lease_and_fences_its_holder(store):
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    with pytest.raises(_account_lease.LeaseError, match="not the one confirmed"):
        _account_lease.reset_gemini(store, "account", "0" * 64, "operator", "checked", TTL + 1)
    _account_lease.reset_gemini(store, "account", holder.holder, "operator", "checked", TTL + 1)
    assert not _account_lease.holds_gemini(store, "account", holder, 1)
    new = _account_lease.acquire_gemini(store, "account", TTL + 2)
    assert new and new.generation > holder.generation
    assert not _account_lease.renew_gemini(store, "account", holder, TTL + 3)


def test_reset_frees_a_live_lease_and_fences_its_holder(store):
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    assert _account_lease.holds_gemini(store, "account", holder, TTL - 1)
    with pytest.raises(_account_lease.LeaseError, match="not the one confirmed"):
        _account_lease.reset_gemini(store, "account", "0" * 64, "operator", "checked", TTL - 1)
    assert _account_lease.holds_gemini(store, "account", holder, TTL - 1)  # a wrong holder changes nothing
    _account_lease.reset_gemini(store, "account", holder.holder, "operator", "checked", TTL - 1)
    assert not _account_lease.holds_gemini(store, "account", holder, TTL - 1)
    assert not _account_lease.renew_gemini(store, "account", holder, TTL - 1)  # its heartbeat sees it lost
    assert not _account_lease.release_gemini(store, "account", holder)
    new = _account_lease.acquire_gemini(store, "account", TTL - 1)
    assert new and new.generation > holder.generation


def test_an_expired_lease_is_not_held_even_before_it_is_taken_over(store):
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    assert _account_lease.holds_gemini(store, "account", holder, TTL - 1)
    assert not _account_lease.holds_gemini(store, "account", holder, TTL)
    assert not _account_lease.holds_gemini(store, "account", holder, TTL + 100)
    # A renewal moves the expiry, so the fence follows it.
    assert _account_lease.renew_gemini(store, "account", holder, 100)
    assert _account_lease.holds_gemini(store, "account", holder, TTL + 50)


def test_reading_the_lease_names_its_holder_generation_and_expiry(store):
    assert _account_lease.read_gemini(store, "account") == (("", 0, 0))
    holder = _account_lease.acquire_gemini(store, "account", 10)
    assert holder
    assert _account_lease.read_gemini(store, "account") == (holder.holder, 1, 10 + TTL)


def test_reset_needs_an_operator_and_a_reason(store):
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    with pytest.raises(_account_lease.LeaseError, match="operator and a reason"):
        _account_lease.reset_gemini(store, "account", holder.holder, " ", "checked", TTL + 1)


def test_reset_refuses_a_concurrent_renewal(store, monkeypatch):
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    transact = store.transact

    def renew_before_reset(decide, message):
        if message == "reset Gemini account lease":
            assert _account_lease.renew_gemini(store, "account", holder, TTL + 1)
        return transact(decide, message)

    monkeypatch.setattr(store, "transact", renew_before_reset)
    with pytest.raises(_account_lease.LeaseError, match="changed"):
        _account_lease.reset_gemini(store, "account", holder.holder, "operator", "checked", TTL + 1)


def test_the_generic_lease_and_the_gemini_lease_coexist(store):
    generic = _account_lease.acquire(store, "account")
    assert generic
    holder = _account_lease.acquire_gemini(store, "account", 0)
    assert holder
    assert _account_lease.release(store, "account", generic)
    assert _account_lease.release_gemini(store, "account", holder)


@pytest.mark.parametrize("record", [b"not json", b"[]", b'{"holder": "bad", "expires": 0, "generation": 1}'])
def test_a_malformed_record_is_a_lease_error_not_a_free_lease(store, record):
    store.write({_account_lease._gemini_key("account"): record}, "bad record")
    with pytest.raises(_account_lease.LeaseError):
        _account_lease.acquire_gemini(store, "account", 0)
