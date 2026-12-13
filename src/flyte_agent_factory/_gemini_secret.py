"""Optional Kubernetes Secret storage for callers holding a Gemini account lease.

Construct KubernetesSecret with an injected CoreV1Api, namespace, existing Secret
name, data key, lease store, account, and acquired holder token. Call read()
only after acquiring the lease, then update(snapshot, new_bytes) while still
holding it. Each operation checks ownership; a false result or verifier failure
stops the operation. Expected store failures are reported as SecretError; other exceptions propagate.

The service account needs get and patch on that named Secret. This module does
not configure Kubernetes or establish compatibility with any Union backend.
The separate ownership check cannot fence a concurrent administrative reset,
a provider refresh crash, or unauthorized writers. Resource-version conflicts
must be handled by the caller; an ambiguous update failure must not be retried
blindly because the server may have committed it.
"""

import base64
import binascii
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from flyte_agent_factory import _account_lease, _gemini_target
from flyte_agent_factory._state_store import StateError, Store

MAX_SECRET_BYTES = 1024 * 1024


class SecretError(RuntimeError):
    """A Secret operation failed without exposing its contents."""


class SecretConflict(SecretError):
    """A Secret changed since it was read."""


class SecretClient(Protocol):
    """The CoreV1Api operations used by this backend."""

    def read_namespaced_secret(self, name: str, namespace: str) -> Any:
        """Read an existing Secret."""
        ...

    def patch_namespaced_secret(self, name: str, namespace: str, body: Any, *, _content_type: str) -> Any:
        """Patch an existing Secret."""
        ...


@dataclass(frozen=True)
class SecretSnapshot:
    """Opaque value and version read under the caller's lease."""

    value: bytes = field(repr=False)
    version: str = field(repr=False)
    _target: tuple[str, str, str] = field(repr=False)
    _holder: str = field(repr=False)


def _get_field(value: Any, name: str) -> Any:
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _valid_version(version: Any) -> bool:
    return (
        isinstance(version, str)
        and bool(version)
        and version.isprintable()
        and not any(c.isspace() for c in version)
    )


def _validate_value(value: Any) -> bytes:
    if not isinstance(value, bytes) or not 0 < len(value) <= MAX_SECRET_BYTES:
        raise SecretError("Invalid Secret payload")
    return value


class KubernetesSecret:
    """Read and conditionally update one key in an existing Kubernetes Secret."""

    def __init__(
        self,
        client: SecretClient,
        namespace: str,
        name: str,
        key: str,
        lease_store: Store,
        account: str,
        holder: str,
    ) -> None:
        if not _gemini_target.valid(namespace, name, key):
            raise SecretError("Invalid Secret target")
        try:
            self._lease_key = _account_lease._key(account)
        except ValueError:
            raise SecretError("Invalid lease identity") from None
        if not isinstance(holder, str) or not re.fullmatch(r"[0-9a-f]{64}", holder):
            raise SecretError("Invalid lease identity")
        self._client = client
        self._namespace = namespace
        self._name = name
        self._key = key
        self._target = (namespace, name, key)
        self._lease_store = lease_store
        self._holder = holder

    def _check_ownership(self) -> None:
        try:
            body = self._lease_store.read(self._lease_key, fresh=True)
            owned = _account_lease._read_holder(body) == self._holder
        except (StateError, _account_lease.LeaseError):
            raise SecretError("Ownership verification failed") from None
        if owned is not True:
            raise SecretError("Ownership verification failed")

    def read(self) -> SecretSnapshot:
        """Read current bytes and resource version after verifying lease ownership."""
        from kubernetes.client.exceptions import ApiException
        from urllib3.exceptions import HTTPError

        self._check_ownership()
        try:
            secret = self._client.read_namespaced_secret(self._name, self._namespace)
        except (ApiException, HTTPError, OSError):
            raise SecretError("Secret read failed") from None
        metadata = _get_field(secret, "metadata")
        version = _get_field(metadata, "resource_version")
        if version is None:
            version = _get_field(metadata, "resourceVersion")
        data = _get_field(secret, "data")
        if not _valid_version(version) or not isinstance(data, dict):
            raise SecretError("Malformed Secret")
        encoded = data.get(self._key)
        if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_SECRET_BYTES + 2) // 3):
            raise SecretError("Invalid Secret payload")
        try:
            value = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise SecretError("Invalid Secret payload") from None
        if base64.b64encode(value).decode("ascii") != encoded:
            raise SecretError("Invalid Secret payload")
        return SecretSnapshot(_validate_value(value), version, self._target, self._holder)

    def update(self, snapshot: SecretSnapshot, value: bytes) -> None:
        """Replace the selected key if the Secret still has the snapshot's version."""
        from kubernetes.client.exceptions import ApiException
        from urllib3.exceptions import HTTPError

        self._check_ownership()
        if (
            not isinstance(snapshot, SecretSnapshot)
            or snapshot._target != self._target
            or snapshot._holder != self._holder
            or not _valid_version(snapshot.version)
        ):
            raise SecretError("Invalid Secret snapshot")
        encoded = base64.b64encode(_validate_value(value)).decode("ascii")
        body = {"metadata": {"resourceVersion": snapshot.version}, "data": {self._key: encoded}}
        try:
            self._client.patch_namespaced_secret(
                self._name, self._namespace, body, _content_type="application/merge-patch+json"
            )
        except ApiException as exc:
            if exc.status == 409:
                raise SecretConflict("Secret update conflicted") from None
            raise SecretError("Secret update failed; outcome may be unknown") from None
        except (HTTPError, OSError):
            raise SecretError("Secret update failed; outcome may be unknown") from None
