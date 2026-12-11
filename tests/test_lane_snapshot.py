from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from flyte_agent_factory import _lane_snapshot, _slow_lane
from tests.state_git import make_remote, make_store


def record():
    return _lane_snapshot.LaunchSnapshot(
        "gate/1",
        "a" * 40,
        "slow",
        _slow_lane.LanePlan((("tests/a.py",),), ((),), (1.0,), ("tests",), "slow", 1, 1.0),
        2000000000.0,
        _slow_lane.Knobs(2, 4, 60, 600),
        "s3://bucket/tree",
        "s3://bucket/history",
        ("-q", "-m", "slow"),
    )


def test_restart_and_mismatch(tmp_path):
    remote = make_remote(tmp_path)
    first = make_store(tmp_path, remote=remote, name="first")
    second = make_store(tmp_path, remote=remote, name="second")
    expected = record()
    assert _lane_snapshot.create(first, expected) == expected
    assert _lane_snapshot.open_snapshot(second, expected.request_id, expected.lane) == expected
    assert _lane_snapshot.create(second, expected) == expected
    for changed in (
        replace(expected, deadline=expected.deadline + 1),
        replace(expected, head="b" * 40),
        replace(expected, tree_uri="s3://bucket/other"),
    ):
        with pytest.raises(_lane_snapshot.SnapshotError):
            _lane_snapshot.create(second, changed)


def test_racing_creators(tmp_path):
    remote = make_remote(tmp_path)
    stores = [make_store(tmp_path, remote=remote, name=str(i), retries=50) for i in range(2)]
    expected = record()
    other = replace(expected, deadline=expected.deadline + 1)

    def create(args):
        try:
            return _lane_snapshot.create(*args)
        except _lane_snapshot.SnapshotError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, zip(stores, (expected, other), strict=True)))
    assert sum(value is not None for value in results) == 1
    assert _lane_snapshot.open_snapshot(stores[0], expected.request_id, expected.lane) in (expected, other)


def test_missing_corrupt_and_invalid(tmp_path):
    store = make_store(tmp_path)
    expected = record()
    with pytest.raises(_lane_snapshot.SnapshotError):
        _lane_snapshot.open_snapshot(store, expected.request_id, expected.lane)
    for uri in ("file:///tmp/tree", "/tmp/tree", "FILE:///tmp/tree"):
        with pytest.raises(ValueError):
            replace(expected, tree_uri=uri)
    _lane_snapshot.create(store, expected)
    store.write(
        {_lane_snapshot._build_snapshot_key(expected.request_id, expected.lane): b"{broken"}, "corrupt"
    )
    with pytest.raises(_lane_snapshot.SnapshotError):
        _lane_snapshot.open_snapshot(store, expected.request_id, expected.lane)
    with pytest.raises(_lane_snapshot.SnapshotError):
        _lane_snapshot.create(store, expected)


def test_equal_concurrent_creators(tmp_path):
    remote = make_remote(tmp_path)
    stores = [make_store(tmp_path, remote=remote, name=str(i), retries=50) for i in range(2)]
    expected = record()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda store: _lane_snapshot.create(store, expected), stores))
    assert results == [expected, expected]


def test_plan_and_config_are_bound(tmp_path):
    store = make_store(tmp_path)
    expected = record()
    _lane_snapshot.create(store, expected)
    changed_plan = expected.plan._replace(expected_seconds=(2.0,))
    for changed in (
        replace(expected, plan=changed_plan),
        replace(expected, config=replace(expected.config, cpus=3)),
    ):
        with pytest.raises(_lane_snapshot.SnapshotError):
            _lane_snapshot.create(store, changed)


def test_lanes_share_request_and_reopen_independently(tmp_path):
    store = make_store(tmp_path)
    slow = record()
    fast = replace(slow, lane="not slow", plan=slow.plan._replace(lane="not slow"))
    assert _lane_snapshot.create(store, slow) == slow
    assert _lane_snapshot.create(store, fast) == fast
    assert _lane_snapshot.open_snapshot(store, slow.request_id, slow.lane) == slow
    assert _lane_snapshot.open_snapshot(store, fast.request_id, fast.lane) == fast
    assert _lane_snapshot._build_snapshot_key("a/b", "c") != _lane_snapshot._build_snapshot_key("a", "b/c")


def test_planner_selections_and_coverage():
    from flyte_agent_factory import _lane_shards

    expected = record()
    shards = (("tests/a.py#0/2",), ("tests/a.py#1/2", "tests/b.py"))
    selections = tuple(tuple(s) for s in _lane_shards.build_shard_args(shards))
    plan = expected.plan._replace(
        shards=shards, selections=selections, expected_seconds=(1.0, 1.0), file_count=2
    )
    replace(expected, plan=plan)
    replace(expected, plan=plan._replace(where=()))  # Named pytest selection.
    replace(
        expected,
        plan=plan._replace(
            shards=((),), selections=((),), expected_seconds=(0.0,), file_count=0, total_seconds=0.0, where=()
        ),
    )
    incomplete = (("tests/a.py#0/2",), ("tests/b.py",))
    duplicate = (("tests/a.py",), ("tests/a.py",))
    for invalid in (
        plan._replace(selections=((), ())),
        plan._replace(file_count=3),
        plan._replace(
            shards=incomplete, selections=tuple(map(tuple, _lane_shards.build_shard_args(incomplete)))
        ),
        plan._replace(
            shards=duplicate, selections=tuple(map(tuple, _lane_shards.build_shard_args(duplicate)))
        ),
    ):
        with pytest.raises(ValueError):
            replace(expected, plan=invalid)


def test_expired_deadline_is_preserved(tmp_path):
    store = make_store(tmp_path)
    expired = replace(record(), deadline=1.0)
    assert _lane_snapshot.create(store, expired) == expired
    assert _lane_snapshot.open_snapshot(store, expired.request_id, expired.lane).deadline == 1.0


@pytest.mark.parametrize(
    "uri",
    [
        "s3:bucket/key",
        "s3:///key",
        "s3://bucket",
        "https://user:pass@host/key",
        "https://host/key?q=secret",
        "https://host/key#fragment",
        "s3://bucket/a b",
        "s3://bucket/%zz",
        "https://[broken/key",
    ],
)
def test_malformed_remote_uris(uri):
    with pytest.raises(ValueError):
        replace(record(), tree_uri=uri)


@pytest.mark.parametrize("lane", ["slow", "not slow"])
@pytest.mark.parametrize("max_shards", [1, 2, 5])
@pytest.mark.parametrize("named", [False, True])
def test_snapshot_accepts_planner_output(tmp_path, monkeypatch, lane, max_shards, named):
    import json

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    tests = tmp_path / "tests"
    tests.mkdir()
    files = ["tests/test_long.py", "tests/test_short.py", "tests/sub/test_other.py"]
    for name in files:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_example(): pass\n")
    (tests / "lane_durations.json").write_text(
        json.dumps({lane: dict(zip(files, [2000, 70, 50], strict=True))})
    )
    knobs = _slow_lane.Knobs(2, max_shards, 30, 600)
    args = ["-m", lane] + (["tests/test_short.py::test_example"] if named else [])
    plan = _slow_lane._plan_lane(args, knobs, _slow_lane.Budget(knobs.budget_s))

    assert plan.lane == lane
    assert plan.file_count == len(files)
    assert plan.where == (() if named else ("tests",))
    assert len(plan.shards) == max_shards
    assert sum("#" in unit for shard in plan.shards for unit in shard) > 1
    snapshot = replace(record(), lane=lane, plan=plan, config=knobs)
    assert snapshot.plan == plan
    assert _lane_snapshot._decode(_lane_snapshot._encode(snapshot), snapshot.request_id, lane) == snapshot


def test_snapshot_accepts_empty_planner_output(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    knobs = _slow_lane.Knobs(2, 5, 30, 600)
    plan = _slow_lane._plan_lane([], knobs, _slow_lane.Budget(knobs.budget_s))
    assert plan.shards == ((),)
    assert plan.file_count == 0
    assert plan.where == ()
    snapshot = replace(record(), plan=plan, config=knobs)
    assert (
        _lane_snapshot._decode(_lane_snapshot._encode(snapshot), snapshot.request_id, snapshot.lane)
        == snapshot
    )


def test_snapshot_rejects_corrupted_planner_coverage(tmp_path, monkeypatch):
    import json

    from flyte_agent_factory import _lane_shards

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_long.py").write_text("def test_example(): pass\n")
    (tests / "test_short.py").write_text("def test_example(): pass\n")
    (tests / "lane_durations.json").write_text(
        json.dumps({"slow": {"tests/test_long.py": 2000, "tests/test_short.py": 50}})
    )
    knobs = _slow_lane.Knobs(2, 1, 30, 600)
    plan = _slow_lane._plan_lane([], knobs, _slow_lane.Budget(knobs.budget_s))
    units = plan.shards[0]
    parts = [unit for unit in units if "#" in unit]
    assert len(parts) > 1
    snapshot = replace(record(), plan=plan, config=knobs)
    for corrupted in (
        tuple(unit for unit in units if unit != parts[0]),
        (*units, parts[0]),
        tuple(unit for unit in units if unit != "tests/test_short.py"),
        (*units, "tests/test_long.py"),
    ):
        shards = (corrupted,)
        bad = plan._replace(
            shards=shards, selections=tuple(map(tuple, _lane_shards.build_shard_args(shards)))
        )
        with pytest.raises(ValueError, match="coverage or selection"):
            replace(snapshot, plan=bad)


def test_original_pytest_args_are_frozen_across_restart(tmp_path):
    store = make_store(tmp_path)
    fast = replace(
        record(),
        lane="not slow",
        plan=record().plan._replace(lane="not slow"),
        pytest_args=("-q", "-m", "not slow", "tests/a.py::test_one"),
    )
    _lane_snapshot.create(store, fast)
    reopened = _lane_snapshot.open_snapshot(store, fast.request_id, fast.lane)
    assert reopened.pytest_args == fast.pytest_args
    assert "slow" not in reopened.pytest_args
    with pytest.raises(_lane_snapshot.SnapshotError):
        _lane_snapshot.create(store, replace(fast, pytest_args=("-m", "slow")))


def test_missing_snapshot_is_distinct_from_corruption(tmp_path):
    store = make_store(tmp_path)
    expected = record()
    with pytest.raises(_lane_snapshot.SnapshotMissing):
        _lane_snapshot.open_snapshot(store, expected.request_id, expected.lane)
    store.write(
        {_lane_snapshot._build_snapshot_key(expected.request_id, expected.lane): b"{broken"}, "corrupt"
    )
    with pytest.raises(_lane_snapshot.SnapshotError) as exc:
        _lane_snapshot.open_snapshot(store, expected.request_id, expected.lane)
    assert not isinstance(exc.value, _lane_snapshot.SnapshotMissing)
