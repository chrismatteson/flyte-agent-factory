"""Durable DONE requests, serialized in one state-store key.

Callers generate an ID once per declaration and retain it across enqueue retries.
The active request is resumed after restart; finishing it also activates the next one.
"""

from __future__ import annotations

import json
import math
import uuid
from dataclasses import asdict, dataclass, replace
from typing import Literal

from flyte_agent_factory._bridge import redact_tokens
from flyte_agent_factory._state_store import SnapshotView, Store

Outcome = Literal["done", "superseded", "failed"]

# Bound persisted state without evicting IDs needed for idempotence.
MAX_REQUESTS = 10000
MAX_TEXT = 65536
MAX_NUMBER = 2**53 - 1


class JournalError(RuntimeError):
    """The persisted journal cannot safely be interpreted."""


def create_request_id() -> str:
    """Create an ID for one declaration, before attempting to enqueue it."""
    return uuid.uuid4().hex


@dataclass(frozen=True)
class Request:
    id: str
    note: str
    attempts: int = 0
    due_at: float | None = None
    outcome: Outcome | None = None
    review_round: int | None = None


@dataclass(frozen=True)
class State:
    queue: list[Request]
    active: Request | None
    terminal: list[Request]


def _parse_request(value: object, *, terminal: bool) -> Request:
    if not isinstance(value, dict) or set(value) not in (
        {"id", "note", "attempts", "due_at", "outcome"},
        {"id", "note", "attempts", "due_at", "outcome", "review_round"},
    ):
        raise JournalError("invalid journal request")
    ident, note, attempts, due, outcome = (value[k] for k in ("id", "note", "attempts", "due_at", "outcome"))
    review_round = value.get("review_round")
    if (
        (review_round is not None and (type(review_round) is not int or not 1 <= review_round <= MAX_NUMBER))
        or not isinstance(ident, str)
        or not ident
        or len(ident) > MAX_TEXT
        or not isinstance(note, str)
        or len(note) > MAX_TEXT
        or type(attempts) is not int
        or not 0 <= attempts <= MAX_NUMBER
        or (
            due is not None
            and (type(due) not in (int, float) or not 0 <= due <= MAX_NUMBER or not math.isfinite(due))
        )
        or (due is not None and attempts == 0)
        or (outcome not in ("done", "superseded", "failed") if terminal else outcome is not None)
    ):
        raise JournalError("invalid journal request fields")
    return Request(ident, note, attempts, due, outcome, review_round)


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise JournalError("duplicate journal field")
        result[key] = value
    return result


def _decode(body: bytes | None) -> State:
    if body is None:
        return State([], None, [])
    try:
        data = json.loads(body, object_pairs_hook=_reject_duplicate_keys)
        if (
            not isinstance(data, dict)
            or set(data) != {"version", "queue", "active", "terminal"}
            or type(data["version"]) is not int
            or data["version"] != 1
            or not isinstance(data["queue"], list)
            or not isinstance(data["terminal"], list)
        ):
            raise JournalError("invalid journal envelope")
        queue = [_parse_request(v, terminal=False) for v in data["queue"]]
        active = _parse_request(data["active"], terminal=False) if data["active"] is not None else None
        terminal = [_parse_request(v, terminal=True) for v in data["terminal"]]
        ids = [r.id for r in queue + ([active] if active else []) + terminal]
        if len(ids) > MAX_REQUESTS:
            raise JournalError("too many journal requests")
        if any(r.attempts or r.due_at is not None or r.review_round is not None for r in queue):
            raise JournalError("invalid queued request state")
        if len(ids) != len(set(ids)):
            raise JournalError("duplicate journal request ID")
        return State(queue, active, terminal)
    except (ValueError, UnicodeDecodeError, TypeError, OverflowError) as exc:
        raise JournalError("invalid journal encoding") from exc


def _encode(state: State) -> bytes:
    body = json.dumps({"version": 1, **asdict(state)}, allow_nan=False, separators=(",", ":")).encode()
    _decode(body)
    return body


class Journal:
    def __init__(self, store: Store, key: str) -> None:
        self.store, self.key = store, key

    def read(self) -> State:
        return _decode(self.store.read(self.key, fresh=True))

    def enqueue(self, request_id: str, note: str) -> Request:
        if not isinstance(request_id, str) or not request_id or not isinstance(note, str):
            raise ValueError("request ID must be nonempty and note must be a string")
        note = redact_tokens(note)
        if len(request_id) > MAX_TEXT or len(note) > MAX_TEXT:
            raise ValueError("request ID or note is too long")
        request = Request(request_id, note)

        def decide(snap: SnapshotView) -> tuple[dict[str, bytes], Request]:
            state = _decode(snap.read(self.key))
            for existing in state.queue + ([state.active] if state.active else []) + state.terminal:
                if existing.id == request_id:
                    if existing.note != note:
                        raise ValueError("request ID already has a different note")
                    return {}, existing
            return {self.key: _encode(replace(state, queue=[*state.queue, request]))}, request

        return self.store.transact(decide, "enqueue DONE request")

    def activate(self) -> Request | None:
        def decide(snap: SnapshotView) -> tuple[dict[str, bytes], Request | None]:
            state = _decode(snap.read(self.key))
            if state.active or not state.queue:
                return {}, state.active
            state = replace(state, active=state.queue[0], queue=state.queue[1:])
            return {self.key: _encode(state)}, state.active

        return self.store.transact(decide, "activate DONE request")

    def select(self) -> Request | None:
        def decide(snap: SnapshotView) -> tuple[dict[str, bytes], Request | None]:
            state = _decode(snap.read(self.key))
            if state.active and state.active.due_at is not None and state.queue:
                terminal = replace(state.active, outcome="superseded")
                state = State(state.queue[1:], state.queue[0], [*state.terminal, terminal])
            elif state.active is None and state.queue:
                state = replace(state, active=state.queue[0], queue=state.queue[1:])
            else:
                return {}, state.active
            return {self.key: _encode(state)}, state.active

        return self.store.transact(decide, "select DONE request")

    def start_review(self, request_id: str, round_: int) -> Request:
        if type(round_) is not int or not 1 <= round_ <= MAX_NUMBER:
            raise ValueError("invalid review round")

        def decide(snap: SnapshotView) -> tuple[dict[str, bytes], Request]:
            state = _decode(snap.read(self.key))
            if state.active is None or state.active.id != request_id:
                raise ValueError("request is not available for review")
            previous = state.active.review_round
            if previous == round_ and state.active.due_at is None:
                return {}, state.active
            if previous is not None and (round_ <= previous or state.active.due_at is None):
                raise ValueError("request is not available for review")
            active = replace(state.active, review_round=round_, due_at=None)
            return {self.key: _encode(replace(state, active=active))}, active

        return self.store.transact(decide, "start DONE review")

    def retry(self, request_id: str, attempts: int, due_at: float) -> Request:
        if (
            type(attempts) is not int
            or not 0 <= attempts <= MAX_NUMBER
            or type(due_at) not in (int, float)
            or not 0 <= due_at <= MAX_NUMBER
            or not math.isfinite(due_at)
        ):
            raise ValueError("invalid retry state")

        def decide(snap: SnapshotView) -> tuple[dict[str, bytes], Request]:
            state = _decode(snap.read(self.key))
            if state.active is None or state.active.id != request_id:
                raise ValueError("request is not active")
            if attempts == state.active.attempts and due_at == state.active.due_at:
                return {}, state.active
            if attempts <= state.active.attempts or (
                state.active.due_at is not None and due_at < state.active.due_at
            ):
                raise ValueError("retry state would regress")
            active = replace(state.active, attempts=attempts, due_at=due_at)
            return {self.key: _encode(replace(state, active=active))}, active

        return self.store.transact(decide, "retry DONE request")

    def finish(self, request_id: str, outcome: Outcome) -> Request | None:
        if outcome not in ("done", "superseded", "failed"):
            raise ValueError("invalid outcome")

        def decide(snap: SnapshotView) -> tuple[dict[str, bytes], Request | None]:
            state = _decode(snap.read(self.key))
            if state.active is None or state.active.id != request_id:
                # A caller may retry after its successful response was lost.
                if any(r.id == request_id and r.outcome == outcome for r in state.terminal):
                    return {}, state.active
                raise ValueError("request is not active")
            terminal = replace(state.active, outcome=outcome)
            active = state.queue[0] if state.queue else None
            state = State(state.queue[1:], active, [*state.terminal, terminal])
            return {self.key: _encode(state)}, active

        return self.store.transact(decide, "finish DONE request")
