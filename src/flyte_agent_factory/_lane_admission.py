"""Durable admission for the fast and slow shards of one gate request.

Acquire before authorizing submission. A successful acquire is idempotent, but
it is not submission authorization: use the recovery journal's claim for that.
A lost create response is ambiguous; retain the permit until the exact remote
execution is observed terminal. Unclaimed attempts may be abandoned in the
journal before their permits are reclaimed.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

from flyte_agent_factory import _lane_recovery, _state_store


class AdmissionError(RuntimeError):
    """The admission record is missing or corrupt."""


@dataclasses.dataclass(frozen=True)
class Closed:
    """The request found no capacity: shard `shard` (from 0) of `lane` was unplaced on its last attempt."""

    lane: str
    shard: int


class RequestClosed(Exception):
    """`Admission.acquire` refused: the request found no capacity (`closed`) and admits nothing more.

    Not an `AdmissionError` nor a `ValueError`: callers treat those as faults, and this is a verdict.
    """

    def __init__(self, closed: Closed) -> None:
        super().__init__(f"shard {closed.shard + 1} of the {closed.lane!r} lane found no capacity")
        self.closed = closed


class Admission:
    """A gate request's shared cap, persisted in a single transactional key.

    All launchers must use the same request ID and cap. None means unlimited.
    Reopen with recover=True to fail closed if the record disappeared.
    """

    def __init__(
        self,
        store: _state_store.Store,
        request: str,
        cap: int | None,
        *,
        recover: bool = False,
        _defer: bool = False,
    ):
        if (
            not isinstance(request, str)
            or not request
            or (cap is not None and (type(cap) is not int or cap < 1))
        ):
            raise ValueError("invalid request or cap")
        self.store, self.request, self.cap = store, request, cap
        self.key = "lane-admission/" + hashlib.sha256(request.encode()).hexdigest() + ".json"

        def create(snap: _state_store.SnapshotView) -> tuple[Mapping[str, bytes | None], None]:
            body = snap.read(self.key)
            if body is None:
                if recover:
                    raise AdmissionError("admission record is missing")
                return {self.key: self._encode({})}, None
            self._decode(body)
            return {}, None

        if not _defer:
            store.transact(create, "create lane admission")

    def _encode(self, entries: dict[str, dict[str, Any]], closed: Closed | None = None) -> bytes:
        data: dict[str, Any] = {"version": 1, "request": self.request, "cap": self.cap, "entries": entries}
        if closed is not None:
            data["closed"] = dataclasses.asdict(closed)
        return json.dumps(data, sort_keys=True).encode()

    def _decode(self, body: bytes) -> dict[str, dict[str, Any]]:
        return self._load(body)[0]

    def _load(self, body: bytes) -> tuple[dict[str, dict[str, Any]], Closed | None]:
        """Return the record's entries and its no-capacity marker; raise AdmissionError if it is invalid."""
        try:
            data = json.loads(body)
            keys = {"version", "request", "cap", "entries"}
            if not isinstance(data, dict) or set(data) not in (keys, keys | {"closed"}):
                raise ValueError()
            closed = None
            if "closed" in data:
                marker = data["closed"]
                if (
                    not isinstance(marker, dict)
                    or set(marker) != {"lane", "shard"}
                    or not isinstance(marker["lane"], str)
                    or not marker["lane"]
                    or type(marker["shard"]) is not int
                    or marker["shard"] < 0
                ):
                    raise ValueError()
                closed = Closed(marker["lane"], marker["shard"])
            if (
                type(data["version"]) is not int
                or data["version"] != 1
                or data["request"] != self.request
                or data["cap"] != self.cap
                or type(data["cap"]) is not type(self.cap)
            ):
                raise ValueError()
            entries = data["entries"]
            if not isinstance(entries, dict):
                raise ValueError()
            names = set()
            for identity, entry in entries.items():
                if not isinstance(entry, dict) or set(entry) != {
                    "run",
                    "head",
                    "lane",
                    "shard",
                    "attempt",
                    "owner",
                    "remote",
                    "released",
                }:
                    raise ValueError()
                if identity != _lane_recovery.build_attempt_id(
                    entry["run"], entry["head"], entry["lane"], entry["shard"], entry["attempt"]
                ):
                    raise ValueError()
                if (
                    not isinstance(entry["owner"], str)
                    or not entry["owner"]
                    or type(entry["released"]) is not bool
                ):
                    raise ValueError()
                remote = entry["remote"]
                if (
                    not isinstance(remote, dict)
                    or set(remote)
                    not in (
                        {"name", "project", "domain", "tree", "history", "pytest_args", "mode", "image"},
                        {
                            "name",
                            "project",
                            "domain",
                            "tree",
                            "history",
                            "pytest_args",
                            "mode",
                            "image",
                            "binding",
                        },
                    )
                    or not isinstance(remote["pytest_args"], list)
                ):
                    raise ValueError()
                execution = _lane_recovery.RemoteExecution(
                    **{**remote, "pytest_args": tuple(remote["pytest_args"])}
                )
                name = (execution.project, execution.domain, execution.name)
                if name in names:
                    raise ValueError()
                names.add(name)
            if self.cap is not None and sum(not e["released"] for e in entries.values()) > self.cap:
                raise ValueError()
            return entries, closed
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeError) as exc:
            raise AdmissionError("invalid admission record") from exc

    def find_existing(
        self, run: str, head: str, lane: str, shard: int, attempt: int, owner: str
    ) -> _lane_recovery.RemoteExecution | None:
        """Recover a permit written before its journal reservation by an older controller."""
        identity = _lane_recovery.build_attempt_id(run, head, lane, shard, attempt)
        body = self.store.read(self.key, fresh=True)
        if body is None:
            raise AdmissionError("admission record is missing")
        entry = self._decode(body).get(identity)
        if entry is None:
            return None
        if entry["owner"] != owner or entry["released"]:
            raise ValueError("attempt admission ownership is uncertain")
        remote = entry["remote"]
        return _lane_recovery.RemoteExecution(**{**remote, "pytest_args": tuple(remote["pytest_args"])})

    def list_owned(
        self, run: str, head: str, lane: str, owner: str
    ) -> list[tuple[int, int, _lane_recovery.RemoteExecution]]:
        """Return unreleased permits for this controller and lane."""
        body = self.store.read(self.key, fresh=True)
        if body is None:
            raise AdmissionError("admission record is missing")
        result = []
        for entry in self._decode(body).values():
            if (entry["run"], entry["head"], entry["lane"], entry["owner"], entry["released"]) != (
                run,
                head,
                lane,
                owner,
                False,
            ):
                continue
            remote = entry["remote"]
            execution = _lane_recovery.RemoteExecution(
                **{**remote, "pytest_args": tuple(remote["pytest_args"])}
            )
            result.append((entry["shard"], entry["attempt"], execution))
        return result

    def read_closed(self) -> Closed | None:
        """Return the request's no-capacity marker, None while it is open."""
        body = self.store.read(self.key, fresh=True)
        if body is None:
            raise AdmissionError("admission record is missing")
        return self._load(body)[1]

    def acquire(
        self,
        run: str,
        head: str,
        lane: str,
        shard: int,
        attempt: int,
        owner: str,
        remote: _lane_recovery.RemoteExecution,
        *,
        handoff: tuple[int, _lane_recovery.TerminalEvidence] | None = None,
    ) -> bool:
        """Try once; False means full. Retry with a caller-controlled deadline.

        Raise `RequestClosed` once the request found no capacity; never retry that. `handoff` is the same
        shard's previous attempt (its number and terminal evidence), whose permit is released in this
        transaction: a retry keeps its shard's slot rather than racing every waiting shard for it.
        """
        identity = _lane_recovery.build_attempt_id(run, head, lane, shard, attempt)
        if not isinstance(owner, str) or not owner or not isinstance(remote, _lane_recovery.RemoteExecution):
            raise ValueError("invalid owner or remote")
        remote_data = asdict(remote)
        remote_data["pytest_args"] = list(remote.pytest_args)
        if not remote.binding:
            remote_data.pop("binding")
        entry = {
            "run": run,
            "head": head,
            "lane": lane,
            "shard": shard,
            "attempt": attempt,
            "owner": owner,
            "remote": remote_data,
            "released": False,
        }

        def decide(snap: _state_store.SnapshotView) -> tuple[Mapping[str, bytes | None], bool | Closed]:
            entries, closed = self._read(snap)
            handed = handoff is not None and self._release_entry(
                entries,
                _lane_recovery.build_attempt_id(run, head, lane, shard, handoff[0]),
                owner,
                handoff[1],
            )
            writes: Mapping[str, bytes | None] = {self.key: self._encode(entries, closed)} if handed else {}
            if closed is not None:
                # Before an existing permit: one a lost reply left behind is reclaimed by the caller.
                return writes, closed
            existing = entries.get(identity)
            if existing is not None:
                if existing != entry:
                    raise ValueError("attempt binding differs or was released")
                return writes, True
            if any(
                (e["remote"]["project"], e["remote"]["domain"], e["remote"]["name"])
                == (remote.project, remote.domain, remote.name)
                for e in entries.values()
            ):
                raise ValueError("remote execution already bound")
            if self.cap is not None and sum(not e["released"] for e in entries.values()) >= self.cap:
                return writes, False
            entries[identity] = entry
            return {self.key: self._encode(entries, closed)}, True

        # The handoff release commits even when the request is closed: the refusal is raised after it.
        granted = self.store.transact(decide, "acquire lane admission")
        if isinstance(granted, Closed):
            raise RequestClosed(granted)
        return granted

    def release(
        self,
        run: str,
        head: str,
        lane: str,
        shard: int,
        attempt: int,
        owner: str,
        *,
        terminal: _lane_recovery.TerminalEvidence,
        close: bool = False,
    ) -> None:
        """Release only on authoritative terminal evidence for the bound remote.

        `close` records, in the same transaction, that this attempt was its shard's last and was never placed:
        the request then admits nothing more (see `acquire`). Written in a later transaction, a waiting shard
        could take the freed slot in between and submit.
        """
        identity = _lane_recovery.build_attempt_id(run, head, lane, shard, attempt)
        _check_terminal(terminal)

        def decide(snap: _state_store.SnapshotView) -> tuple[Mapping[str, bytes | None], None]:
            entries, closed = self._read(snap)
            released = self._release_entry(entries, identity, owner, terminal)
            if close and closed is None:
                closed = Closed(lane, shard)
            elif not released:
                return {}, None
            return {self.key: self._encode(entries, closed)}, None

        self.store.transact(decide, "release lane admission")

    @staticmethod
    def _release_entry(
        entries: dict[str, dict[str, Any]],
        identity: str,
        owner: str,
        terminal: _lane_recovery.TerminalEvidence,
    ) -> bool:
        """Mark the attempt's permit released in `entries`; False when it already was."""
        _check_terminal(terminal)
        entry = entries.get(identity)
        remote = asdict(terminal.remote)
        remote["pytest_args"] = list(terminal.remote.pytest_args)
        if not terminal.remote.binding:
            remote.pop("binding")
        if entry is None or entry["owner"] != owner or entry["remote"] != remote:
            raise ValueError("terminal evidence or owner does not match")
        if entry["released"]:
            return False
        entry["released"] = True
        return True

    def reclaim_unclaimed(
        self,
        journal: _lane_recovery.Journal,
        shard: int,
        attempt: int,
        owner: str,
        remote: _lane_recovery.RemoteExecution,
    ) -> None:
        """Release only after the journal has permanently barred submission."""
        if not journal.abandon_unclaimed(shard, attempt, remote):
            return
        identity = _lane_recovery.build_attempt_id(
            journal.plan.run_id, journal.plan.head, journal.plan.lane, shard, attempt
        )
        remote_data = asdict(remote)
        remote_data["pytest_args"] = list(remote.pytest_args)
        if not remote.binding:
            remote_data.pop("binding")

        def decide(snap: _state_store.SnapshotView) -> tuple[Mapping[str, bytes | None], None]:
            entries, closed = self._read(snap)
            entry = entries.get(identity)
            if entry is None:
                return {}, None
            if entry["owner"] != owner or entry["remote"] != remote_data:
                raise ValueError("admission and journal differ")
            if entry["released"]:
                return {}, None
            entry["released"] = True
            return {self.key: self._encode(entries, closed)}, None

        self.store.transact(decide, "reclaim unclaimed lane admission")

    def _read(self, snap: _state_store.SnapshotView) -> tuple[dict[str, dict[str, Any]], Closed | None]:
        body = snap.read(self.key)
        if body is None:
            raise AdmissionError("admission record is missing")
        return self._load(body)


def _check_terminal(terminal: _lane_recovery.TerminalEvidence) -> None:
    if not isinstance(terminal, _lane_recovery.TerminalEvidence) or terminal.state not in {
        "succeeded",
        "failed",
        "aborted",
    }:
        raise ValueError("terminal evidence required")
