import base64
import copy
import json
from typing import Any, cast

import pytest
from kubernetes.client.exceptions import ApiException
from urllib3.exceptions import HTTPError

from flyte_agent_factory import _gemini_secret as store
from flyte_agent_factory._state_store import Store


class FakeClient:
    def __init__(self):
        self.secret: Any = {
            "metadata": {"resource_version": "1", "labels": {"keep": "yes"}},
            "data": {"token": base64.b64encode(b"old").decode(), "other": "a2VlcA=="},
        }
        self.error = None

    def read_namespaced_secret(self, name, namespace):
        if self.error:
            raise self.error
        return copy.deepcopy(self.secret)

    def patch_namespaced_secret(self, name, namespace, body, *, _content_type):
        assert _content_type == "application/merge-patch+json"
        if self.error:
            raise self.error
        if body["metadata"]["resourceVersion"] != self.secret["metadata"]["resource_version"]:
            raise ApiException(status=409, reason="sensitive-server-error")
        self.secret["data"].update(body["data"])
        self.secret["metadata"]["resource_version"] = str(
            int(self.secret["metadata"]["resource_version"]) + 1
        )


HOLDER = "a" * 64


class FakeLeaseStore:
    def __init__(self, owner):
        self.owner = owner

    def read(self, key, *, fresh):
        assert fresh is True
        if not callable(self.owner):
            return None
        return json.dumps({"holder": HOLDER if self.owner() is True else None}).encode()


def backend(client, owner=lambda: True):
    return store.KubernetesSecret(
        client, "namespace", "existing", "token", cast(Store, FakeLeaseStore(owner)), "account-a", HOLDER
    )


def test_fresh_reads_roundtrip_and_preserve_other_fields():
    client = FakeClient()
    first = backend(client)
    snapshot = first.read()
    payload = b"\x00\xff\x80credentials\n"
    first.update(snapshot, payload)
    assert first.read().value == payload
    assert client.secret["data"]["other"] == "a2VlcA=="
    assert client.secret["metadata"]["labels"] == {"keep": "yes"}
    backend(client).update(first.read(), b"next")
    assert first.read().value == b"next"


def test_competing_snapshots_and_conflict():
    client = FakeClient()
    first, second = backend(client), backend(client)
    a, b = first.read(), second.read()
    first.update(a, b"winner")
    with pytest.raises(store.SecretConflict):
        second.update(b, b"loser")
    assert first.read().value == b"winner"


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "?",
        "YQ",
        "YQ==\n",
        4,
        pytest.param(base64.b64encode(b"x" * (store.MAX_SECRET_BYTES + 1)).decode(), id="oversized"),
    ],
)
def test_rejects_bad_data(value):
    client = FakeClient()
    client.secret["data"]["token"] = value
    with pytest.raises(store.SecretError):
        backend(client).read()


@pytest.mark.parametrize("version", [None, "", 1, "1\n", " 1"])
def test_rejects_bad_version(version):
    client = FakeClient()
    client.secret["metadata"]["resource_version"] = version
    with pytest.raises(store.SecretError):
        backend(client).read()


def test_requires_ownership_for_each_operation():
    client = FakeClient()
    with pytest.raises(store.SecretError):
        backend(client, None).read()
    snapshot = backend(client).read()
    with pytest.raises(store.SecretError):
        backend(client, lambda: False).update(snapshot, b"new")
    assert backend(client).read().value == b"old"


def test_rejects_bad_payload_and_missing_key():
    client = FakeClient()
    secret = backend(client)
    snapshot = secret.read()
    for value in (b"", b"x" * (store.MAX_SECRET_BYTES + 1), "text"):
        with pytest.raises(store.SecretError):
            secret.update(snapshot, value)
    del client.secret["data"]["token"]
    with pytest.raises(store.SecretError):
        secret.read()


def test_errors_do_not_expose_server_or_payload(caplog):
    client = FakeClient()
    client.error = ApiException(status=500, reason="sensitive-server-error")
    with pytest.raises(store.SecretError) as raised:
        backend(client).read()
    assert "sensitive-server-error" not in str(raised.value)
    assert "sensitive-server-error" not in caplog.text
    assert raised.value.__cause__ is None


@pytest.mark.parametrize(
    "target",
    [
        ("bad/namespace", "name", "key"),
        ("ns", "../name", "key"),
        ("ns", "name", "bad/key"),
        ("ns", "name", ".."),
    ],
)
def test_rejects_unsafe_targets(target):
    namespace, name, key = target
    with pytest.raises(store.SecretError):
        store.KubernetesSecret(
            FakeClient(), namespace, name, key, cast(Store, FakeLeaseStore(lambda: True)), "account-a", HOLDER
        )


@pytest.mark.parametrize(
    "error",
    [ApiException(status=500, reason="secret-marker"), OSError("secret-marker"), HTTPError("secret-marker")],
)
@pytest.mark.parametrize("operation", ["read", "update"])
def test_expected_client_errors_are_sanitized(error, operation, caplog):
    client = FakeClient()
    secret = backend(client)
    snapshot = secret.read()
    client.error = error
    with pytest.raises(store.SecretError) as raised:
        secret.read() if operation == "read" else secret.update(snapshot, b"new")
    assert "secret-marker" not in str(raised.value)
    assert "secret-marker" not in caplog.text
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__


def test_expected_verifier_error_is_sanitized(caplog):
    from flyte_agent_factory._state_store import StateError

    def verify():
        raise StateError("secret-marker")

    with pytest.raises(store.SecretError) as raised:
        backend(FakeClient(), verify).read()
    assert "secret-marker" not in str(raised.value)
    assert "secret-marker" not in caplog.text
    assert raised.value.__suppress_context__


@pytest.mark.parametrize("operation", ["read", "update", "verify"])
def test_unexpected_errors_propagate(operation, caplog):
    client = FakeClient()
    secret = backend(client)
    snapshot = secret.read()
    if operation == "verify":

        def verify():
            raise TypeError("unexpected failure")

        secret = backend(client, verify)
    else:
        client.error = TypeError("unexpected failure")
    with pytest.raises(TypeError, match="unexpected failure"):
        secret.update(snapshot, b"token-marker") if operation == "update" else secret.read()
    assert "token-marker" not in caplog.text


def test_snapshot_rejected_after_release_and_reacquisition():
    from flyte_agent_factory import _account_lease, _state_bucket

    leases = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    client = FakeClient()
    first = _account_lease.acquire(leases, "account-a")
    assert first is not None
    secret = store.KubernetesSecret(client, "namespace", "existing", "token", leases, "account-a", first)
    snapshot = secret.read()
    same_lease = store.KubernetesSecret(client, "namespace", "existing", "token", leases, "account-a", first)
    assert same_lease.read().version == snapshot.version
    assert _account_lease.release(leases, "account-a", first)
    with pytest.raises(store.SecretError):
        secret.update(snapshot, b"stale")
    second = _account_lease.acquire(leases, "account-a")
    assert second is not None
    next_secret = store.KubernetesSecret(
        client, "namespace", "existing", "token", leases, "account-a", second
    )
    with pytest.raises(store.SecretError):
        next_secret.update(snapshot, b"stale")
    assert client.secret["metadata"]["resource_version"] == "1"


def test_snapshot_rejected_by_different_live_lease():
    from flyte_agent_factory import _account_lease, _state_bucket

    leases = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    client = FakeClient()
    first = _account_lease.acquire(leases, "account-a")
    second = _account_lease.acquire(leases, "account-b")
    assert first is not None and second is not None
    a = store.KubernetesSecret(client, "namespace", "existing", "token", leases, "account-a", first)
    b = store.KubernetesSecret(client, "namespace", "existing", "token", leases, "account-b", second)
    with pytest.raises(store.SecretError):
        b.update(a.read(), b"stale")
    assert client.secret["metadata"]["resource_version"] == "1"


@pytest.mark.parametrize("account, holder", [("", HOLDER), ("account-a", ""), ("account-a", True)])
def test_rejects_invalid_lease_identity(account, holder):
    with pytest.raises(store.SecretError):
        store.KubernetesSecret(
            FakeClient(),
            "namespace",
            "existing",
            "token",
            cast(Store, FakeLeaseStore(lambda: True)),
            account,
            holder,
        )


def test_malformed_lease_fails_closed():
    class MalformedLeaseStore:
        def read(self, key, *, fresh):
            return b"invalid"

    secret = store.KubernetesSecret(
        FakeClient(),
        "namespace",
        "existing",
        "token",
        cast(Store, MalformedLeaseStore()),
        "account-a",
        HOLDER,
    )
    with pytest.raises(store.SecretError, match="Ownership verification failed"):
        secret.read()
