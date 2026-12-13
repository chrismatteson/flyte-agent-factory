import secrets
import threading
from typing import cast

import pytest

from flyte_agent_factory._secret_account_lease import LeaseError
from flyte_agent_factory._secret_operation_journal import Journal, JournalError
from flyte_agent_factory._state_store import StateStore, Store
from tests.test_secret_account_lease import FakeAPI, lease


def op():
    return secrets.token_hex(32)


@pytest.fixture
def stores(tmp_path):
    import subprocess

    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    return [StateStore(str(remote), "journal", tmp_path / f"cache{i}", ttl=0) for i in range(2)]


def test_restart_and_ambiguous_results(stores):
    journal = Journal(stores[0], cluster="a" * 64)
    accounts = [op(), op()]
    operations = [op(), op()]
    from flyte_agent_factory._secret_account_lease import SecretAccountLease

    for index, (account, operation) in enumerate(zip(accounts, operations, strict=True)):
        api = FakeAPI()
        machine = SecretAccountLease(api, "namespace", f"secret-{index}", "uid-1")
        api.lose_response = True
        with pytest.raises(LeaseError, match="outcome may be unknown"):
            journal.acquire(account, machine, machine.read(), operation)
    restarted = Journal(stores[1], cluster="a" * 64)
    assert {r.operation for r in restarted.pending()} == set(operations)
    assert {r.account for r in restarted.pending()} == set(accounts)
    for operation in operations:
        assert restarted.status(operation) == "pending"
        machine = lease(FakeAPI())
        with pytest.raises(JournalError):
            restarted.acquire(op(), machine, machine.read(), operation)
    assert restarted.status(op()) is None


def test_delayed_response_and_no_reuse(stores):
    entered, release = threading.Event(), threading.Event()

    class Delayed(FakeAPI):
        def patch_namespaced_secret(self, *args, **kwargs):
            entered.set()
            assert release.wait(10)
            return super().patch_namespaced_secret(*args, **kwargs)

    operation, account = op(), op()
    machine = lease(Delayed())
    journal = Journal(stores[0], cluster="a" * 64)
    result = []
    thread = threading.Thread(
        target=lambda: result.append(journal.acquire(account, machine, machine.read(), operation))
    )
    thread.start()
    assert entered.wait(10)
    assert Journal(stores[1], cluster="a" * 64).status(operation) == "pending"
    other = lease(FakeAPI())
    with pytest.raises(JournalError):
        Journal(stores[1], cluster="a" * 64).acquire(account, other, other.read(), operation)
    release.set()
    thread.join(10)
    assert len(result) == 1
    assert Journal(stores[1], cluster="a" * 64).status(operation) == "confirmed"
    with pytest.raises(JournalError):
        journal.acquire(account, other, other.read(), operation)


def test_contention(stores):
    operation, account = op(), op()
    barrier = threading.Barrier(2)
    outcomes = []

    def reserve(store):
        machine = lease(FakeAPI())
        snapshot = machine.read()
        barrier.wait()
        try:
            Journal(store, cluster="a" * 64).acquire(account, machine, snapshot, operation)
            outcomes.append("won")
        except JournalError:
            outcomes.append("duplicate")

    threads = [threading.Thread(target=reserve, args=(store,)) for store in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["duplicate", "won"]


def test_storage_failure_prevents_submission():
    class Broken:
        atomic_multi_key_transactions = True

        def transact(self, decide, message):
            raise OSError("storage failed")

    api = FakeAPI()
    machine = lease(api)
    snapshot = machine.read()
    with pytest.raises(OSError):
        Journal(cast(Store, Broken()), cluster="a" * 64).acquire(op(), machine, snapshot, op())
    assert machine.read() == snapshot


def test_invalid_ids_and_corrupt_record(stores):
    journal = Journal(stores[0], cluster="a" * 64)
    machine = lease(FakeAPI())
    with pytest.raises(JournalError):
        journal.acquire(op(), machine, machine.read(), "../sensitive-path")
    operation = op()
    stores[0].write({f"secret-operation-journal/{operation}": b"bad"}, "test")
    with pytest.raises(JournalError):
        journal.status(operation)
    with pytest.raises(JournalError):
        journal.pending()
    with pytest.raises(JournalError):
        journal.acquire(op(), machine, machine.read(), operation)


def test_lease_commit_lost_response_stays_pending(stores):
    api = FakeAPI()
    machine = lease(api)
    journal = Journal(stores[0], cluster="a" * 64)
    account, operation = op(), op()
    snapshot = machine.read()
    api.lose_response = True
    with pytest.raises(LeaseError, match="outcome may be unknown"):
        journal.acquire(account, machine, snapshot, operation)
    assert machine.read().operation == operation
    record = Journal(stores[1], cluster="a" * 64).get(operation)
    assert record is not None
    assert record.status == "pending"
    assert record is not None
    assert record.account == account
    assert record.target == ("namespace", "secret", "uid-1")
    assert record.transition == "acquire"
    assert b"initial" not in stores[1].read(f"secret-operation-journal/{operation}", fresh=True)


def test_finish_records_each_submission(stores):
    machine = lease(FakeAPI())
    fenced = machine.fence(machine.acquire(machine.read()))
    journal = Journal(stores[0], cluster="a" * 64)
    account, claim, release = op(), op(), op()

    def cleanup(value):
        assert Journal(stores[1], cluster="a" * 64).status(claim) == "confirmed"
        assert Journal(stores[1], cluster="a" * 64).status(release) == "pending"
        return value

    result = journal.finish(
        account,
        machine,
        fenced,
        lambda: True,
        cleanup,
        claim,
        release,
        persist_operation=op(),
        cleanup=lambda: None,
    )
    assert result.state == "free"
    assert journal.status(claim) == journal.status(release) == "confirmed"
    claim_record, release_record = journal.get(claim), journal.get(release)
    assert claim_record is not None and release_record is not None
    assert claim_record.transition == "claim"
    assert release_record.transition == "release"


def test_confirmation_storage_failure_remains_pending(stores):
    class FailConfirmation:
        atomic_multi_key_transactions = True

        def __init__(self, store):
            self.store = store
            self.calls = 0

        def transact(self, decide, message):
            self.calls += 1
            if self.calls == 2:
                raise OSError("storage failed")
            return self.store.transact(decide, message)

    operation = op()
    machine = lease(FakeAPI())
    with pytest.raises(LeaseError, match="confirmation outcome may be unknown"):
        Journal(cast(Store, FailConfirmation(stores[0])), cluster="a" * 64).acquire(
            op(), machine, machine.read(), operation
        )
    assert Journal(stores[1], cluster="a" * 64).status(operation) == "pending"
    assert machine.read().operation == operation


def test_restart_records_target_and_transition(stores):
    machine = lease(FakeAPI())
    account, operation = op(), op()
    journal = Journal(stores[0], cluster="a" * 64)
    journal.acquire(account, machine, machine.read(), operation)
    record = Journal(stores[1], cluster="a" * 64).get(operation)
    assert record is not None
    assert record.account == account
    assert record.target == ("namespace", "secret", "uid-1")
    assert record.transition == "acquire"
    assert record.status == "confirmed"


def test_finish_failed_cleanup_does_not_confirm_release(stores):
    machine = lease(FakeAPI())
    fenced = machine.fence(machine.acquire(machine.read()))
    account, claim, release = op(), op(), op()
    journal = Journal(stores[0], cluster="a" * 64)
    with pytest.raises(LeaseError):
        journal.finish(
            account,
            machine,
            fenced,
            lambda: False,
            lambda value: value,
            claim,
            release,
            persist_operation=op(),
            cleanup=lambda: None,
        )
    assert journal.status(claim) == "confirmed"
    assert journal.status(release) == "pending"


def test_write_and_fence_record_transitions(stores):
    machine = lease(FakeAPI())
    journal = Journal(stores[0], cluster="a" * 64)
    account = op()
    held = journal.acquire(account, machine, machine.read(), op())
    write, fence = op(), op()
    held = journal.write(account, machine, held, held.holder, b"replacement", write)
    journal.fence(account, machine, held, fence)
    write_record, fence_record = journal.get(write), journal.get(fence)
    assert write_record is not None and fence_record is not None
    assert write_record.transition == "write"
    assert fence_record.transition == "fence"
    assert b"replacement" not in stores[1].read(f"secret-operation-journal/{write}", fresh=True)


def test_snapshot_from_other_target_is_rejected_before_reservation(stores):
    from flyte_agent_factory._secret_account_lease import SecretAccountLease

    machine = lease(FakeAPI())
    other = SecretAccountLease(FakeAPI(), "namespace", "another-secret", "uid-1")
    operation = op()
    with pytest.raises(LeaseError, match="Invalid snapshot"):
        Journal(stores[0], cluster="a" * 64).acquire(op(), other, machine.read(), operation)
    assert Journal(stores[1], cluster="a" * 64).status(operation) is None


def test_invalid_transition_cannot_be_confirmed(stores):
    machine = lease(FakeAPI())
    journal = Journal(stores[0], cluster="a" * 64)
    operation = op()
    with pytest.raises(LeaseError):
        journal.fence(op(), machine, machine.read(), operation)
    assert journal.status(operation) == "pending"


def test_failure_before_submission_remains_ambiguous(stores):
    class Offline(FakeAPI):
        def patch_namespaced_secret(self, *args, **kwargs):
            raise OSError("request not sent")

    machine = lease(Offline())
    account, operation = op(), op()
    before = machine.read()
    with pytest.raises(LeaseError, match="outcome may be unknown"):
        Journal(stores[0], cluster="a" * 64).acquire(account, machine, before, operation)
    assert machine.read() == before
    record = Journal(stores[1], cluster="a" * 64).get(operation)
    assert record is not None
    assert record.account == account
    assert record is not None
    assert record.status == "pending"


def test_finish_reused_release_cannot_claim_or_cleanup(stores):
    machine = lease(FakeAPI())
    fenced = machine.fence(machine.acquire(machine.read()))
    journal = Journal(stores[0], cluster="a" * 64)
    used = op()
    other = lease(FakeAPI())
    journal.acquire(op(), other, other.read(), used)
    called = []

    def cleanup(value):
        called.append(True)
        return value

    with pytest.raises(JournalError):
        journal.finish(
            op(),
            machine,
            fenced,
            lambda: True,
            cleanup,
            op(),
            used,
            persist_operation=op(),
            cleanup=lambda: None,
        )
    assert machine.read() == fenced
    assert not called


def test_confirmation_failure_reports_operation_and_phase(stores):
    class FailConfirmation:
        atomic_multi_key_transactions = True

        def transact(self, decide, message):
            if message == "confirm secret operation":
                raise OSError("sensitive details")
            return stores[0].transact(decide, message)

    machine = lease(FakeAPI())
    operation = op()
    with pytest.raises(LeaseError) as exc:
        Journal(cast(Store, FailConfirmation()), cluster="a" * 64).acquire(
            op(), machine, machine.read(), operation
        )
    assert exc.value.operation == operation
    assert exc.value.phase == "acquire"
    assert "sensitive details" not in str(exc.value)
    assert Journal(stores[1], cluster="a" * 64).status(operation) == "pending"


def test_finish_concurrent_reservation_shares_release_id(stores):
    release = op()
    barrier = threading.Barrier(2)
    outcomes = []
    cleaned = []

    def finish(store):
        machine = lease(FakeAPI())
        fenced = machine.fence(machine.acquire(machine.read()))
        barrier.wait()
        try:

            def cleanup(value):
                cleaned.append(True)
                return value

            Journal(store, cluster="a" * 64).finish(
                op(),
                machine,
                fenced,
                lambda: True,
                cleanup,
                op(),
                release,
                persist_operation=op(),
                cleanup=lambda: None,
            )
            outcomes.append("finished")
        except JournalError:
            outcomes.append("duplicate")

    threads = [threading.Thread(target=finish, args=(store,)) for store in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["duplicate", "finished"]
    assert cleaned == [True]


def test_finish_claim_confirmation_failure_never_cleans_up(stores):
    class FailAdvance:
        atomic_multi_key_transactions = True

        def transact(self, decide, message):
            if message == "advance secret finish":
                raise OSError("sensitive details")
            return stores[0].transact(decide, message)

    machine = lease(FakeAPI())
    fenced = machine.fence(machine.acquire(machine.read()))
    claim, release = op(), op()
    cleaned = []

    def cleanup(value):
        cleaned.append(True)
        return value

    with pytest.raises(LeaseError) as exc:
        Journal(cast(Store, FailAdvance()), cluster="a" * 64).finish(
            op(),
            machine,
            fenced,
            lambda: True,
            cleanup,
            claim,
            release,
            persist_operation=op(),
            cleanup=lambda: None,
        )
    assert exc.value.operation == claim
    assert exc.value.phase == "claim_confirmed"
    assert "sensitive details" not in str(exc.value)
    assert not cleaned
    assert machine.read().state == "cleaning"
    assert (
        Journal(stores[1], cluster="a" * 64).status(claim)
        == Journal(stores[1], cluster="a" * 64).status(release)
        == "pending"
    )


def test_finish_same_observation_cannot_be_reserved_twice(stores):
    machine = lease(FakeAPI())
    fenced = machine.fence(machine.acquire(machine.read()))
    journal = Journal(stores[0], cluster="a" * 64)
    with pytest.raises(LeaseError):
        journal.finish(
            op(),
            machine,
            fenced,
            lambda: False,
            lambda value: value,
            op(),
            op(),
            persist_operation=op(),
            cleanup=lambda: None,
        )
    called = []

    def cleanup(value):
        called.append(True)
        return value

    with pytest.raises(JournalError):
        Journal(stores[1], cluster="a" * 64).finish(
            op(),
            machine,
            fenced,
            lambda: True,
            cleanup,
            op(),
            op(),
            persist_operation=op(),
            cleanup=lambda: None,
        )
    assert not called


def test_finish_rejects_stores_without_atomic_transactions():
    from flyte_agent_factory._state_bucket import BucketStore, open_adapter

    class PartialWriteStore:
        def __init__(self):
            self.writes = {}

        def transact(self, decide, message):
            changes, _ = decide(self)
            key, value = next(iter(changes.items()))
            self.writes[key] = value
            raise OSError("partial write")

        def read(self, key):
            return self.writes.get(key)

    class UnknownStore:
        def transact(self, decide, message):
            raise AssertionError("transaction must not run")

    partial = PartialWriteStore()
    bucket = BucketStore(open_adapter("memory://"))
    calls: list[str] = []

    def verify():
        calls.append("verify")
        return True

    def cleanup(value):
        calls.append("cleanup")
        return value

    for store in (partial, UnknownStore(), bucket):
        machine = lease(FakeAPI())
        initial = machine.read()
        with pytest.raises(JournalError, match="atomic multi-key"):
            Journal(cast(Store, store), cluster="a" * 64).acquire(op(), machine, initial, op())
        assert machine.read() == initial
        fenced = machine.fence(machine.acquire(machine.read()))
        with pytest.raises(JournalError, match="atomic multi-key"):
            Journal(cast(Store, store), cluster="a" * 64).finish(
                op(),
                machine,
                fenced,
                verify,
                cleanup,
                op(),
                op(),
                persist_operation=op(),
                cleanup=lambda: None,
            )
        assert machine.read() == fenced
        assert calls == []
    assert partial.writes == {}
    assert bucket.snapshot(fresh=True).list() == []


def test_account_binding_and_unresolved_gate_survive_restart(stores):
    account, operation = op(), op()
    api = FakeAPI()
    machine = lease(api)
    api.lose_response = True
    with pytest.raises(LeaseError):
        Journal(stores[0], cluster=op()).acquire(account, machine, machine.read(), operation)
    # A mismatching observation cannot prove the earlier request failed.
    with pytest.raises(JournalError):
        Journal(stores[1], cluster=op()).acquire(account, lease(FakeAPI()), lease(FakeAPI()).read(), op())


def test_pending_blocks_distinct_operation_for_same_account(stores):
    account, cluster = op(), op()
    api = FakeAPI()
    machine = lease(api)
    api.lose_response = True
    with pytest.raises(LeaseError):
        Journal(stores[0], cluster=cluster).acquire(account, machine, machine.read(), op())
    other = lease(FakeAPI())
    with pytest.raises(JournalError):
        Journal(stores[1], cluster=cluster).acquire(account, other, other.read(), op())


def test_confirmed_account_cannot_change_cluster_or_target(stores):
    from flyte_agent_factory._secret_account_lease import SecretAccountLease

    account, cluster = op(), op()
    machine = lease(FakeAPI())
    Journal(stores[0], cluster=cluster).acquire(account, machine, machine.read(), op())
    other = SecretAccountLease(FakeAPI(), "namespace", "another-secret", "uid-1")
    with pytest.raises(JournalError):
        Journal(stores[1], cluster=cluster).acquire(account, other, other.read(), op())
    fresh = lease(FakeAPI())
    with pytest.raises(JournalError):
        Journal(stores[1], cluster=op()).acquire(account, fresh, fresh.read(), op())


def test_concurrent_distinct_operations_only_one_submits(stores):
    account, cluster = op(), op()
    entered, release = threading.Event(), threading.Event()

    class Delayed(FakeAPI):
        def patch_namespaced_secret(self, *args, **kwargs):
            entered.set()
            assert release.wait(10)
            return super().patch_namespaced_secret(*args, **kwargs)

    machine = lease(Delayed())
    thread = threading.Thread(
        target=lambda: Journal(stores[0], cluster=cluster).acquire(account, machine, machine.read(), op())
    )
    thread.start()
    try:
        assert entered.wait(10)
        other = lease(FakeAPI())
        with pytest.raises(JournalError):
            Journal(stores[1], cluster=cluster).acquire(account, other, other.read(), op())
        assert other.read().state == "free"
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive()


def test_legacy_record_does_not_silently_bind(stores):
    import json

    account, operation = op(), op()
    body = json.dumps(
        [account, "namespace", "secret", "uid-1", "acquire", "confirmed"], separators=(",", ":")
    ).encode()
    stores[0].write({f"secret-operation-journal/{operation}": body}, "legacy record")
    machine = lease(FakeAPI())
    with pytest.raises(JournalError, match="legacy"):
        Journal(stores[1], cluster=op()).acquire(account, machine, machine.read(), op())
    assert machine.read().state == "free"


def test_distinct_accounts_contend_for_same_target(stores):
    cluster = op()
    barrier = threading.Barrier(2)
    outcomes = []
    machines = [lease(FakeAPI()), lease(FakeAPI())]

    def acquire(store, machine):
        snapshot = machine.read()
        barrier.wait()
        try:
            Journal(store, cluster=cluster).acquire(op(), machine, snapshot, op())
            outcomes.append("submitted")
        except JournalError:
            outcomes.append("rejected")

    threads = [threading.Thread(target=acquire, args=pair) for pair in zip(stores, machines, strict=True)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert all(not thread.is_alive() for thread in threads)
    assert sorted(outcomes) == ["rejected", "submitted"]
    assert sorted(machine.read().state for machine in machines) == ["free", "held"]
    fresh = lease(FakeAPI())
    with pytest.raises(JournalError):
        Journal(stores[1], cluster=cluster).acquire(op(), fresh, fresh.read(), op())
    assert fresh.read().state == "free"


def test_reverse_binding_distinguishes_cluster_and_uid(stores):
    from flyte_agent_factory._secret_account_lease import SecretAccountLease

    cluster = op()
    first = lease(FakeAPI())
    Journal(stores[0], cluster=cluster).acquire(op(), first, first.read(), op())
    other_cluster = lease(FakeAPI())
    Journal(stores[1], cluster=op()).acquire(op(), other_cluster, other_cluster.read(), op())
    api = FakeAPI()
    api.secret["metadata"]["uid"] = "uid-2"
    other_uid = SecretAccountLease(api, "namespace", "secret", "uid-2")
    Journal(stores[1], cluster=cluster).acquire(op(), other_uid, other_uid.read(), op())


def test_unknown_legacy_record_blocks_other_account(stores):
    import json

    record = json.dumps(
        [op(), "namespace", "secret", "uid-1", "acquire", "confirmed"], separators=(",", ":")
    ).encode()
    stores[0].write({f"secret-operation-journal/{op()}": record}, "legacy record")
    machine = lease(FakeAPI())
    with pytest.raises(JournalError):
        Journal(stores[1], cluster=op()).acquire(op(), machine, machine.read(), op())
    assert machine.read().state == "free"


def test_legacy_binding_is_backfilled_and_blocks_alias(stores):
    import json

    account, cluster = op(), op()
    binding = json.dumps([cluster, "namespace", "secret", "uid-1"], separators=(",", ":")).encode()
    stores[0].write({f"secret-account-binding/{account}": binding}, "legacy binding")
    other = lease(FakeAPI())
    with pytest.raises(JournalError):
        Journal(stores[1], cluster=cluster).acquire(op(), other, other.read(), op())
    assert other.read().state == "free"
    original = lease(FakeAPI())
    Journal(stores[1], cluster=cluster).acquire(account, original, original.read(), op())
    reverse_keys = stores[0].snapshot(fresh=True).list("secret-target-binding")
    assert len(reverse_keys) == 1
    assert stores[0].read(reverse_keys[0]) == account.encode()


def test_alias_cannot_finish_or_cleanup(stores):
    cluster = op()
    original = lease(FakeAPI())
    Journal(stores[0], cluster=cluster).acquire(op(), original, original.read(), op())
    other = lease(FakeAPI())
    fenced = other.fence(other.acquire(other.read()))
    called = []

    def verify():
        called.append("verify")
        return True

    def cleanup(value):
        called.append("cleanup")
        return value

    with pytest.raises(JournalError):
        Journal(stores[1], cluster=cluster).finish(
            op(), other, fenced, verify, cleanup, op(), op(), persist_operation=op(), cleanup=lambda: None
        )
    assert other.read() == fenced
    assert called == []


def test_finish_rejects_legacy_callback_before_any_side_effect(stores):
    machine = lease(FakeAPI())
    fenced = machine.fence(machine.acquire(machine.read()))
    journal = Journal(stores[0], cluster="a" * 64)
    called = []

    def legacy(value):
        called.append(True)
        return value

    with pytest.raises((TypeError, LeaseError)):
        journal.finish(op(), machine, fenced, lambda: True, legacy, op(), op())  # type: ignore[call-arg]
    assert called == []
    assert machine.read() == fenced
    assert journal.pending() == []


def test_finish_confirms_persistence_before_cleanup(stores):
    machine = lease(FakeAPI())
    fenced = machine.fence(machine.acquire(machine.read()))
    journal = Journal(stores[0], cluster="a" * 64)
    claim, persist, release = op(), op(), op()
    calls = []

    def read_value(value):
        calls.append("read")
        return b"refreshed"

    def cleanup():
        calls.append("cleanup")
        assert machine.read().value == b"refreshed"
        assert machine.read().state == "cleaning"
        assert journal.status(claim) == "confirmed"
        assert journal.status(persist) == "confirmed"
        assert journal.status(release) == "pending"

    result = journal.finish(
        op(),
        machine,
        fenced,
        lambda: True,
        read_value,
        claim,
        release,
        persist_operation=persist,
        cleanup=cleanup,
    )
    assert calls == ["read", "cleanup"]
    assert result.state == "free"
    assert result.value == b"refreshed"
    assert journal.status(release) == "confirmed"


@pytest.mark.parametrize("missing", ["persist_operation", "cleanup"])
def test_finish_rejects_each_missing_phase_before_callback(stores, missing):
    machine = lease(FakeAPI())
    fenced = machine.fence(machine.acquire(machine.read()))
    journal = Journal(stores[0], cluster="a" * 64)
    called = []
    kwargs = {"persist_operation": op(), "cleanup": lambda: called.append("cleanup")}
    del kwargs[missing]

    def read_value(value):
        called.append("read")
        return value

    with pytest.raises(TypeError):
        journal.finish(op(), machine, fenced, lambda: True, read_value, op(), op(), **kwargs)
    assert called == []
    assert machine.read() == fenced
    assert journal.pending() == []


def test_finish_rejects_legacy_keyword_even_with_separate_phases(stores):
    machine = lease(FakeAPI())
    fenced = machine.fence(machine.acquire(machine.read()))
    journal = Journal(stores[0], cluster="a" * 64)
    called = []
    with pytest.raises(TypeError):
        journal.finish(  # type: ignore[call-arg]
            op(),
            machine,
            fenced,
            lambda: True,
            persist_and_cleanup=lambda value: called.append("legacy"),
            claim_operation=op(),
            release_operation=op(),
            persist_operation=op(),
            cleanup=lambda: called.append("cleanup"),
        )
    assert called == []
    assert machine.read() == fenced
    assert journal.pending() == []


def test_bucket_concurrent_acquires_fail_before_submission():
    from flyte_agent_factory._state_bucket import BucketStore, open_adapter

    store = BucketStore(open_adapter("memory://"))
    account, cluster = op(), op()
    machines = [lease(FakeAPI()), lease(FakeAPI())]
    snapshots = [machine.read() for machine in machines]
    barrier = threading.Barrier(2)
    outcomes = []

    def acquire(machine, snapshot):
        barrier.wait(timeout=10)
        try:
            Journal(store, cluster=cluster).acquire(account, machine, snapshot, op())
        except JournalError as error:
            outcomes.append(str(error))

    threads = [threading.Thread(target=acquire, args=pair) for pair in zip(machines, snapshots, strict=True)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert all(not thread.is_alive() for thread in threads)
    assert len(outcomes) == 2
    assert all("atomic multi-key" in outcome for outcome in outcomes)
    assert [machine.read() for machine in machines] == snapshots
    assert store.snapshot(fresh=True).list() == []


@pytest.mark.parametrize("backend", ["bucket", "volume"])
def test_acquisition_rejects_non_atomic_state_without_mutating_secret(backend, tmp_path):
    from flyte_agent_factory import _state_bucket, _state_volume

    store = (
        _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
        if backend == "bucket"
        else _state_volume.open_store(str(tmp_path / "volume"))
    )
    api = FakeAPI()
    machine = lease(api)
    before = machine.read()
    with pytest.raises(JournalError, match="atomic multi-key transactions"):
        Journal(store, cluster="a" * 64).acquire(op(), machine, before, op())
    assert machine.read() == before
    assert store.snapshot().list() == []
