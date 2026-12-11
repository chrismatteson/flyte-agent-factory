from __future__ import annotations

from flyte_agent_factory import _slow_lane


def test_shard_plan_is_immutable_and_keeps_original_selections(tmp_path, monkeypatch):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_a.py").write_text("def test_a(): pass\n")
    (tests / "test_b.py").write_text("def test_b(): pass\n")
    monkeypatch.chdir(tmp_path)
    knobs = _slow_lane.Knobs(cpus=1, max_shards=2, target_s=30, budget_s=1100)
    plan = _slow_lane._plan_lane([], knobs, _slow_lane.Budget(knobs.budget_s))
    assert isinstance(plan.shards, tuple)
    assert all(isinstance(shard, tuple) for shard in plan.shards)
    assert {item for shard in plan.shards for item in shard} == {"tests/test_a.py", "tests/test_b.py"}
    assert plan.where == ("tests",)
    assert len(plan.selections) == len(plan.shards) == len(plan.expected_seconds)


def test_empty_tree_and_explicit_selection_preserve_pytest_defaults(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    knobs = _slow_lane.Knobs(cpus=1, max_shards=2, target_s=30, budget_s=1100)
    plan = _slow_lane._plan_lane([], knobs, _slow_lane.Budget(knobs.budget_s))
    assert plan.shards == ((),)
    assert plan.where == ()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text("def test_a(): pass\n")
    plan = _slow_lane._plan_lane(["tests/test_a.py"], knobs, _slow_lane.Budget(knobs.budget_s))
    assert plan.where == ()
