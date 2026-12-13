"""One Secret serializes account ownership and credential updates.

The caller pins an existing Secret UID and must provision its four data keys.
Recovery goes through `Journal.finish`, which requires independent process-death verification
and durable credential persistence before cleanup and release. This does not defend against direct Secret
writers, escaped processes, or a verifier that reports death incorrectly. The Gemini
adapter (`_gemini.py`) uses it for account ownership.

Every transition requires a unique operation ID durably recorded by the caller
before the request. A cleanup claim is never transferable, including after
worker death or an ambiguous response. Callbacks must finish all side effects
before returning and must not expose credential data in exceptions.
"""

from __future__ import annotations

import base64
import binascii
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, NoReturn

from . import _gemini_target, _secret_holder_pod
from ._gemini_secret import MAX_SECRET_BYTES, SecretClient, _get_field, _valid_version

# A holder renews every HEARTBEAT_SECONDS and each renewal pushes its expiry LEASE_TTL_SECONDS out. A
# recoverer waits a further RECOVERY_GRACE_SECONDS before seeking independent proof of containment.
# Expiry alone does not establish that a holder or its descendants have stopped.
HEARTBEAT_SECONDS = 60
LEASE_TTL_SECONDS = 300
RECOVERY_GRACE_SECONDS = 300

_KEEP: Any = object()  # "leave the recorded expiry as it is"


class LeaseError(RuntimeError):
    """The operation could not safely complete."""

    def __init__(self, message: str, *, operation: str | None = None, phase: str | None = None) -> None:
        super().__init__(message)
        self.operation = operation
        self.phase = phase


class AccountBusy(LeaseError):
    """The account is held by another run: a wait, not a failure."""

    def __init__(self) -> None:
        super().__init__("Account is not free")


@dataclass(frozen=True)
class Snapshot:
    """A Secret observation; credential and raw data are hidden from repr."""

    state: str
    holder: str
    operation: str
    value: bytes = field(repr=False)
    version: str = field(repr=False)
    _target: tuple[str, str, str] = field(repr=False)
    _data: tuple[tuple[str, str], ...] = field(repr=False, compare=False)
    # Epoch seconds after which a holder that has not renewed may need recovery. None on a Secret
    # that predates expiry.
    expires: int | None = None
    _credential_key: str = field(default="credential", repr=False)
    # The holder's pod identity (`_secret_holder_pod`) as recorded at acquire; "" when none was recorded.
    holder_pod: str = ""


def _decode(data: dict[str, str], key: str) -> bytes:
    encoded = data.get(key)
    if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_SECRET_BYTES + 2) // 3):
        raise LeaseError("Malformed Secret")
    try:
        value = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise LeaseError("Malformed Secret") from None
    if base64.b64encode(value).decode("ascii") != encoded:
        raise LeaseError("Malformed Secret")
    return value


def _valid_id(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{64}", value))


def _encode(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


class SecretAccountLease:
    """Operate on an existing Secret using atomic JSON Patch preconditions."""

    def __init__(
        self,
        client: SecretClient,
        namespace: str,
        name: str,
        uid: str,
        *,
        key: str = "credential",
        clock: Callable[[], float] = time.time,
    ) -> None:
        # Kubernetes client does not validate resource names locally.
        if not _gemini_target.valid(namespace, name, key) or not _valid_version(uid) or len(uid) > 253:
            raise LeaseError("Invalid Secret target")
        self._client = client
        self._target = (namespace, name, uid)
        self._key = key
        self._clock = clock

    @property
    def client(self) -> SecretClient:
        """The Kubernetes client, which also reads the holder's pod for crash recovery."""
        return self._client

    def _parse(self, secret: Any) -> Snapshot:
        metadata = _get_field(secret, "metadata")
        uid = _get_field(metadata, "uid")
        version = _get_field(metadata, "resource_version") or _get_field(metadata, "resourceVersion")
        data = _get_field(secret, "data")
        if (
            uid != self._target[2]
            or not _valid_version(version)
            or len(version) > 1024
            or not isinstance(data, dict)
        ):
            raise LeaseError("Malformed or replaced Secret")
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
            raise LeaseError("Malformed Secret")
        try:
            state, holder, operation = (
                _decode(data, k).decode("ascii") for k in ("state", "holder", "operation")
            )
        except UnicodeDecodeError:
            raise LeaseError("Malformed Secret") from None
        value = _decode(data, self._key)
        expires = None
        if "expires" in data:
            # Optional: the key is created by the first transition on a Secret provisioned without it.
            raw = _decode(data, "expires")
            if raw and not (raw.isascii() and raw.isdigit() and len(raw) <= 15):
                raise LeaseError("Malformed Secret")
            expires = int(raw) if raw else None
        holder_pod = ""
        if "holder_pod" in data:
            # Optional like expires: created by the first acquire on a Secret provisioned without it.
            try:
                holder_pod = _decode(data, "holder_pod").decode("ascii")
                _secret_holder_pod.parse(holder_pod)
            except (UnicodeDecodeError, ValueError):
                raise LeaseError("Malformed Secret") from None
        if (
            not value
            or state not in ("free", "held", "recovering", "cleaning")
            or (state == "free" and (holder != "" or (operation != "" and not _valid_id(operation))))
            or (state != "free" and (not _valid_id(holder) or not _valid_id(operation)))
            or (state == "free" and (expires is not None or holder_pod != ""))
        ):
            raise LeaseError("Malformed Secret")
        return Snapshot(
            state,
            holder,
            operation,
            value,
            version,
            self._target,
            tuple(
                (k, data[k])
                for k in ("state", "holder", "operation", self._key, "expires", "holder_pod")
                if k in data
            ),
            expires,
            self._key,
            holder_pod,
        )

    def read(self) -> Snapshot:
        """Read the pinned Secret; failures never authorize a transition."""
        from kubernetes.client.exceptions import ApiException
        from urllib3.exceptions import HTTPError

        try:
            secret = self._client.read_namespaced_secret(self._target[1], self._target[0])
        except (ApiException, HTTPError, OSError):
            raise LeaseError("Secret read failed") from None
        return self._parse(secret)

    def _change(
        self,
        snapshot: Snapshot,
        state: str,
        holder: str,
        value: bytes,
        operation: str,
        expires: int | None = _KEEP,
        holder_pod: str = _KEEP,
    ) -> Snapshot:
        self._validate_snapshot(snapshot)
        if state == "free":
            expires, holder_pod = None, ""
        else:
            if expires is _KEEP:
                expires = snapshot.expires
            if holder_pod is _KEEP:
                holder_pod = snapshot.holder_pod
        if not isinstance(value, bytes) or not 0 < len(value) <= MAX_SECRET_BYTES:
            raise LeaseError("Invalid credential")
        if not isinstance(operation, str) or not _valid_id(operation) or operation == snapshot.operation:
            raise LeaseError("Invalid operation ID")
        data = {
            "state": _encode(state.encode()),
            "holder": _encode(holder.encode()),
            "operation": _encode(operation.encode()),
            self._key: _encode(value),
            "expires": _encode(b"" if expires is None else str(expires).encode()),
            "holder_pod": _encode(holder_pod.encode()),
        }
        # Both tests are evaluated atomically with the data replacement by the API server.
        patch = [
            {"op": "test", "path": "/metadata/uid", "value": self._target[2]},
            {"op": "test", "path": "/metadata/resourceVersion", "value": snapshot.version},
            *[
                {"op": "replace", "path": f"/data/{key}", "value": val}
                for key, val in data.items()
                if key not in ("expires", "holder_pod")
            ],
            # "add" also creates the keys on a Secret provisioned with the original four.
            {"op": "add", "path": "/data/expires", "value": data["expires"]},
            {"op": "add", "path": "/data/holder_pod", "value": data["holder_pod"]},
        ]
        from kubernetes.client.exceptions import ApiException
        from urllib3.exceptions import HTTPError

        try:
            result = self._client.patch_namespaced_secret(
                self._target[1], self._target[0], patch, _content_type="application/json-patch+json"
            )
        except (ApiException, HTTPError, OSError):
            raise LeaseError("Secret update failed; outcome may be unknown", operation=operation) from None
        try:
            updated = self._parse(result)
        except LeaseError:
            raise LeaseError("Secret update outcome may be unknown", operation=operation) from None
        if (
            updated.state,
            updated.holder,
            updated.operation,
            updated.value,
            updated.expires,
            updated.holder_pod,
        ) != (state, holder, operation, value, expires, holder_pod):
            raise LeaseError("Secret update outcome may be unknown", operation=operation)
        return updated

    def _validate_snapshot(self, snapshot: Snapshot) -> None:
        if (
            not isinstance(snapshot, Snapshot)
            or snapshot._target != self._target
            or snapshot._credential_key != self._key
        ):
            raise LeaseError("Invalid snapshot")
        parsed = self._parse(
            {
                "metadata": {"uid": self._target[2], "resourceVersion": snapshot.version},
                "data": dict(snapshot._data),
            }
        )
        if parsed != snapshot:
            raise LeaseError("Invalid snapshot")

    def acquire(self, snapshot: Snapshot, operation: str, holder_pod: str = "") -> Snapshot:
        """Acquire a free account, recording the holder's pod identity in the same write.

        An ambiguous result must not start a process.
        """
        _secret_holder_pod.parse(holder_pod)
        self._validate_snapshot(snapshot)
        if snapshot.state != "free":
            raise AccountBusy()
        return self._change(
            snapshot,
            "held",
            operation,
            snapshot.value,
            operation,
            int(self._clock()) + LEASE_TTL_SECONDS,
            holder_pod,
        )

    def write(self, snapshot: Snapshot, holder: str, value: bytes, operation: str) -> Snapshot:
        """Update credentials only from the held observation."""
        self._validate_snapshot(snapshot)
        if (
            not isinstance(holder, str)
            or not _valid_id(holder)
            or snapshot.state != "held"
            or snapshot.holder != holder
        ):
            raise LeaseError("Account is not held by caller")
        return self._change(
            snapshot, "held", snapshot.holder, value, operation, int(self._clock()) + LEASE_TTL_SECONDS
        )

    def renew(self, snapshot: Snapshot) -> Snapshot:
        """Push the holder's expiry out; the caller must hold the latest snapshot.

        Not journaled: it changes neither state, holder, operation nor credential, and a record per
        heartbeat would grow the journal without bound. It still tests the resource version, so a
        holder that was fenced or replaced fails here and learns it has lost the lease.
        """
        self._validate_snapshot(snapshot)
        if snapshot.state != "held":
            raise LeaseError("Account is not held")
        expires = int(self._clock()) + LEASE_TTL_SECONDS
        patch = [
            {"op": "test", "path": "/metadata/uid", "value": self._target[2]},
            {"op": "test", "path": "/metadata/resourceVersion", "value": snapshot.version},
            {"op": "add", "path": "/data/expires", "value": _encode(str(expires).encode())},
        ]
        from kubernetes.client.exceptions import ApiException
        from urllib3.exceptions import HTTPError

        try:
            result = self._client.patch_namespaced_secret(
                self._target[1], self._target[0], patch, _content_type="application/json-patch+json"
            )
            updated = self._parse(result)
        except (ApiException, HTTPError, OSError):
            raise LeaseError("Secret renewal failed") from None
        except LeaseError:
            raise LeaseError("Secret renewal outcome may be unknown") from None
        if (updated.state, updated.holder, updated.operation, updated.value, updated.expires) != (
            "held",
            snapshot.holder,
            snapshot.operation,
            snapshot.value,
            expires,
        ):
            raise LeaseError("Secret renewal outcome may be unknown")
        return updated

    def fence(self, snapshot: Snapshot, operation: str) -> Snapshot:
        """Fence a held account before attempting recovery."""
        self._validate_snapshot(snapshot)
        if snapshot.state != "held":
            raise LeaseError("Account is not held")
        return self._change(snapshot, "recovering", snapshot.holder, snapshot.value, operation)

    def finish(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Refuse every call: recovery must go through `Journal.finish`.

        A lease-only finish runs the caller's callback with no durable operation
        IDs and no record that credentials were persisted before cleanup, so a
        crash between cleanup and release loses the credential. Failing here,
        before any callback or Secret request, keeps that path closed.
        """
        raise LeaseError("Direct finish is unsafe; use Journal.finish")
