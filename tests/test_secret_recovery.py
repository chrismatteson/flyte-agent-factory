import logging
import secrets
import threading

import pytest

from flyte_agent_factory import _secret_credentials
from flyte_agent_factory._secret_account_lease import (
    LEASE_TTL_SECONDS,
    RECOVERY_GRACE_SECONDS,
    LeaseError,
    SecretAccountLease,
)
from flyte_agent_factory._secret_operation_journal import Journal
from flyte_agent_factory._secret_recovery import recover_dead_holder
from tests.test_secret_account_lease import REFUSED, FakeAPI, enc
from tests.test_secret_account_lease import stores as stores

DEAD_AFTER = LEASE_TTL_SECONDS + RECOVERY_GRACE_SECONDS


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def make_lease(api, clock):
    return SecretAccountLease(api, "namespace", "secret", "uid-1", clock=clock)


def held_by_crashed_pod(store, api, clock):
    """Acquire through the journal as a holder that then never renews or releases."""
    lease = make_lease(api, clock)
    account = "a" * 64
    journal = Journal(store, cluster="a" * 64)
    held = journal.acquire(account, lease, lease.read(), secrets.token_hex(32))
    return journal, account, lease, held


def test_crashed_holder_is_recovered_after_expiry(stores, caplog):
    api, clock = FakeAPI(), Clock()
    journal, account, lease, held = held_by_crashed_pod(stores[0], api, clock)
    clock.now += DEAD_AFTER + 1
    with caplog.at_level(logging.WARNING):
        assert recover_dead_holder(journal, account, lease, clock=clock, verify_dead=lambda _: True) is True
    freed = lease.read()
    assert (freed.state, freed.holder, freed.expires) == ("free", "", None)
    assert "Recovered Gemini account lease" in caplog.text
    assert held.holder[:12] in caplog.text
    # The account is usable again.
    journal.acquire(account, lease, freed, secrets.token_hex(32))


def test_slow_holder_is_not_recovered(stores):
    api, clock = FakeAPI(), Clock()
    journal, account, lease, held = held_by_crashed_pod(stores[0], api, clock)
    clock.now += DEAD_AFTER - 1  # silent for a long time, but inside the grace period
    assert recover_dead_holder(journal, account, lease, clock=clock) is False
    assert lease.read().state == "held"
    # A holder that keeps renewing is never presumed dead, however long it has run.
    renewed = held
    for _ in range(5):
        clock.now += LEASE_TTL_SECONDS - 1
        renewed = lease.renew(renewed)
    clock.now += DEAD_AFTER - 1
    assert recover_dead_holder(journal, account, lease, clock=clock) is False
    assert lease.read().state == "held"


def test_lease_without_expiry_is_never_recovered(stores):
    api, clock = FakeAPI(), Clock()
    api.secret["data"]["state"] = enc("held")
    api.secret["data"]["holder"] = api.secret["data"]["operation"] = enc("b" * 64)
    lease = make_lease(api, clock)
    assert lease.read().expires is None
    clock.now += 10 * DEAD_AFTER
    assert recover_dead_holder(Journal(stores[0], cluster="a" * 64), "a" * 64, lease, clock=clock) is False
    assert lease.read().state == "held"


def test_concurrent_recoverers_have_exactly_one_winner(stores):
    api, clock = FakeAPI(), Clock()
    journal, account, lease, _ = held_by_crashed_pod(stores[0], api, clock)
    clock.now += DEAD_AFTER + 1
    barrier = threading.Barrier(2)
    results = []

    def recover(store):
        barrier.wait()
        results.append(
            recover_dead_holder(
                Journal(store, cluster="a" * 64),
                account,
                make_lease(api, clock),
                clock=clock,
                verify_dead=lambda _: True,
            )
        )

    threads = [threading.Thread(target=recover, args=(store,)) for store in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [False, True]
    assert lease.read().state == "free"


def test_fenced_zombie_cannot_write_renew_or_close(stores):
    api, clock = FakeAPI(), Clock()
    journal, account, lease, zombie = held_by_crashed_pod(stores[0], api, clock)
    clock.now += DEAD_AFTER + 1
    assert recover_dead_holder(journal, account, lease, clock=clock, verify_dead=lambda _: True) is True
    before = lease.read()
    with pytest.raises(LeaseError):
        lease.renew(zombie)
    with pytest.raises(LeaseError):
        lease.write(zombie, zombie.holder, b"zombie-token", secrets.token_hex(32))
    with pytest.raises(REFUSED):
        journal.write(account, lease, zombie, zombie.holder, b"zombie-token", secrets.token_hex(32))
    with pytest.raises(REFUSED):
        journal.fence(account, lease, zombie, secrets.token_hex(32))
    after = lease.read()
    assert (after.state, after.value, after.version) == (before.state, before.value, before.version)
    # None of that left a pending record that would block the account.
    assert journal.pending() == []


def test_recoverer_with_a_stale_observation_loses_by_cas(stores):
    api, clock = FakeAPI(), Clock()
    journal, account, lease, held = held_by_crashed_pod(stores[0], api, clock)
    observed = lease.read()
    lease.renew(held)  # the holder was alive after all: the recoverer's observation is stale
    with pytest.raises(LeaseError):
        lease.fence(observed, secrets.token_hex(32))
    assert lease.read().state == "held"


def test_persisted_token_survives_recovery(stores):
    api, clock = FakeAPI(), Clock()
    journal, account, lease, held = held_by_crashed_pod(stores[0], api, clock)
    persisted = journal.write(account, lease, held, held.holder, b"persisted-token", secrets.token_hex(32))
    assert persisted.value == b"persisted-token"
    clock.now += DEAD_AFTER + 1  # the pod dies holding a later, unpersisted refresh
    assert recover_dead_holder(journal, account, lease, clock=clock, verify_dead=lambda _: True) is True
    assert lease.read().value == b"persisted-token"


def test_start_finds_crashed_holder_and_recovers_it(stores, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    api, clock = FakeAPI(), Clock()
    journal, account, lease, _ = held_by_crashed_pod(stores[0], api, clock)
    clock.now += DEAD_AFTER + 1
    monkeypatch.setattr(
        "flyte_agent_factory._secret_credentials.recover_dead_holder",
        lambda *args, **_: recover_dead_holder(*args, clock=clock, verify_dead=lambda _: True),
    )
    credentials = _secret_credentials.acquire(journal, account, lease)
    try:
        assert lease.read().state == "held"
    finally:
        credentials.close(lambda: True, lambda: True)
    assert lease.read().state == "free"


def test_start_still_refuses_a_live_holder(stores, monkeypatch):
    api, clock = FakeAPI(), Clock()
    journal, account, lease, _ = held_by_crashed_pod(stores[0], api, clock)
    clock.now += DEAD_AFTER - 1
    monkeypatch.setattr(
        "flyte_agent_factory._secret_credentials.recover_dead_holder",
        lambda *args, **_: recover_dead_holder(*args, clock=clock),
    )
    with pytest.raises(LeaseError):
        _secret_credentials.acquire(journal, account, lease)


def test_expired_live_holder_is_not_fenced_or_replaced(stores):
    api, clock = FakeAPI(), Clock()
    journal, account, lease, held = held_by_crashed_pod(stores[0], api, clock)
    clock.now += DEAD_AFTER + 1
    assert recover_dead_holder(journal, account, lease, clock=clock) is False
    with pytest.raises(LeaseError):
        _secret_credentials.acquire(journal, account, lease)
    observed = lease.read()
    assert (observed.state, observed.holder, observed.version) == ("held", held.holder, held.version)
    assert journal.pending() == []


def test_proof_must_remain_valid_after_claim(stores):
    api, clock = FakeAPI(), Clock()
    journal, account, lease, held = held_by_crashed_pod(stores[0], api, clock)
    clock.now += DEAD_AFTER + 1
    observations = []

    def verify_dead(observed):
        observations.append(observed.holder)
        return len(observations) == 1

    assert recover_dead_holder(journal, account, lease, clock=clock, verify_dead=verify_dead) is False
    assert observations == [held.holder, held.holder]
    assert lease.read().state == "cleaning"
    with pytest.raises(LeaseError):
        _secret_credentials.acquire(journal, account, lease)
