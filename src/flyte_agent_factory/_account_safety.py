"""Persistent Gemini account safety stops in the shared state store.

Callers must use the same store and nonsecret account identifier everywhere. Check
admission immediately before starting work and record confirmed diagnostics as soon
as they occur. A check cannot stop work already admitted concurrently. Store errors
and malformed records propagate and must prevent admission. There is no reset API:
ownership and safe recovery of a disabled account have not been established.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Mapping
from typing import cast

from ._state_store import SnapshotView, Store


class SafetyStateError(ValueError):
    """The persisted safety state is malformed and cannot safely be used."""


_TOS = r"terms[ -]of[ -]service"
_STOPPED = r"(?:disabled|suspended|suspension|terminated|banned|blocked)"
# A missed suspension notice risks losing the account for good while a false stop only pauses Gemini, so
# any wording within one clause counts: up to ten words, in either order, with no sentence break between.
# A modal between them ("may lead to an account being disabled") makes it a statement of policy, as does
# a clause break ("disabled for maintenance; see Terms of Service").
_GAP = r"(?:[\s:,()'\"\-]+(?!(?:may|might|could|can|will|would|should)\b)[\w'’]+){0,10}?[\s:,()'\"\-]+"
_DISABLED = re.compile(
    rf"\b{_STOPPED}\b{_GAP}{_TOS}\b|\b{_TOS}{_GAP}{_STOPPED}\b"
    # A named violation is a verdict even across a sentence break: "Terms of Service violation. Your ..."
    rf"|\b{_TOS}\s+(?:violations?|breach(?:es)?)[.;:!]?{_GAP}{_STOPPED}\b"
    # "Access suspended. See Terms of Service.": a full stop after the verdict still ties it to the terms.
    rf"|\b{_STOPPED}\b[.!]\s+(?:[\w']+\s+){{0,3}}{_TOS}\b"
    # "Account suspended: abuse detected": the verdict ends the clause, so nothing after it can soften it.
    rf"|\baccount\s+(?:(?:is|was|has been)\s+)?{_STOPPED}\s*[.:!]"
    # Account-specific verdicts need no ToS mention; require an asserted state, not a policy warning.
    r"|\b(?:your|this|the) account (?:is|was|has been) (?:disabled|suspended|terminated|banned|blocked)\b"
    rf"|\b{_TOS}{_GAP}(?:refusal|refused)\b|\b(?:refusal|refused){_GAP}{_TOS}\b"
    r"|\b403\b|\bpermission[ _-]denied\b",
    re.I,
)
_CREDENTIAL = re.compile(
    r"\b401\b|unauthenticated|authentication[ _-]required|invalid_grant|"
    r"token (?:has )?expired|expired (?:access |refresh |oauth )?token|credentials? (?:has |have )?expired|"
    r"invalid (?:authentication )?credentials?",
    re.I,
)
# A "429" inside free text (a line number, a port) is not a rate limit; one that opens a line is a status.
# Callers that hold a structured error pass its code as `status`.
_RATE_LIMIT = re.compile(
    r"resource[ _-]exhausted|rate[ _-]?limit|too many requests|\bHTTP[ /\d.]*\s429\b|"
    r"\b(?:status|code|error)\W{0,3}429\b|\b429\s+(?:too many|resource|rate|quota)|^\W{0,3}429\b",
    re.I | re.M,
)
_RETRY_AFTER = re.compile(r"retry[- ]after\W{0,3}(\d+(?:\.\d+)?)\s*(ms|s|m|h)?", re.I)
# Google's RetryInfo (`"retryDelay": "34s"`, also in error.details[]) and the text "Please retry in 12.5s".
_RETRY_DELAY = re.compile(
    r"retryDelay\W{0,4}(\d+(?:\.\d+)?)\s*(ms|s|m|h)?|retry in\s+(\d+(?:\.\d+)?)\s*(ms|s|m|h)\b", re.I
)
_RETRY_UNIT_S = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}
# No reset given: back off briefly rather than forever; a later 429 extends it. A given reset is
# believed up to a week, past which it is more likely a misparse than a quota.
BACKOFF_S = 900.0
MAX_LIMIT_S = 7 * 86400.0


def is_disabled(status: int | None, diagnostic: str) -> bool:
    """Recognize the diagnostics on which the account must stop at once: 403, permission denied, ToS."""
    # Notices wrap lines and double-space; the patterns match single spaces.
    return status == 403 or bool(_DISABLED.search(" ".join(diagnostic.split())))


def is_bad_credential(status: int | None, diagnostic: str) -> bool:
    """Recognize an invalid or expired credential: the account itself is fine, the login is not."""
    return not is_disabled(status, diagnostic) and (status == 401 or bool(_CREDENTIAL.search(diagnostic)))


def is_rate_limit(status: int | None, diagnostic: str) -> bool:
    """Recognize confirmed Gemini rate-limit diagnostics without storing them."""
    return status == 429 or bool(_RATE_LIMIT.search(diagnostic))


def limit_reset(diagnostic: str, now: float) -> float:
    """Return when a rate limit named by `diagnostic` ends: its stated reset, else a bounded backoff."""
    from . import _limit_reset  # deferred: it pulls in the meter modules

    until = now + BACKOFF_S
    if found := _RETRY_AFTER.search(diagnostic):
        until = now + float(found.group(1)) * _RETRY_UNIT_S[(found.group(2) or "s").lower()]
    elif found := _RETRY_DELAY.search(diagnostic):
        amount, unit = (
            (found.group(1), found.group(2)) if found.group(1) else (found.group(3), found.group(4))
        )
        until = now + float(amount) * _RETRY_UNIT_S[(unit or "s").lower()]
    elif (reset := _limit_reset.parse_reset(diagnostic, now)) is not None and not reset.stale:
        until = reset.at
    return min(max(until, now + 1), now + MAX_LIMIT_S)


def account_id(name: str) -> str:
    """Return the 64-hex account id the Secret lease and journal require for the profile's `[gemini]` name."""
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


def _key(account: str) -> str:
    if not isinstance(account, str) or not account.strip():
        raise ValueError("account must be a nonempty nonsecret identifier")
    return f"account-safety/{hashlib.sha256(account.encode('utf-8')).hexdigest()}.json"


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise SafetyStateError("malformed account safety state")
    return result


def _read_state(body: bytes | None) -> tuple[bool, bool]:
    if body is None:
        return False, False
    try:
        record = json.loads(body, object_pairs_hook=_unique_pairs)
    except (ValueError, UnicodeDecodeError) as exc:
        raise SafetyStateError("malformed account safety state") from exc
    if (
        not isinstance(record, dict)
        or set(record) != {"stopped", "rate_limited"}
        or type(record["stopped"]) is not bool
        or type(record["rate_limited"]) is not bool
    ):
        raise SafetyStateError("malformed account safety state")
    return record["stopped"], record["rate_limited"]


def state(store: Store, account: str) -> tuple[bool, bool]:
    """Read the disabled and historical rate limit flags from one snapshot."""
    return _read_state(store.read(_key(account), fresh=True))


def rate_limited(store: Store, account: str) -> bool:
    """Return whether a rate limit has ever been observed, not whether it is current."""
    _, limited = state(store, account)
    return limited


# Accounts refused in this process whose durable mark could not be written. Memory only: it holds until the
# pod restarts, which is the best that can be done when the store itself is failing.
_refused_in_memory: set[str] = set()


def refuse_in_memory(account: str) -> None:
    """Stop an account for this process when the durable stop cannot be recorded."""
    _refused_in_memory.add(_key(account))


def admit(store: Store, account: str) -> bool:
    """Return whether an account may start work, raising if its state cannot be read."""
    if _key(account) in _refused_in_memory:
        return False
    stopped, _ = state(store, account)
    return not stopped


def _extra_key(account: str, name: str) -> str:
    # Separate records: the main one is read by the usage report, which expects exactly its two flags.
    return _key(account).removesuffix(".json") + f"-{name}.json"


def _read_extra(body: bytes | None, field: str, kind: type) -> object | None:
    if body is None:
        return None
    try:
        record = json.loads(body, object_pairs_hook=_unique_pairs)
    except (ValueError, UnicodeDecodeError) as exc:
        raise SafetyStateError("malformed account safety state") from exc
    if not isinstance(record, dict) or set(record) != {field} or type(record[field]) is not kind:
        raise SafetyStateError("malformed account safety state")
    return cast(object, record[field])


def limited_until(store: Store, account: str, *, now: float | None = None) -> float | None:
    """Return when the current rate limit ends, or None when none is in force."""
    until = _read_extra(store.read(_extra_key(account, "limit"), fresh=True), "until", float)
    return until if isinstance(until, float) and until > (time.time() if now is None else now) else None


def credential_bad(store: Store, account: str) -> bool:
    """Return whether the login was refused as invalid or expired and not yet replaced."""
    body = store.read(_extra_key(account, "credential"), fresh=True)
    if body is None:
        return False
    try:
        record = json.loads(body, object_pairs_hook=_unique_pairs)
    except (ValueError, UnicodeDecodeError) as exc:
        raise SafetyStateError("malformed account safety state") from exc
    if record == {"bad": True}:
        return True
    if (
        not isinstance(record, dict)
        or set(record) != {"bad", "fingerprint"}
        or record["bad"] is not True
        or not isinstance(record["fingerprint"], str)
        or re.fullmatch(r"[0-9a-f]{64}", record["fingerprint"]) is None
    ):
        raise SafetyStateError("malformed account safety state")
    return True


def credential_changed(store: Store, account: str, credential: bytes) -> bool:
    """Clear a fingerprinted refusal only when the stored login has changed."""
    key = _extra_key(account, "credential")
    fingerprint = hashlib.sha256(credential).hexdigest()

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], bool]:
        body = snap.read(key)
        if body is None:
            return {}, True
        try:
            record = json.loads(body, object_pairs_hook=_unique_pairs)
        except (ValueError, UnicodeDecodeError) as exc:
            raise SafetyStateError("malformed account safety state") from exc
        if record == {"bad": True}:
            return {}, False
        if (
            not isinstance(record, dict)
            or set(record) != {"bad", "fingerprint"}
            or record["bad"] is not True
            or not isinstance(record["fingerprint"], str)
            or re.fullmatch(r"[0-9a-f]{64}", record["fingerprint"]) is None
        ):
            raise SafetyStateError("malformed account safety state")
        if record["fingerprint"] == fingerprint:
            return {}, False
        return {key: None}, True

    return store.transact(decide, "check account credential replacement")


def clear_credential(store: Store, account: str) -> None:
    """Forget a bad-credential mark; call it once a fresh login has been stored (re-bootstrap).

    Unlike a stop this is recoverable by design: a bad login says nothing about the account.
    """
    key = _extra_key(account, "credential")

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], None]:
        return {key: None}, None

    store.transact(decide, "clear account credential mark")


def observe(
    store: Store,
    account: str,
    *,
    status: int | None = None,
    diagnostic: str = "",
    now: float | None = None,
    credential: bytes | None = None,
) -> None:
    """Record a confirmed response; diagnostics are inspected but never persisted.

    A 403 or permission/terms diagnostic permanently stops the account. A rate limit records an
    observation and when it ends without clearing a stop. An invalid or expired login marks the
    credential bad, which is not a stop. Other responses do nothing. Storage failures propagate so
    callers can stop work on ambiguous writes.
    """
    key = _key(account)
    stop = is_disabled(status, diagnostic)
    rate_limited = is_rate_limit(status, diagnostic)
    bad_credential = is_bad_credential(status, diagnostic)
    if not (stop or rate_limited or bad_credential):
        return
    seen = time.time() if now is None else now
    limit_key, credential_key = _extra_key(account, "limit"), _extra_key(account, "credential")

    def decide(snap: SnapshotView) -> tuple[Mapping[str, bytes | None], None]:
        writes: dict[str, bytes | None] = {}
        if stop or rate_limited:
            stopped, limited = _read_state(snap.read(key))
            writes[key] = json.dumps(
                {"stopped": stopped or stop, "rate_limited": limited or rate_limited}
            ).encode()
        if rate_limited:
            earlier = _read_extra(snap.read(limit_key), "until", float)
            until = max(limit_reset(diagnostic, seen), earlier if isinstance(earlier, float) else 0.0)
            writes[limit_key] = json.dumps({"until": until}).encode()
        if bad_credential:
            existing = snap.read(credential_key)
            if existing is not None:
                # Validate the old mark before replacing it.
                try:
                    old = json.loads(existing, object_pairs_hook=_unique_pairs)
                except (ValueError, UnicodeDecodeError) as exc:
                    raise SafetyStateError("malformed account safety state") from exc
                if old != {"bad": True} and not (
                    isinstance(old, dict)
                    and set(old) == {"bad", "fingerprint"}
                    and old["bad"] is True
                    and isinstance(old["fingerprint"], str)
                    and re.fullmatch(r"[0-9a-f]{64}", old["fingerprint"])
                ):
                    raise SafetyStateError("malformed account safety state")
            mark: dict[str, object] = {"bad": True}
            if credential is not None:
                mark["fingerprint"] = hashlib.sha256(credential).hexdigest()
            writes[credential_key] = json.dumps(mark).encode()
        return writes, None

    store.transact(decide, "record account safety observation")
