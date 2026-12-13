"""Persistent exclusive leases for explicit, nonsecret account identifiers.

All users of an account must share the same store and identifier. A lease never
expires: after a crash, an operator must verify that the process has stopped
before explicitly recovering the state through an appropriate operator procedure.
This module deliberately provides no automatic takeover or reset operation.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import Mapping
from typing import Any

from ._state_store import SnapshotView, Store


class LeaseError(ValueError):
    """The persisted lease is malformed and cannot safely be used."""


def _key(account: str) -> str:
    if not isinstance(account, str) or not account.strip():
        raise ValueError("account must be a nonempty nonsecret identifier")
    return f"account-leases/{hashlib.sha256(account.encode('utf-8')).hexdigest()}.json"


def _read_holder(body: bytes | None) -> str | None:
    if body is None:
        return None
    try:
        record = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise LeaseError("malformed account lease") from exc
    if not isinstance(record, dict) or set(record) != {"holder"}:
        raise LeaseError("malformed account lease")
    holder = record["holder"]
    if holder is not None and (not isinstance(holder, str) or not re.fullmatch(r"[0-9a-f]{64}", holder)):
        raise LeaseError("malformed account lease")
    return holder


def acquire(store: Store, account: str) -> str | None:
    """Acquire an account lease, returning its holder token, or None if held.

    Storage failures propagate; a failed or ambiguous write must not start a process.
    """
    key = _key(account)
    token = secrets.token_hex(32)

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], str | None]:
        if _read_holder(snap.read(key)) is not None:
            return {}, None
        return {key: json.dumps({"holder": token}).encode()}, token

    return store.transact(decide, "acquire account lease")


def release(store: Store, account: str, token: str) -> bool:
    """Release only the matching holder's lease; return whether it was released."""
    key = _key(account)
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ValueError("invalid lease token")

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], bool]:
        if _read_holder(snap.read(key)) != token:
            return {}, False
        # Object stores cannot conditionally delete; replacing preserves the CAS guarantee.
        return {key: b'{"holder": null}'}, True

    return store.transact(decide, "release account lease")


# Gemini's renewable lease is deliberately separate from the non-expiring lease
# API above. Expiry permits an operator reset, never an automatic takeover.
GEMINI_TTL_SECONDS = 300


def _gemini_key(account: str) -> str:
    return "gemini/" + _key(account)


def _gemini_record(body: bytes | None) -> dict[str, Any]:
    if body is None:
        return {"state": "free", "holder": "", "operation": "", "expires": None, "generation": ""}
    try:
        record = json.loads(body)
        if not isinstance(record, dict) or set(record) not in (
            {
                "state",
                "holder",
                "operation",
                "expires",
                "generation",
            },
            {"state", "holder", "operation", "expires", "generation", "ambiguous"},
        ):
            raise ValueError
        state, holder, operation, expires, generation = (
            record[k] for k in ("state", "holder", "operation", "expires", "generation")
        )

        def valid_id(value: Any) -> bool:
            return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None

        if state in ("held", "fenced"):
            if (state == "held" and "ambiguous" in record) or (
                state == "fenced" and ("ambiguous" not in record or type(record["ambiguous"]) is not bool)
            ):
                raise ValueError
            if not valid_id(holder) or not valid_id(operation) or not valid_id(generation):
                raise ValueError
            if type(expires) is not int or expires < 0:
                raise ValueError
        elif state == "free":
            if (
                "ambiguous" in record
                or holder != ""
                or expires is not None
                or not valid_id(operation)
                or not valid_id(generation)
            ):
                raise ValueError
        else:
            raise ValueError
        return record
    except (ValueError, TypeError, UnicodeDecodeError):
        raise LeaseError("malformed Gemini account lease") from None


def _gemini_journal_key(generation: str, operation: str) -> str:
    return f"gemini-lease-journal/{generation}/{operation}.json"


def acquire_gemini(store: Store, account: str, now: float) -> str | None:
    """Acquire a Gemini lease and journal the transition in the same transaction."""
    key = _gemini_key(account)
    holder, operation, generation = (secrets.token_hex(32) for _ in range(3))

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], str | None]:
        current = _gemini_record(snap.read(key))
        if current["state"] != "free":
            return {}, None
        lease_generation = current["generation"] or generation
        record = {
            "state": "held",
            "holder": holder,
            "operation": operation,
            "expires": int(now) + GEMINI_TTL_SECONDS,
            "generation": lease_generation,
        }
        journal = {"transition": "acquire", "holder": holder, "at": int(now)}
        return {
            key: json.dumps(record).encode(),
            _gemini_journal_key(lease_generation, operation): json.dumps(journal).encode(),
        }, holder

    return store.transact(decide, "acquire Gemini account lease")


def renew_gemini(store: Store, account: str, holder: str, now: float) -> bool:
    """Renew only the current holder, changing the operation even within the same second."""
    key = _gemini_key(account)
    operation = secrets.token_hex(32)

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], bool]:
        record = _gemini_record(snap.read(key))
        if record["state"] != "held" or record["holder"] != holder:
            return {}, False
        record.update(operation=operation, expires=int(now) + GEMINI_TTL_SECONDS)
        journal = {"transition": "renew", "holder": holder, "at": int(now)}
        return {
            key: json.dumps(record).encode(),
            _gemini_journal_key(record["generation"], operation): json.dumps(journal).encode(),
        }, True

    return store.transact(decide, "renew Gemini account lease")


def reset_gemini(store: Store, account: str, holder: str, operator: str, reason: str, now: float) -> None:
    """Reset an expired observed holder; a concurrent renewal always refuses the reset."""
    if not operator.strip() or not reason.strip():
        raise LeaseError("A reset needs an operator and a reason")
    key = _gemini_key(account)
    observed = store.read(key, fresh=True)
    record = _gemini_record(observed)
    if record["state"] not in ("held", "fenced") or record["holder"] != holder:
        raise LeaseError("The lease holder is not the one confirmed")
    if now <= record["expires"]:
        raise LeaseError("The lease has not expired; its holder may still be running")
    operation = secrets.token_hex(32)

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], None]:
        if snap.read(key) != observed:
            raise LeaseError("The lease changed since reset began")
        free = {
            "state": "free",
            "holder": "",
            "operation": operation,
            "expires": None,
            "generation": record["generation"],
        }
        journal = {
            "transition": "reset",
            "prior_state": record["state"],
            "ambiguous": record.get("ambiguous", False),
            "holder": holder,
            "operator": operator,
            "reason": reason,
            "at": int(now),
        }
        return {
            key: json.dumps(free).encode(),
            _gemini_journal_key(record["generation"], operation): json.dumps(journal).encode(),
        }, None

    store.transact(decide, "reset Gemini account lease")


def release_gemini(store: Store, account: str, holder: str, now: float) -> bool:
    """Release and journal a lease only if its holder still matches."""
    key = _gemini_key(account)
    operation = secrets.token_hex(32)

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], bool]:
        record = _gemini_record(snap.read(key))
        if record["state"] != "held" or record["holder"] != holder:
            return {}, False
        free = {
            "state": "free",
            "holder": "",
            "operation": operation,
            "expires": None,
            "generation": record["generation"],
        }
        journal = {"transition": "release", "holder": holder, "at": int(now)}
        return {
            key: json.dumps(free).encode(),
            _gemini_journal_key(record["generation"], operation): json.dumps(journal).encode(),
        }, True

    return store.transact(decide, "release Gemini account lease")


def read_gemini(store: Store, account: str) -> dict[str, Any]:
    """Read the current validated Gemini lease."""
    return _gemini_record(store.read(_gemini_key(account), fresh=True))


def fence_gemini(store: Store, account: str, holder: str, now: float) -> str | None:
    """Fence a holder before its external token write."""
    key = _gemini_key(account)
    operation = secrets.token_hex(32)

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], str | None]:
        record = _gemini_record(snap.read(key))
        if record["state"] != "held" or record["holder"] != holder:
            return {}, None
        record.update(
            state="fenced", operation=operation, expires=int(now) + GEMINI_TTL_SECONDS, ambiguous=False
        )
        journal = {"transition": "fence", "holder": holder, "at": int(now)}
        return {
            key: json.dumps(record).encode(),
            _gemini_journal_key(record["generation"], operation): json.dumps(journal).encode(),
        }, operation

    return store.transact(decide, "fence Gemini account lease")


def finish_gemini(
    store: Store,
    account: str,
    holder: str,
    fence_operation: str,
    outcome: str,
    now: float,
    token_hash_prefix: str | None = None,
) -> bool:
    """Finish a fenced write whose outcome is known."""
    if outcome not in ("written", "unchanged", "skipped"):
        raise ValueError("invalid Gemini write outcome")
    if token_hash_prefix is not None and not re.fullmatch(r"[0-9a-f]{1,16}", token_hash_prefix):
        raise ValueError("invalid token hash prefix")
    key = _gemini_key(account)
    operation = secrets.token_hex(32)

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], bool]:
        record = _gemini_record(snap.read(key))
        if (
            record["state"] != "fenced"
            or record["holder"] != holder
            or record["operation"] != fence_operation
            or record["ambiguous"]
        ):
            return {}, False
        free = {
            "state": "free",
            "holder": "",
            "operation": operation,
            "expires": None,
            "generation": record["generation"],
        }
        journal = {"transition": "finish", "holder": holder, "outcome": outcome, "at": int(now)}
        if token_hash_prefix is not None:
            journal["token_hash_prefix"] = token_hash_prefix
        return {
            key: json.dumps(free).encode(),
            _gemini_journal_key(record["generation"], operation): json.dumps(journal).encode(),
        }, True

    return store.transact(decide, "finish Gemini account lease")


def mark_ambiguous_gemini(store: Store, account: str, holder: str, fence_operation: str, now: float) -> bool:
    """Record an unknown write outcome; only an operator reset can clear it."""
    key = _gemini_key(account)
    operation = secrets.token_hex(32)

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], bool]:
        record = _gemini_record(snap.read(key))
        if (
            record["state"] != "fenced"
            or record["holder"] != holder
            or record["operation"] != fence_operation
            or record["ambiguous"]
        ):
            return {}, False
        record["ambiguous"] = True
        journal = {"transition": "ambiguous", "holder": holder, "at": int(now), "ambiguous": True}
        return {
            key: json.dumps(record).encode(),
            _gemini_journal_key(record["generation"], operation): json.dumps(journal).encode(),
        }, True

    return store.transact(decide, "mark Gemini account lease ambiguous")
