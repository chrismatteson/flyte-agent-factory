"""Durable, transactionally updated plans and attempt budgets for lane recovery.

A caller supplies a unique run ID and the full immutable commit ID. Reopen with the
same plan after a restart. A reservation remains charged until the caller settles it,
including when the process dies, so recovery cannot silently reset the budget.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Literal

from flyte_agent_factory import _state_store


class JournalError(RuntimeError):
    """The stored journal is malformed or inconsistent."""


def _hash_parts(parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _is_integer_at_least(value: object, minimum: int) -> bool:
    return type(value) is int and value >= minimum


def build_attempt_id(run_id: str, head: str, lane: str, shard: int, attempt: int) -> str:
    """Return the stable identity of one attempt, scoped to an independent run."""
    if not run_id or not isinstance(run_id, str) or not isinstance(lane, str) or not lane:
        raise ValueError("run ID and lane must be nonempty strings")
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
        raise ValueError("head must be a full lowercase commit ID")
    if not _is_integer_at_least(shard, 0) or not _is_integer_at_least(attempt, 1):
        raise ValueError("invalid shard or attempt")
    return _hash_parts([run_id, head, lane, shard, attempt])


#: Flyte refuses a longer run name ("must be no more than 30 characters" on OSS Flyte).
RUN_NAME_LIMIT = 30


def build_run_name(attempt_id: str) -> str:
    """Return the Flyte run name of an attempt: `lane-` and the first 100 bits of its identity."""
    return "lane-" + attempt_id[: RUN_NAME_LIMIT - len("lane-")]


def legacy_run_name(attempt_id: str) -> str:
    """Return the name engines before `build_run_name` gave an attempt; its run is still recovered by it."""
    return "lane-" + attempt_id


def build_shard_id(run_id: str, head: str, lane: str, shard: int) -> str:
    """Return the stable identity of a shard within a run."""
    build_attempt_id(run_id, head, lane, shard, 1)
    return _hash_parts([run_id, head, lane, shard])


@dataclass(frozen=True)
class Plan:
    """Immutable lane inputs; budget and reservations use the same integer unit."""

    run_id: str
    head: str
    lane: str
    shards: tuple[tuple[str, ...], ...]
    budget: int
    wall_timeout: int

    def __post_init__(self) -> None:
        build_attempt_id(self.run_id, self.head, self.lane, 0, 1)
        if (
            not isinstance(self.shards, tuple)
            or not self.shards
            or any(
                not isinstance(s, tuple) or not s or any(not isinstance(f, str) or not f for f in s)
                for s in self.shards
            )
            or not _is_integer_at_least(self.budget, 1)
            or not _is_integer_at_least(self.wall_timeout, 1)
        ):
            raise ValueError("invalid plan")


@dataclass(frozen=True)
class RemoteExecution:
    """The remote namespace, run name, and exact inputs submitted for an attempt."""

    name: str
    project: str
    domain: str
    tree: str
    history: str
    pytest_args: tuple[str, ...]
    mode: str
    image: str
    binding: str = ""

    def __post_init__(self) -> None:
        if (
            any(
                not isinstance(v, str) or not v
                for v in (
                    self.name,
                    self.project,
                    self.domain,
                    self.tree,
                    self.history,
                    self.mode,
                    self.image,
                )
            )
            or not isinstance(self.binding, str)
            or not isinstance(self.pytest_args, tuple)
            or any(not isinstance(v, str) for v in self.pytest_args)
        ):
            raise ValueError("invalid remote execution")


@dataclass(frozen=True)
class TerminalEvidence:
    """An authoritative terminal observation for the exact remote execution.

    The caller must obtain this from the remote backend, not infer it from a
    timeout, missing run, or abort acknowledgement.
    """

    remote: RemoteExecution
    state: str


@dataclass(frozen=True)
class Attempt:
    """A reservation and its optional final charge."""

    shard: int
    number: int
    reserved: int
    charged: int | None
    id: str
    remote: RemoteExecution
    submission_owner: str | None = None
    queued_since: float | None = None
    cancel_requested: bool = False
    #: The runtime cap the child was submitted with when it is lower than the one frozen in `remote.binding`
    #: (a permit wait used up some of the budget); recorded by `Journal.claim`, which commits it.
    submitted_runtime_s: int | None = None


@dataclass(frozen=True)
class State:
    """A consistent view of a frozen plan and all its attempts."""

    plan: Plan
    attempts: tuple[Attempt, ...]
    deadline: float
    status: Literal["ACTIVE", "CANCELLING"] = "ACTIVE"
    cancel_reason: str | None = None

    def compute_remaining_time(self) -> float:
        """Return wall-clock seconds left, including time spent offline."""
        return max(0.0, self.deadline - time.time())

    @property
    def remaining(self) -> int:
        """Return budget not spent or reserved by unfinished attempts."""
        return self.plan.budget - sum(a.reserved if a.charged is None else a.charged for a in self.attempts)


def _encode(state: State) -> bytes:
    p = state.plan
    return json.dumps(
        {
            "version": 5,
            "deadline": state.deadline,
            "status": state.status,
            "cancel_reason": state.cancel_reason,
            "plan": {
                "run_id": p.run_id,
                "head": p.head,
                "lane": p.lane,
                "shards": p.shards,
                "budget": p.budget,
                "wall_timeout": p.wall_timeout,
            },
            "attempts": [{**vars(a), "remote": vars(a.remote)} for a in state.attempts],
        },
        sort_keys=True,
    ).encode()


def _decode(body: bytes) -> State:
    try:
        data = json.loads(body)
        if isinstance(data, dict) and data.get("version") in (1, 2):
            raise JournalError(
                f"legacy journal version {data['version']}: submission state is uncertain; "
                "manual investigation and migration are required"
            )
        if not isinstance(data, dict) or type(data.get("version")) is not int:
            raise ValueError("invalid version or fields")
        version = data["version"]
        fields = {"version", "plan", "attempts", "deadline"}
        if version in (4, 5):
            fields |= {"status", "cancel_reason"}
        if version not in (3, 4, 5) or set(data) != fields:
            raise ValueError("invalid version or fields")
        status = data.get("status", "ACTIVE")
        reason = data.get("cancel_reason")
        if not (
            (status == "ACTIVE" and reason is None)
            or (status == "CANCELLING" and isinstance(reason, str) and bool(reason))
        ):
            raise ValueError("invalid cancellation state")
        p = data["plan"]
        if set(p) != {"run_id", "head", "lane", "shards", "budget", "wall_timeout"} or not isinstance(
            p["shards"], list
        ):
            raise ValueError("invalid plan fields")
        if any(not isinstance(s, list) for s in p["shards"]):
            raise ValueError("invalid shards")
        plan = Plan(
            p["run_id"],
            p["head"],
            p["lane"],
            tuple(tuple(s) for s in p["shards"]),
            p["budget"],
            p["wall_timeout"],
        )
        if not isinstance(data["attempts"], list):
            raise ValueError("invalid attempts")
        deadline = data["deadline"]
        if type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline <= 0:
            raise ValueError("invalid deadline")
        attempts = []
        seen = set()
        remote_names = set()
        for item in data["attempts"]:
            fields = {"shard", "number", "reserved", "charged", "id", "remote", "submission_owner"}
            if version == 5 or {"queued_since", "cancel_requested"} <= set(item):
                fields |= {"queued_since", "cancel_requested"}
            if "submitted_runtime_s" in item:
                fields.add("submitted_runtime_s")
            if set(item) != fields:
                raise ValueError("invalid attempt fields")
            remote = item["remote"]
            if set(remote) not in (
                {
                    "name",
                    "project",
                    "domain",
                    "tree",
                    "history",
                    "pytest_args",
                    "mode",
                    "image",
                },
                {"name", "project", "domain", "tree", "history", "pytest_args", "mode", "image", "binding"},
            ):
                raise ValueError("invalid remote fields")
            if not isinstance(remote["pytest_args"], list):
                raise ValueError("invalid remote arguments")
            remote = RemoteExecution(**{**remote, "pytest_args": tuple(remote["pytest_args"])})
            a = Attempt(**{**item, "remote": remote})
            if (
                (
                    a.queued_since is not None
                    and (
                        type(a.queued_since) not in (int, float)
                        or not math.isfinite(a.queued_since)
                        or a.queued_since <= 0
                    )
                )
                or type(a.cancel_requested) is not bool
                or (a.submitted_runtime_s is not None and not _is_integer_at_least(a.submitted_runtime_s, 1))
                or (
                    a.submission_owner is not None
                    and (not isinstance(a.submission_owner, str) or not a.submission_owner)
                )
                or not _is_integer_at_least(a.shard, 0)
                or a.shard >= len(plan.shards)
                or not _is_integer_at_least(a.number, 1)
                or not _is_integer_at_least(a.reserved, 1)
                or (
                    a.charged is not None
                    and (not _is_integer_at_least(a.charged, 0) or a.charged > a.reserved)
                )
                or a.id != build_attempt_id(plan.run_id, plan.head, plan.lane, a.shard, a.number)
                or (a.shard, a.number) in seen
                or (a.remote.project, a.remote.domain, a.remote.name) in remote_names
            ):
                raise ValueError("invalid attempt")
            seen.add((a.shard, a.number))
            remote_names.add((a.remote.project, a.remote.domain, a.remote.name))
            attempts.append(a)
        state = State(plan, tuple(attempts), deadline, status, reason)
        if state.remaining < 0:
            raise ValueError("budget exceeded")
        return state
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError) as exc:
        raise JournalError("invalid lane recovery journal") from exc


class Journal:
    """A run's journal on the configured durable state store.

    Initialization creates the plan once, or checks that the existing plan matches.
    Pass recover=True when reopening: missing state then fails instead of starting over.
    Mutations use the store's CAS transaction and are safe to retry after a lost reply.
    """

    def __init__(
        self, store: _state_store.Store, plan: Plan, *, recover: bool = False, _defer: bool = False
    ) -> None:
        self.store = store
        self.plan = plan
        self.key = "lane-recovery/" + _hash_parts([plan.run_id, plan.lane]) + ".json"

        def create(snap: _state_store.SnapshotView) -> tuple[Mapping[str, bytes | None], None]:
            body = snap.read(self.key)
            if body is None:
                if recover:
                    raise JournalError("lane recovery journal is missing")
                return {self.key: _encode(State(plan, (), time.time() + plan.wall_timeout))}, None
            if _decode(body).plan != plan:
                raise ValueError("existing plan differs from requested plan")
            return {}, None

        if not _defer:
            store.transact(create, "create lane recovery journal")

    def read(self) -> State:
        """Read the latest state; a missing or corrupt journal is an error."""
        body = self.store.read(self.key, fresh=True)
        if body is None:
            raise JournalError("lane recovery journal is missing")
        state = _decode(body)
        if state.plan != self.plan:
            raise JournalError("lane recovery plan changed")
        return state

    def begin_cancel(self, reason: str) -> None:
        """Permanently stop new reservations and claims, retaining the first reason.

        Previously authorized submissions remain uncertain. This does not fence an
        already authorized or sent create RPC; callers must recover its outcome.
        """
        if not isinstance(reason, str) or not reason:
            raise ValueError("cancellation reason must be a nonempty string")

        def change(state: State) -> State:
            if state.status == "CANCELLING":
                return state
            return replace(state, status="CANCELLING", cancel_reason=reason)

        self._apply_change(change)

    def start(self, shard: int, attempt: int, reserve: int, *, remote: RemoteExecution) -> str:
        """Reserve budget and return the attempt ID; repeat the same request safely."""
        identity = build_attempt_id(self.plan.run_id, self.plan.head, self.plan.lane, shard, attempt)
        if (
            shard >= len(self.plan.shards)
            or not _is_integer_at_least(reserve, 1)
            or not isinstance(remote, RemoteExecution)
        ):
            raise ValueError("invalid shard or reservation")

        def change(state: State) -> State:
            if state.status == "CANCELLING":
                raise ValueError("lane is cancelling")
            for a in state.attempts:
                if (a.shard, a.number) == (shard, attempt):
                    if a.reserved != reserve or a.remote != remote:
                        raise ValueError("attempt already has a different reservation")
                    return state
            if state.compute_remaining_time() <= 0:
                raise ValueError("wall-clock deadline expired")
            if any(
                (a.remote.project, a.remote.domain, a.remote.name)
                == (remote.project, remote.domain, remote.name)
                for a in state.attempts
            ):
                raise ValueError("remote run already belongs to another attempt")
            if reserve > state.remaining:
                raise ValueError("insufficient budget")
            return replace(
                state, attempts=(*state.attempts, Attempt(shard, attempt, reserve, None, identity, remote))
            )

        self._apply_change(change)
        return identity

    def claim(
        self,
        shard: int,
        attempt: int,
        owner: str,
        *,
        deadline: float | None = None,
        runtime_seconds: int | None = None,
    ) -> bool:
        """Claim the sole submission authorization; False means recover the recorded intent.

        `runtime_seconds` is the cap the child is submitted with when it is lower than the frozen binding's.

        A lost response is uncertain: even the same owner must recover, never resubmit.
        Submit immediately after a successful claim and honor the journal deadline.
        """
        build_attempt_id(self.plan.run_id, self.plan.head, self.plan.lane, shard, attempt)
        if not isinstance(owner, str) or not owner:
            raise ValueError("owner must be a nonempty string")

        def decide(snap: _state_store.SnapshotView) -> tuple[Mapping[str, bytes | None], bool]:
            body = snap.read(self.key)
            if body is None:
                raise JournalError("lane recovery journal is missing")
            state = _decode(body)
            if state.plan != self.plan:
                raise JournalError("lane recovery plan changed")
            if state.status == "CANCELLING":
                raise ValueError("lane is cancelling")
            attempts = list(state.attempts)
            for i, a in enumerate(attempts):
                if (a.shard, a.number) == (shard, attempt):
                    if a.submission_owner is not None:
                        return {}, False
                    if a.charged is not None:
                        raise ValueError("attempt already finished")
                    if state.compute_remaining_time() <= 0 or (
                        deadline is not None and time.time() >= deadline
                    ):
                        raise ValueError("wall-clock deadline expired")
                    attempts[i] = replace(a, submission_owner=owner, submitted_runtime_s=runtime_seconds)
                    return {self.key: _encode(replace(state, attempts=tuple(attempts)))}, True
            raise ValueError("attempt not found")

        claimed = self.store.transact(decide, "claim lane submission")
        # A committed claim remains consumed even if the reply arrives too late.
        return claimed and self.read().compute_remaining_time() > 0

    def abandon_unclaimed(self, shard: int, attempt: int, remote: RemoteExecution) -> bool:
        """Permanently prevent an unclaimed attempt from being submitted."""

        def decide(snap: _state_store.SnapshotView) -> tuple[Mapping[str, bytes | None], bool]:
            body = snap.read(self.key)
            if body is None:
                raise JournalError("lane recovery journal is missing")
            state = _decode(body)
            if state.plan != self.plan:
                raise JournalError("lane recovery plan changed")
            attempts = list(state.attempts)
            for i, item in enumerate(attempts):
                if (item.shard, item.number) == (shard, attempt):
                    if item.remote != remote:
                        raise ValueError("admission and journal differ")
                    if item.submission_owner is not None or item.charged not in (None, 0):
                        return {}, False
                    if item.charged == 0:
                        return {}, True
                    attempts[i] = replace(item, charged=0)
                    return {self.key: _encode(replace(state, attempts=tuple(attempts)))}, True
            return {}, False

        return self.store.transact(decide, "abandon unclaimed lane attempt")

    def observe_queue(self, shard: int, attempt: int, *, queued: bool, cancel: bool = False) -> Attempt:
        """Persist the first continuous queue observation and any cancellation intent."""

        def change(state: State) -> State:
            attempts = list(state.attempts)
            for i, item in enumerate(attempts):
                if (item.shard, item.number) == (shard, attempt):
                    since = (item.queued_since or time.time()) if queued else None
                    attempts[i] = replace(
                        item,
                        queued_since=since,
                        cancel_requested=(item.cancel_requested or cancel) if queued else False,
                    )
                    return replace(state, attempts=tuple(attempts))
            raise ValueError("attempt not found")

        self._apply_change(change)
        return next(a for a in self.read().attempts if (a.shard, a.number) == (shard, attempt))

    def finish(
        self, shard: int, attempt: int, charged: int, *, terminal: TerminalEvidence | None = None
    ) -> None:
        """Settle an attempt; claimed submissions require authoritative terminal evidence."""
        build_attempt_id(self.plan.run_id, self.plan.head, self.plan.lane, shard, attempt)
        if not _is_integer_at_least(charged, 0):
            raise ValueError("invalid charge")

        def change(state: State) -> State:
            attempts = list(state.attempts)
            for i, a in enumerate(attempts):
                if (a.shard, a.number) == (shard, attempt):
                    if a.submission_owner is not None and (
                        not isinstance(terminal, TerminalEvidence)
                        or terminal.remote != a.remote
                        or terminal.state not in {"succeeded", "failed", "aborted"}
                    ):
                        raise ValueError("claimed attempt requires matching terminal evidence")
                    if charged > a.reserved or (a.charged is not None and a.charged != charged):
                        raise ValueError("invalid or conflicting charge")
                    attempts[i] = replace(a, charged=charged)
                    return replace(state, attempts=tuple(attempts))
            raise ValueError("attempt not found")

        self._apply_change(change)

    def _apply_change(self, change: Callable[[State], State]) -> None:
        def decide(snap: _state_store.SnapshotView) -> tuple[Mapping[str, bytes | None], None]:
            body = snap.read(self.key)
            if body is None:
                raise JournalError("lane recovery journal is missing")
            state = _decode(body)
            if state.plan != self.plan:
                raise JournalError("lane recovery plan changed")
            updated = change(state)
            return ({self.key: _encode(updated)} if updated != state else {}), None

        self.store.transact(decide, "update lane recovery journal")
