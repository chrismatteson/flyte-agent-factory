"""Offline, durable intent records for Secret lease transitions.

A pending record means a request may have been sent, not that it failed. The
journal is not transactionally coupled to the Secret and does not prove process
death. Records are never deleted, so IDs cannot be reused.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from ._secret_account_lease import LeaseError, SecretAccountLease, Snapshot
from ._state_store import SnapshotView, Store

Status = Literal["pending", "confirmed"]
_PREFIX = "secret-operation-journal/"
_BINDING_PREFIX = "secret-account-binding/"
_TARGET_BINDING_PREFIX = "secret-target-binding/"
_RESET_PREFIX = "secret-lease-reset/"
_TRANSITIONS = ("acquire", "write", "fence", "claim", "persist", "release")


class JournalError(RuntimeError):
    """An operation ID or journal record cannot be used safely."""


@dataclass(frozen=True)
class Record:
    operation: str
    account: str
    target: tuple[str, str, str]
    transition: str
    status: Status


def _key(operation: str) -> str:
    if not isinstance(operation, str) or not re.fullmatch(r"[0-9a-f]{64}", operation):
        raise JournalError("Invalid operation ID")
    return _PREFIX + operation


def _encode(record: Record) -> bytes:
    return json.dumps(
        [record.account, *record.target, record.transition, record.status], separators=(",", ":")
    ).encode()


def _parse(operation: str, body: bytes | None) -> Record | None:
    if body is None:
        return None
    try:
        fields = json.loads(body)
        if not isinstance(fields, list) or len(fields) != 6 or not all(isinstance(x, str) for x in fields):
            raise ValueError
        account, namespace, name, uid, transition, status = fields
        _key(account)
        # Reuse the lease's Kubernetes target validation without storing a client.
        SecretAccountLease(None, namespace, name, uid)  # type: ignore[arg-type]
        if transition not in _TRANSITIONS or status not in ("pending", "confirmed"):
            raise ValueError
        record = Record(operation, account, (namespace, name, uid), transition, status)
        if _encode(record) != body:
            raise ValueError
        return record
    except (ValueError, TypeError, JournalError, LeaseError):
        # Do not include record contents in errors.
        raise JournalError("Invalid journal record") from None


class Journal:
    """Journal nonsecret identifiers and individual lease submissions.

    Account IDs are stable, nonsecret 64-character lowercase hex identifiers,
    assigned by the caller and reused for the same account across restarts.
    Cluster IDs are stable, nonsecret 64-character lowercase hex identifiers supplied
    by the caller. Secret targets include the pinned UID. Pending records require reconciliation;
    a different operation in the Secret does not establish failure. Finish requires
    a store that explicitly guarantees atomic multi-key transactions: its decision
    is retried on contention and all changes become visible together.
    """

    def __init__(self, store: Store, *, cluster: str) -> None:
        _key(cluster)
        self._store = store
        self._cluster = cluster

    def _reserve_account(
        self, snap: SnapshotView, account: str, target: tuple[str, str, str]
    ) -> dict[str, bytes | None]:
        binding_key = _BINDING_PREFIX + account
        binding = json.dumps([self._cluster, *target], separators=(",", ":")).encode()
        target_key = _TARGET_BINDING_PREFIX + hashlib.sha256(binding).hexdigest()
        current = snap.read(binding_key)
        if current is not None and current != binding:
            raise JournalError("Account target does not match binding")
        reverse = snap.read(target_key)
        if reverse is not None and (reverse != account.encode() or current is None):
            raise JournalError("Target account does not match binding")

        # Older account bindings have no reverse index. Inspect them before backfilling it;
        # old journal records alone do not identify their cluster and cannot be attributed safely.
        bindings: dict[str, bytes] = {}
        for key in snap.list(_BINDING_PREFIX.rstrip("/")):
            bound_account = key.removeprefix(_BINDING_PREFIX)
            _key(bound_account)
            value = snap.read(key)
            try:
                fields = json.loads(value) if value is not None else None
                if (
                    not isinstance(fields, list)
                    or len(fields) != 4
                    or not all(isinstance(x, str) for x in fields)
                ):
                    raise ValueError
                cluster, namespace, name, uid = fields
                _key(cluster)
                SecretAccountLease(None, namespace, name, uid)  # type: ignore[arg-type]
                if json.dumps(fields, separators=(",", ":")).encode() != value:
                    raise ValueError
            except (ValueError, TypeError, JournalError, LeaseError):
                raise JournalError("Invalid account binding") from None
            assert value is not None
            bindings[bound_account] = value
            if value == binding and bound_account != account:
                raise JournalError("Target account does not match binding")
        for key in snap.list(_PREFIX.rstrip("/")):
            operation = key.removeprefix(_PREFIX)
            if _key(operation) != key:
                raise JournalError("Invalid journal record")
            record = _parse(operation, snap.read(key))
            if record is None:
                raise JournalError("Invalid journal record")
            record_binding = bindings.get(record.account)
            if record_binding is None:
                raise JournalError("Account has unbound legacy records")
            fields = json.loads(record_binding)
            if fields[1:] != list(record.target):
                raise JournalError("Account has unresolved or mismatched operations")
            if record.account == account and (record.target != target or record.status == "pending"):
                raise JournalError("Account has unresolved or mismatched operations")
        changes: dict[str, bytes | None] = {}
        if current is None:
            changes[binding_key] = binding
        if reverse is None:
            changes[target_key] = account.encode()
        return changes

    def get(self, operation: str) -> Record | None:
        return _parse(operation, self._store.read(_key(operation), fresh=True))

    def status(self, operation: str) -> Status | None:
        record = self.get(operation)
        return None if record is None else record.status

    def pending(self) -> list[Record]:
        snap = self._store.snapshot(fresh=True)
        records = []
        for key in snap.list(_PREFIX.rstrip("/")):
            operation = key.removeprefix(_PREFIX)
            if _key(operation) != key:
                raise JournalError("Invalid journal record")
            record = _parse(operation, snap.read(key))
            if record is None:
                raise JournalError("Invalid journal record")
            if record.status == "pending":
                records.append(record)
        return records

    def _submit(
        self,
        account: str,
        target: tuple[str, str, str],
        transition: str,
        operation: str,
        submit: Callable[[], Snapshot],
        observation: str | None = None,
    ) -> Snapshot:
        if getattr(self._store, "atomic_multi_key_transactions", False) is not True:
            raise JournalError("Operation requires atomic multi-key transactions")
        key = _key(operation)
        _key(account)
        record = Record(operation, account, target, transition, "pending")
        body = _encode(record)
        _parse(operation, body)
        guard_key = None
        if observation is not None:
            observed = json.dumps([self._cluster, *target, observation], separators=(",", ":")).encode()
            guard_key = "secret-acquire-observation/" + hashlib.sha256(observed).hexdigest()

        def reserve(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], None]:
            if snap.read(key) is not None:
                raise JournalError("Operation ID already used")
            changes = self._reserve_account(snap, account, target)
            if guard_key is not None:
                if snap.read(guard_key) is not None:
                    raise JournalError("Secret observation already reserved")
                # A confirmed winner must still exclude a contender holding the same stale snapshot.
                changes[guard_key] = operation.encode()
            changes[key] = body
            return changes, None

        self._store.transact(reserve, "reserve secret operation")
        result = submit()

        def confirm(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], None]:
            if snap.read(key) != body:
                raise JournalError("Operation record changed")
            return {key: _encode(Record(operation, account, target, transition, "confirmed"))}, None

        try:
            self._store.transact(confirm, "confirm secret operation")
        except (OSError, RuntimeError):
            raise LeaseError(
                "Journal confirmation outcome may be unknown", operation=operation, phase=transition
            ) from None
        return result

    def acquire(
        self,
        account: str,
        lease: SecretAccountLease,
        snapshot: Snapshot,
        operation: str,
        holder_pod: str = "",
    ) -> Snapshot:
        lease._validate_snapshot(snapshot)
        return self._submit(
            account,
            snapshot._target,
            "acquire",
            operation,
            lambda: SecretAccountLease.acquire(lease, snapshot, operation, holder_pod),
            snapshot.version,
        )

    def unresolved_for_other_target(self, account: str, target: tuple[str, str, str]) -> list[str]:
        """Return the operation IDs of pending records for this account under a different Secret target.

        A Secret recreated under the same name has a new UID and so a journal namespace of its own: records
        left pending against the old one would never be reconciled.
        """
        snap = self._store.snapshot(fresh=True)
        pending = []
        for key in snap.list(_PREFIX.rstrip("/")):
            operation = key.removeprefix(_PREFIX)
            record = _parse(operation, snap.read(key))
            if (
                record is not None
                and record.account == account
                and record.target != target
                and record.status == "pending"
            ):
                pending.append(operation)
        return pending

    def record_operator_reset(
        self, account: str, snapshot: Snapshot, operator: str, reason: str, at: float
    ) -> None:
        """Durably log an operator's lease reset before it is attempted; the record is never deleted."""
        _key(account)
        key = _RESET_PREFIX + secrets.token_hex(16)
        body = json.dumps(
            {
                "account": account,
                "target": snapshot._target,
                "holder": snapshot.holder,
                "state": snapshot.state,
                "operator": operator,
                "reason": reason,
                "at": int(at),
            },
            separators=(",", ":"),
        ).encode()
        self._store.transact(lambda _snap: ({key: body}, None), "record operator lease reset")

    def write(
        self,
        account: str,
        lease: SecretAccountLease,
        snapshot: Snapshot,
        holder: str,
        value: bytes,
        operation: str,
    ) -> Snapshot:
        lease._validate_snapshot(snapshot)
        return self._submit(
            account,
            snapshot._target,
            "write",
            operation,
            lambda: SecretAccountLease.write(lease, snapshot, holder, value, operation),
            # Shares the fence's guard: a write and a fence on one observation cannot both proceed.
            snapshot.version,
        )

    def fence(self, account: str, lease: SecretAccountLease, snapshot: Snapshot, operation: str) -> Snapshot:
        lease._validate_snapshot(snapshot)
        return self._submit(
            account,
            snapshot._target,
            "fence",
            operation,
            lambda: SecretAccountLease.fence(lease, snapshot, operation),
            # One fence per observed version, reserved before any record is written: a second
            # recoverer, or a zombie closing from a stale snapshot, is refused here instead of leaving
            # a pending record that would block the account.
            snapshot.version,
        )

    def finish(
        self,
        account: str,
        lease: SecretAccountLease,
        snapshot: Snapshot,
        verify_dead: Callable[[], bool],
        read_value: Callable[[bytes], bytes],
        claim_operation: str,
        release_operation: str,
        *,
        persist_operation: str,
        cleanup: Callable[[], None],
    ) -> Snapshot:
        """Read without removing credentials, persist them, then run cleanup and release."""
        if getattr(self._store, "atomic_multi_key_transactions", False) is not True:
            raise JournalError("Finish requires atomic multi-key transactions")
        lease._validate_snapshot(snapshot)
        _key(account)
        _key(claim_operation)
        _key(release_operation)
        if snapshot.state != "recovering" or not callable(verify_dead) or not callable(read_value):
            raise LeaseError("Account is not recovering")
        if claim_operation == release_operation or snapshot.operation in (claim_operation, release_operation):
            raise LeaseError("Invalid operation ID")

        _key(persist_operation)
        if persist_operation in (claim_operation, release_operation, snapshot.operation) or not callable(
            cleanup
        ):
            raise LeaseError("Invalid persistence operation")

        claim_key, release_key = _key(claim_operation), _key(release_operation)
        persist_key = _key(persist_operation)
        workflow_key = "secret-finish-workflow/" + claim_operation
        observation = json.dumps(
            [self._cluster, *snapshot._target, snapshot.version], separators=(",", ":")
        ).encode()
        guard_key = "secret-finish-observation/" + hashlib.sha256(observation).hexdigest()
        claim = Record(claim_operation, account, snapshot._target, "claim", "pending")
        release = Record(release_operation, account, snapshot._target, "release", "pending")
        persist = Record(persist_operation, account, snapshot._target, "persist", "pending")
        claim_body, release_body = _encode(claim), _encode(release)
        _parse(claim_operation, claim_body)
        _parse(release_operation, release_body)

        def workflow(phase: str) -> bytes:
            return json.dumps(
                [account, *snapshot._target, claim_operation, release_operation, persist_operation, phase],
                separators=(",", ":"),
            ).encode()

        def reserve(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], None]:
            keys = [claim_key, release_key, persist_key, workflow_key, guard_key]
            if any(snap.read(key) is not None for key in keys):
                raise JournalError("Operation ID already used")
            changes = self._reserve_account(snap, account, snapshot._target)
            changes.update(
                {
                    claim_key: claim_body,
                    release_key: release_body,
                    workflow_key: workflow("reserved"),
                    guard_key: claim_operation.encode(),
                }
            )
            changes[persist_key] = _encode(persist)
            return changes, None

        self._store.transact(reserve, "reserve secret finish")

        def advance(before: str, after: str, operation: str, record: Record | None = None) -> None:
            def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], None]:
                if snap.read(workflow_key) != workflow(before):
                    raise JournalError("Finish workflow changed")
                changes: dict[str, bytes | None] = {workflow_key: workflow(after)}
                if record is not None:
                    key = _key(record.operation)
                    if snap.read(key) != _encode(record):
                        raise JournalError("Operation record changed")
                    changes[key] = _encode(
                        Record(
                            record.operation, record.account, record.target, record.transition, "confirmed"
                        )
                    )
                return changes, None

            try:
                self._store.transact(decide, "advance secret finish")
            except (OSError, RuntimeError):
                raise LeaseError(
                    "Journal confirmation outcome may be unknown", operation=operation, phase=after
                ) from None

        claimed = lease._change(snapshot, "cleaning", snapshot.holder, snapshot.value, claim_operation)
        advance("reserved", "claim_confirmed", claim_operation, claim)
        # A persisted cleanup start is never resumed: an earlier callback may still be running.
        advance("claim_confirmed", "cleanup_started", claim_operation)
        try:
            if verify_dead() is not True:
                raise LeaseError("Process death not verified")
            value = read_value(claimed.value)
        except OSError:
            raise LeaseError("Recovery prerequisites failed") from None
        # A lost response or journal failure must leave the home intact and the claim held.
        advance("cleanup_started", "persist_pending", persist_operation)
        claimed = lease._change(claimed, "cleaning", claimed.holder, value, persist_operation)
        advance("persist_pending", "persist_confirmed", persist_operation, persist)
        advance("persist_confirmed", "removal_started", persist_operation)
        try:
            cleanup()
        except OSError:
            raise LeaseError("Recovery prerequisites failed") from None
        advance("removal_started", "release_pending", release_operation)
        result = lease._change(claimed, "free", "", value, release_operation)
        advance("release_pending", "complete", release_operation, release)
        return result
