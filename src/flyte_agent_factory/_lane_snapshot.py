"""Write-once launcher inputs for a gate request.

Create before submitting anything; on restart use open_snapshot, never create a new
plan or deadline. The caller must keep the referenced remote objects immutable for the entire request.
The caller must enforce the stored absolute deadline, including when it has expired;
opening a snapshot never extends it or decides whether work may start.
All writers to this namespace must use this protocol; deletion cannot be detected.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit

from flyte_agent_factory import _lane_shards, _state_store
from flyte_agent_factory._slow_lane import Knobs, LanePlan


class SnapshotError(RuntimeError):
    """The request has no usable snapshot or is bound to different inputs."""


class SnapshotMissing(SnapshotError):
    """No snapshot exists for this request and lane."""


def _build_snapshot_key(request_id: str, lane: str) -> str:
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("request ID must be a nonempty string")
    if not isinstance(lane, str) or not lane:
        raise ValueError("lane must be a nonempty string")
    identity = json.dumps([request_id, lane], ensure_ascii=True, separators=(",", ":"))
    return f"lane-snapshots/{hashlib.sha256(identity.encode()).hexdigest()}.json"


def _is_string_tuple(value: object) -> bool:
    return isinstance(value, tuple) and all(isinstance(item, str) and item for item in value)


@dataclass(frozen=True)
class LaunchSnapshot:
    """All inputs to a lane launch; deadline is an absolute Unix timestamp."""

    request_id: str
    head: str
    lane: str
    plan: LanePlan
    deadline: float
    config: Knobs
    tree_uri: str
    history_uri: str
    pytest_args: tuple[str, ...]

    def __post_init__(self) -> None:
        _build_snapshot_key(self.request_id, self.lane)
        if not isinstance(self.head, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", self.head):
            raise ValueError("head must be a full lowercase commit ID")
        p = self.plan
        if (
            not isinstance(self.lane, str)
            or not self.lane
            or not isinstance(p, LanePlan)
            or p.lane != self.lane
            or not isinstance(p.shards, tuple)
            or not p.shards
            or not all(_is_string_tuple(s) for s in p.shards)
            or not isinstance(p.selections, tuple)
            or not all(_is_string_tuple(s) for s in p.selections)
            or not isinstance(p.expected_seconds, tuple)
            or len(p.shards) != len(p.selections)
            or len(p.shards) != len(p.expected_seconds)
            or p.where not in ((), ("tests",))
            or type(p.file_count) is not int
            or p.file_count < 0
            or not all(_is_number(n, nonnegative=True) for n in (*p.expected_seconds, p.total_seconds))
        ):
            raise ValueError("invalid lane plan")
        if not _is_valid_plan(p):
            raise ValueError("invalid lane plan coverage or selection")
        if not isinstance(self.pytest_args, tuple) or any(
            not isinstance(arg, str) for arg in self.pytest_args
        ):
            raise ValueError("invalid pytest arguments")
        if not _is_number(self.deadline) or self.deadline <= 0:
            raise ValueError("invalid absolute deadline")
        if not isinstance(self.config, Knobs) or any(
            type(v) is not int or v < 1 for v in asdict(self.config).values()
        ):
            raise ValueError("invalid lane configuration")
        for uri in (self.tree_uri, self.history_uri):
            if not _is_remote_uri(uri):
                raise ValueError("lane files require stable remote URIs")


def _is_valid_plan(plan: LanePlan) -> bool:
    if plan.selections != tuple(tuple(args) for args in _lane_shards.build_shard_args(plan.shards)):
        return False
    units = [unit for shard in plan.shards for unit in shard]
    if not units:
        return plan.shards == ((),) and plan.file_count == 0 and plan.where == () and plan.total_seconds == 0
    if any(not shard for shard in plan.shards) or len(units) != len(set(units)):
        return False
    files: dict[str, set[tuple[int, int]]] = {}
    for unit in units:
        name, marker, part = unit.partition(_lane_shards.PART_MARK)
        if not name:
            return False
        if marker:
            match = re.fullmatch(r"(0|[1-9][0-9]*)/([1-9][0-9]*)", part)
            if not match:
                return False
            index, count = map(int, match.groups())
            if count < 2 or index >= count:
                return False
        else:
            index, count = 0, 1
        files.setdefault(name, set()).add((index, count))
    return len(files) == plan.file_count and all(
        len(counts := {count for _, count in parts}) == 1 and len(parts) == next(iter(counts))
        for parts in files.values()
    )


def _is_remote_uri(uri: object) -> bool:
    if not isinstance(uri, str) or re.search(r"[\s\x00-\x1f\x7f]|%(?![0-9a-fA-F]{2})", uri):
        return False
    try:
        parsed = urlsplit(uri)
        port = parsed.port  # Access validates malformed ports.
        return bool(
            parsed.scheme
            and parsed.scheme.lower() != "file"
            and parsed.netloc
            and parsed.hostname
            and parsed.path
            and parsed.path != "/"
            and not parsed.username
            and not parsed.password
            and not parsed.query
            and not parsed.fragment
            and (port is None or port > 0)
        )
    except ValueError:
        return False


def _is_number(value: object, *, nonnegative: bool = False) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and (not nonnegative or value >= 0)
    )


def _encode(snapshot: LaunchSnapshot) -> bytes:
    fields = asdict(snapshot)
    fields["plan"] = snapshot.plan._asdict()
    return json.dumps(
        {"version": 1, "snapshot": fields}, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _decode(raw: bytes, request_id: str, lane: str) -> LaunchSnapshot:
    try:
        data = json.loads(raw)
        if (
            not isinstance(data, dict)
            or set(data) != {"version", "snapshot"}
            or type(data["version"]) is not int
            or data["version"] != 1
        ):
            raise ValueError("invalid version")
        fields = data["snapshot"]
        plan = fields["plan"]
        # JSON arrays become tuples again so the reopened plan stays immutable.
        for name in ("shards", "selections"):
            plan[name] = tuple(tuple(items) for items in plan[name])
        for name in ("expected_seconds", "where"):
            plan[name] = tuple(plan[name])
        fields["plan"] = LanePlan(**plan)
        if not isinstance(fields["pytest_args"], list):
            raise ValueError("invalid pytest arguments")
        fields["pytest_args"] = tuple(fields["pytest_args"])
        fields["config"] = Knobs(**fields["config"])
        result = LaunchSnapshot(**fields)
        if result.request_id != request_id or result.lane != lane or _encode(result) != raw:
            raise ValueError("inconsistent snapshot")
        return result
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise SnapshotError("invalid launcher snapshot") from exc


def create(store: _state_store.Store, snapshot: LaunchSnapshot) -> LaunchSnapshot:
    """Atomically create or confirm identical inputs; conflicting creators fail closed."""
    key = _build_snapshot_key(snapshot.request_id, snapshot.lane)
    encoded = _encode(snapshot)

    def decide(view: _state_store.SnapshotView) -> tuple[dict[str, bytes | None], LaunchSnapshot]:
        raw = view.read(key)
        if raw is None:
            return {key: encoded}, snapshot
        existing = _decode(raw, snapshot.request_id, snapshot.lane)
        if raw != encoded:
            raise SnapshotError("request is already bound to different launcher inputs")
        return {}, existing

    return store.transact(decide, "freeze lane launcher inputs")


def open_snapshot(store: _state_store.Store, request_id: str, lane: str) -> LaunchSnapshot:
    """Read an existing request after restart; missing or corrupt state is an error."""
    raw = store.read(_build_snapshot_key(request_id, lane), fresh=True)
    if raw is None:
        raise SnapshotMissing("launcher snapshot is missing")
    return _decode(raw, request_id, lane)
