"""Persistent exclusive leases for explicit, nonsecret account identifiers.

All users of an account must share the same store and identifier. A lease never
expires: after a crash, an operator must verify that the process has stopped
before explicitly recovering the state through an appropriate operator procedure.
This module deliberately provides no automatic takeover or reset operation. Gemini's lease, below, is the
exception: it expires and is taken over.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, NamedTuple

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


# Gemini's renewable lease is deliberately separate from the non-expiring lease API above: it is one key,
# so it needs only the store's single-key compare-and-swap (git, bucket and volume alike). Expiry is the
# only automatic recovery: a holder that stops renewing loses the account to the next acquirer, whose
# higher generation fences it (its renew, release and write-back no longer match).
GEMINI_TTL_SECONDS = 300


class GeminiLease(NamedTuple):
    """What a holder must present to renew, release or write back: its token and the generation it got."""

    holder: str
    generation: int


def _gemini_key(account: str) -> str:
    return "gemini/" + _key(account)


def _gemini_record(body: bytes | None) -> dict[str, Any]:
    """Parse the lease; no record is a free lease at generation 0. A holder of "" is a released one."""
    if body is None:
        return {"holder": "", "expires": 0, "generation": 0}
    try:
        record = json.loads(body)
        if not isinstance(record, dict) or not {"holder", "expires", "generation"} <= set(record):
            raise ValueError
        holder, expires, generation = record["holder"], record["expires"], record["generation"]
        if holder != "" and not (isinstance(holder, str) and re.fullmatch(r"[0-9a-f]{64}", holder)):
            raise ValueError
        if type(expires) is not int or expires < 0 or type(generation) is not int or generation < 0:
            raise ValueError
        return record
    except (ValueError, TypeError, UnicodeDecodeError):
        raise LeaseError("malformed Gemini account lease") from None


def acquire_gemini(store: Store, account: str, now: float) -> GeminiLease | None:
    """Acquire the Gemini lease if it is free or expired; None while a live holder has it.

    Storage failures propagate; a failed or ambiguous write must not start a process.
    """
    key = _gemini_key(account)
    holder = secrets.token_hex(32)

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], GeminiLease | None]:
        current = _gemini_record(snap.read(key))
        if current["holder"] and now < current["expires"]:
            return {}, None
        generation = current["generation"] + 1
        record = {"holder": holder, "expires": int(now) + GEMINI_TTL_SECONDS, "generation": generation}
        return {key: json.dumps(record).encode()}, GeminiLease(holder, generation)

    return store.transact(decide, "acquire Gemini account lease")


def renew_gemini(store: Store, account: str, lease: GeminiLease, now: float) -> bool:
    """Extend the expiry; False once another holder has the lease (or an operator reset it)."""
    key = _gemini_key(account)

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], bool]:
        record = _gemini_record(snap.read(key))
        if (record["holder"], record["generation"]) != lease:
            return {}, False
        record["expires"] = int(now) + GEMINI_TTL_SECONDS
        return {key: json.dumps(record).encode()}, True

    return store.transact(decide, "renew Gemini account lease")


def release_gemini(store: Store, account: str, lease: GeminiLease) -> bool:
    """Free the lease only if `lease` still holds it."""
    key = _gemini_key(account)

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], bool]:
        record = _gemini_record(snap.read(key))
        if (record["holder"], record["generation"]) != lease:
            return {}, False
        free = {"holder": "", "expires": 0, "generation": record["generation"]}
        return {key: json.dumps(free).encode()}, True

    return store.transact(decide, "release Gemini account lease")


class GeminiLeaseView(NamedTuple):
    """The current lease as an operator sees it; `holder` is "" when the account is free."""

    holder: str
    generation: int
    expires: int


def read_gemini(store: Store, account: str) -> GeminiLeaseView:
    """Read the lease as stored, fresh. A free lease has an empty holder."""
    record = _gemini_record(store.read(_gemini_key(account), fresh=True))
    return GeminiLeaseView(record["holder"], record["generation"], record["expires"])


def describe_gemini(view: GeminiLeaseView, now: float) -> str:
    """One line naming the holder, generation and expiry: what an operator needs to confirm a reset."""
    if not view.holder:
        return f"free (generation {view.generation})"
    state = "live" if now < view.expires else "expired"
    expires = datetime.fromtimestamp(view.expires, tz=timezone.utc).isoformat(timespec="seconds")
    return f"holder {view.holder}, generation {view.generation}, expires {expires} ({state})"


def holds_gemini(store: Store, account: str, lease: GeminiLease, now: float) -> bool:
    """Whether `lease` is still the current, unexpired one, read fresh: the fence before a write-back.

    An expired lease is no longer ours even before anyone takes it over: the next acquirer may already be
    reading the login this holder would overwrite.
    """
    record = _gemini_record(store.read(_gemini_key(account), fresh=True))
    return (record["holder"], record["generation"]) == lease and now < record["expires"]


def reset_gemini(store: Store, account: str, holder: str, operator: str, reason: str, now: float) -> None:
    """Free the lease whose holder the operator confirmed, live or expired; a concurrent renewal refuses it.

    Resetting a live lease fences its holder: the generation moves on, so its heartbeat sees the lease lost
    and its write-back is refused. The operator is vouching that the holder is gone or must be stopped.
    """
    if not operator.strip() or not reason.strip():
        raise LeaseError("A reset needs an operator and a reason")
    key = _gemini_key(account)
    observed = store.read(key, fresh=True)
    record = _gemini_record(observed)
    if not record["holder"] or record["holder"] != holder:
        raise LeaseError("The lease holder is not the one confirmed")

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], None]:
        if snap.read(key) != observed:
            raise LeaseError("The lease changed since reset began")
        # The generation moves on, so even a holder that was only slow can no longer write back.
        free = {
            "holder": "",
            "expires": 0,
            "generation": record["generation"] + 1,
            "reset": {"by": operator, "reason": reason, "at": int(now)},
        }
        return {key: json.dumps(free).encode()}, None

    store.transact(decide, "reset Gemini account lease")
