import base64
import copy
import secrets
import subprocess
import threading

import pytest

from flyte_agent_factory._secret_account_lease import LeaseError, SecretAccountLease
from flyte_agent_factory._secret_operation_journal import Journal, JournalError
from flyte_agent_factory._state_store import StateStore

# Recovery is only reachable through the journal; a repeat on a used observation raises JournalError.
REFUSED = (LeaseError, JournalError)


def enc(value):
    return base64.b64encode(value.encode()).decode()


class FakeAPI:
    def __init__(self):
        self.lock = threading.Lock()
        self.secret = {
            "metadata": {"uid": "uid-1", "resourceVersion": "1"},
            "data": {
                "state": enc("free"),
                "holder": enc(""),
                "operation": enc(""),
                "credential": enc("initial"),
            },
        }
        self.lose_response = False

    def read_namespaced_secret(self, name, namespace):
        with self.lock:
            return copy.deepcopy(self.secret)

    def patch_namespaced_secret(self, name, namespace, body, *, _content_type):
        from kubernetes.client.exceptions import ApiException

        assert _content_type == "application/json-patch+json"
        with self.lock:
            for op in body[:2]:
                key = op["path"].split("/")[-1]
                if self.secret["metadata"][key] != op["value"]:
                    raise ApiException(status=409)
            for op in body[2:]:
                self.secret["data"][op["path"].split("/")[-1]] = op["value"]
            self.secret["metadata"]["resourceVersion"] += "x"
            if self.lose_response:
                self.lose_response = False
                raise OSError("sensitive server error")
            return copy.deepcopy(self.secret)


class LeaseForTest(SecretAccountLease):
    def acquire(self, snapshot, operation=None, holder_pod=""):
        return super().acquire(snapshot, operation or secrets.token_hex(32), holder_pod)

    def write(self, snapshot, holder, value, operation=None):
        return super().write(snapshot, holder, value, operation or secrets.token_hex(32))

    def fence(self, snapshot, operation=None):
        return super().fence(snapshot, operation or secrets.token_hex(32))


@pytest.fixture
def stores(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    return [StateStore(str(remote), "journal", tmp_path / f"cache{i}", ttl=0) for i in range(2)]


def finish(
    store,
    machine,
    snapshot,
    verify_dead,
    read_value,
    claim=None,
    release=None,
    cleanup=lambda: None,
):
    return Journal(store, cluster="a" * 64).finish(
        secrets.token_hex(32),
        machine,
        snapshot,
        verify_dead,
        read_value,
        claim or secrets.token_hex(32),
        release or secrets.token_hex(32),
        persist_operation=secrets.token_hex(32),
        cleanup=cleanup,
    )


def lease(api):
    return LeaseForTest(api, "namespace", "secret", "uid-1")


def test_concurrent_acquisition():
    api = FakeAPI()
    barrier = threading.Barrier(2)
    snapshots = [lease(api).read(), lease(api).read()]
    results = []

    def acquire(snapshot):
        barrier.wait()
        try:
            results.append(lease(api).acquire(snapshot))
        except LeaseError:
            results.append(None)

    threads = [threading.Thread(target=acquire, args=(s,)) for s in snapshots]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(result is not None for result in results) == 1


def test_write_and_recovery_in_both_orders(stores):
    api = FakeAPI()
    machine = lease(api)
    held = machine.acquire(machine.read())
    with pytest.raises(LeaseError):
        machine.write(held, "wrong", b"bad")
    stale = machine.read()
    written = machine.write(held, held.holder, b"refreshed")
    with pytest.raises(LeaseError):
        machine.fence(stale)
    recovering = machine.fence(written)
    with pytest.raises(LeaseError):
        machine.write(written, written.holder, b"late")
    assert recovering.value == b"refreshed"
    assert finish(stores[0], machine, recovering, lambda: True, lambda value: value).state == "free"


def test_delayed_request_and_lost_response_fail_closed():
    api = FakeAPI()
    machine = lease(api)
    free = machine.read()
    api.lose_response = True
    with pytest.raises(LeaseError, match="outcome"):
        machine.acquire(free)
    assert machine.read().state == "held"
    with pytest.raises(LeaseError):
        machine.acquire(free)


def test_uid_malformed_and_cleanup_fail_closed(stores):
    api = FakeAPI()
    machine = lease(api)
    held = machine.acquire(machine.read())
    recovering = machine.fence(held)
    with pytest.raises(LeaseError):
        finish(stores[0], machine, recovering, lambda: False, lambda value: value)
    assert machine.read().state == "cleaning"
    with pytest.raises(REFUSED):
        finish(stores[0], machine, recovering, lambda: True, lambda value: None)
    assert machine.read().state == "cleaning"
    api.secret["metadata"]["uid"] = "uid-2"
    with pytest.raises(LeaseError):
        machine.read()
    api.secret["metadata"]["uid"] = "uid-1"
    api.secret["data"]["state"] = enc("unexpected")
    with pytest.raises(LeaseError):
        machine.read()


def test_recovery_exceptions_and_replacement_leave_no_release(stores):
    api = FakeAPI()
    machine = lease(api)
    held = machine.acquire(machine.read())
    recovering = machine.fence(held)

    def failed_cleanup(value):
        raise OSError("credential must never appear in errors")

    with pytest.raises(LeaseError) as error:
        finish(stores[0], machine, recovering, lambda: True, failed_cleanup)
    assert "credential must never appear" not in str(error.value)
    assert machine.read().state == "cleaning"
    api.secret["metadata"]["uid"] = "replacement"
    with pytest.raises(REFUSED):
        finish(stores[0], machine, recovering, lambda: True, lambda value: value)
    assert api.secret["data"]["state"] == enc("cleaning")


def test_successful_cleanup_persists_before_release(stores):
    api = FakeAPI()
    machine = lease(api)
    held = machine.acquire(machine.read())
    recovering = machine.fence(held)
    seen = []

    def remove_home():
        # The credential must already be durable in the Secret, still claimed, when cleanup runs.
        observed = machine.read()
        seen.append((observed.state, observed.value))

    released = finish(
        stores[0], machine, recovering, lambda: True, lambda value: b"persisted", cleanup=remove_home
    )
    assert seen == [("cleaning", b"persisted")]
    assert released.state == "free"
    assert machine.read().value == b"persisted"
    assert "persisted" not in repr(released)


def test_ambiguous_operation_can_be_identified_after_response_loss():
    api = FakeAPI()
    machine = lease(api)
    api.lose_response = True
    with pytest.raises(LeaseError) as error:
        machine.acquire(machine.read())
    observed = machine.read()
    assert error.value.operation == observed.operation
    assert observed.state == "held"


@pytest.mark.parametrize(
    "namespace,name,uid",
    [
        ("../bad", "secret", "uid-1"),
        ("ns", "bad/name", "uid-1"),
        ("a" * 64, "secret", "uid-1"),
        ("ns", "secret", "\n"),
    ],
)
def test_invalid_target(namespace, name, uid):
    with pytest.raises(LeaseError):
        SecretAccountLease(FakeAPI(), namespace, name, uid)


def test_invalid_public_inputs_fail_without_attribute_errors():
    machine = lease(FakeAPI())
    for operation in (machine.acquire, machine.fence):
        with pytest.raises(LeaseError):
            operation(None)
    with pytest.raises(LeaseError):
        machine.write(None, None, b"x")
    with pytest.raises(LeaseError):
        machine.finish(None, None, None)


def test_direct_finish_fails_closed_before_callbacks_or_secret_mutation():
    class CountingAPI(FakeAPI):
        patches = 0

        def patch_namespaced_secret(self, *args, **kwargs):
            self.patches += 1
            return super().patch_namespaced_secret(*args, **kwargs)

    api = CountingAPI()
    machine = SecretAccountLease(api, "namespace", "secret", "uid-1")
    recovering = machine.fence(machine.acquire(machine.read(), secrets.token_hex(32)), secrets.token_hex(32))
    before, patches = copy.deepcopy(api.secret), api.patches
    calls: list[object] = []

    def callback(*args):
        calls.append(args)
        return b"never"

    def verify_dead():
        calls.append("dead")
        return True

    with pytest.raises(LeaseError, match="Journal.finish"):
        machine.finish(recovering, verify_dead, callback)
    with pytest.raises(LeaseError, match="Journal.finish"):
        machine.finish(
            recovering, lambda: True, callback, secrets.token_hex(32), release_operation=secrets.token_hex(32)
        )
    assert calls == []
    assert api.patches == patches
    assert api.secret == before
    assert machine.read().state == "recovering"


def test_unexpected_errors_propagate():
    class BrokenAPI(FakeAPI):
        def read_namespaced_secret(self, name, namespace):
            raise TypeError("programming error")

    with pytest.raises(TypeError, match="programming error"):
        lease(BrokenAPI()).read()


def test_delayed_write_is_fenced_before_server_applies_it():
    class DelayedAPI(FakeAPI):
        def __init__(self):
            super().__init__()
            self.entered = threading.Event()
            self.resume = threading.Event()
            self.delay = False

        def patch_namespaced_secret(self, name, namespace, body, *, _content_type):
            if self.delay and threading.current_thread().name == "writer":
                self.entered.set()
                assert self.resume.wait(10)
            return super().patch_namespaced_secret(name, namespace, body, _content_type=_content_type)

    api = DelayedAPI()
    machine = lease(api)
    held = machine.acquire(machine.read())
    api.delay = True
    errors = []

    def write():
        try:
            machine.write(held, held.holder, b"late")
        except LeaseError as error:
            errors.append(error)

    thread = threading.Thread(target=write, name="writer")
    thread.start()
    assert api.entered.wait(10)
    recovering = machine.fence(held)
    api.resume.set()
    thread.join(10)
    assert not thread.is_alive()
    assert len(errors) == 1
    assert machine.read().value == recovering.value == b"initial"


def test_replaced_secret_with_same_version_rejects_stale_patch():
    api = FakeAPI()
    machine = lease(api)
    free = machine.read()
    api.secret["metadata"]["uid"] = "new-uid"
    with pytest.raises(LeaseError):
        machine.acquire(free)
    assert api.secret["data"]["state"] == enc("free")


def test_lost_recovery_response_is_identifiable(stores):
    api = FakeAPI()
    machine = lease(api)
    recovering = machine.fence(machine.acquire(machine.read()))
    api.lose_response = True
    with pytest.raises(LeaseError) as error:
        finish(stores[0], machine, recovering, lambda: True, lambda value: value)
    observed = machine.read()
    assert observed.state == "cleaning"
    assert error.value.operation == observed.operation


@pytest.mark.parametrize(
    "value", [None, b"", b"x" * (1024 * 1024 + 1), "text"], ids=["none", "empty", "oversize", "text"]
)
def test_invalid_credentials_are_rejected(value):
    api = FakeAPI()
    machine = lease(api)
    held = machine.acquire(machine.read())
    with pytest.raises(LeaseError):
        machine.write(held, held.holder, value)
    assert machine.read().value == b"initial"


def test_expected_transport_errors_hide_payload():
    class BrokenAPI(FakeAPI):
        def read_namespaced_secret(self, name, namespace):
            raise OSError("sensitive payload")

    with pytest.raises(LeaseError) as error:
        lease(BrokenAPI()).read()
    assert "sensitive payload" not in str(error.value)
    assert error.value.__cause__ is None


def test_claim_excludes_concurrent_and_stale_cleanup(stores):
    api = FakeAPI()
    machine = lease(api)
    recovering = machine.fence(machine.acquire(machine.read()))
    entered = threading.Event()
    resume = threading.Event()
    calls = []

    def cleanup(value):
        calls.append(value)
        entered.set()
        assert resume.wait(10)
        return value

    thread = threading.Thread(target=lambda: finish(stores[0], machine, recovering, lambda: True, cleanup))
    thread.start()
    assert entered.wait(10)
    with pytest.raises(REFUSED):
        finish(stores[1], machine, recovering, lambda: True, cleanup)
    with pytest.raises(LeaseError):
        machine.acquire(machine.read())
    resume.set()
    thread.join(10)
    assert not thread.is_alive()
    machine.acquire(machine.read())
    with pytest.raises(REFUSED):
        finish(stores[1], machine, recovering, lambda: True, cleanup)
    assert calls == [b"initial"]


def test_claim_survives_restart_and_ambiguous_response(stores):
    api = FakeAPI()
    machine = lease(api)
    recovering = machine.fence(machine.acquire(machine.read()))
    claim = secrets.token_hex(32)
    release = secrets.token_hex(32)
    api.lose_response = True
    calls = []
    with pytest.raises(LeaseError):
        finish(stores[0], machine, recovering, lambda: calls.append(1), lambda value: value, claim, release)
    restarted = lease(api)
    observed = restarted.read()
    assert observed.state == "cleaning" and observed.operation == claim
    with pytest.raises(LeaseError):
        finish(stores[1], restarted, observed, lambda: True, lambda value: value)
    assert calls == []


def test_snapshot_is_immutable_and_unrelated_data_is_preserved():
    api = FakeAPI()
    api.secret["data"]["other"] = enc("untouched")
    machine = lease(api)
    snapshot = machine.read()
    with pytest.raises(TypeError):
        snapshot._data[0] = ("other", enc("changed"))
    machine.acquire(snapshot)
    assert api.secret["data"]["other"] == enc("untouched")


def test_operation_id_is_caller_supplied_and_recoverable():
    api = FakeAPI()
    machine = SecretAccountLease(api, "namespace", "secret", "uid-1")
    operation = secrets.token_hex(32)
    api.lose_response = True
    with pytest.raises(LeaseError) as error:
        machine.acquire(machine.read(), operation)
    assert error.value.operation == operation == lease(api).read().operation
    with pytest.raises(LeaseError):
        machine.fence(machine.read(), "invalid")


def test_invalid_cleanup_result_keeps_claim(stores):
    api = FakeAPI()
    machine = lease(api)
    recovering = machine.fence(machine.acquire(machine.read()))
    with pytest.raises(LeaseError):
        finish(stores[0], machine, recovering, lambda: True, lambda value: None)
    assert machine.read().state == "cleaning"


def test_lost_release_response_is_identifiable(stores):
    api = FakeAPI()
    machine = lease(api)
    recovering = machine.fence(machine.acquire(machine.read()))
    release = secrets.token_hex(32)

    def lose_release_response():
        api.lose_response = True

    with pytest.raises(LeaseError) as error:
        finish(
            stores[0],
            machine,
            recovering,
            lambda: True,
            lambda value: value,
            secrets.token_hex(32),
            release,
            cleanup=lose_release_response,
        )
    observed = machine.read()
    assert observed.state == "free"
    assert error.value.operation == observed.operation == release


def test_configured_key_is_used_for_all_transitions():
    api = FakeAPI()
    api.secret["data"]["token.json"] = api.secret["data"].pop("credential")
    api.secret["data"]["credential"] = enc("unrelated")
    machine = SecretAccountLease(api, "namespace", "secret", "uid-1", key="token.json")
    held = machine.acquire(machine.read(), "a" * 64)
    written = machine.write(held, held.holder, b"refreshed", "b" * 64)
    assert machine.renew(written).value == b"refreshed"
    assert api.secret["data"]["token.json"] == enc("refreshed")
    assert api.secret["data"]["credential"] == enc("unrelated")
    with pytest.raises(LeaseError):
        SecretAccountLease(api, "namespace", "secret", "uid-1").write(
            written, held.holder, b"wrong", "c" * 64
        )


@pytest.mark.parametrize("key", ["state", "holder", "operation", "expires", "bad/key"])
def test_invalid_credential_key_is_rejected(key):
    with pytest.raises(LeaseError):
        SecretAccountLease(FakeAPI(), "namespace", "secret", "uid-1", key=key)


def test_journal_recovery_persists_configured_key(stores):
    api = FakeAPI()
    api.secret["data"]["token"] = api.secret["data"].pop("credential")
    machine = SecretAccountLease(api, "namespace", "secret", "uid-1", key="token")
    journal = Journal(stores[0], cluster="a" * 64)
    account = "b" * 64
    held = journal.acquire(account, machine, machine.read(), "1" * 64)
    written = journal.write(account, machine, held, held.holder, b"updated", "2" * 64)
    fenced = journal.fence(account, machine, written, "3" * 64)
    released = journal.finish(
        account,
        machine,
        fenced,
        lambda: True,
        lambda value: value + b"!",
        "4" * 64,
        "5" * 64,
        persist_operation="6" * 64,
        cleanup=lambda: None,
    )
    assert released.state == "free"
    assert released.value == b"updated!"
    assert api.secret["data"]["token"] == enc("updated!")
    assert "credential" not in api.secret["data"]
