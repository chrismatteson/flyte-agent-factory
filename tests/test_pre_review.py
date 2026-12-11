"""The pre-review steps (`_pre_review`) carry the capacity outcome of `checks.sh` as the inline block did."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest

from flyte_agent_factory import (
    _capacity,
    _gate_base,
    _gate_tests,
    _gates,
    _lane_shards,
    _load_clock,
    _pre_review,
    _session_config,
    _supervise_support,
    _timeline,
)


def _check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str, left: dict[str, Any]
) -> _pre_review.PreReview:
    """Run `_pre_review.check` with a `checks.sh` that returned `problem` and left `left` on the timeline."""
    checks = tmp_path / _session_config._checks_rel(_session_config._project_name, _session_config._layout())
    checks.parent.mkdir(parents=True, exist_ok=True)
    checks.write_text("exit 1\n")
    timeline = _timeline._Timeline()

    async def run_declared_checks(
        workspace: Path, timeline_: Any, junit_dir: Path | None, *, request_id: str = ""
    ) -> str:
        timeline_.checks = left
        return problem

    monkeypatch.setattr(_supervise_support, "_run_declared_checks", run_declared_checks)
    monkeypatch.setattr(_session_config, "warm_vendored_cache", lambda: None)
    monkeypatch.setattr(_session_config, "_applicable_standards", lambda: {})
    monkeypatch.setattr(_gates, "run", lambda *args: "")
    checked = _pre_review.PreReview(_gate_tests.GateWork(junit_dir=tmp_path / "junit"))
    asyncio.run(_pre_review.check(checked, tmp_path, timeline, "DONE"))
    return checked


def test_checks_without_capacity_are_not_a_problem_and_the_reason_is_kept(tmp_path, monkeypatch):
    problem = _capacity.ChecksNoCapacity("`checks.sh` failed: no capacity", "slow lane: no room")

    checked = _check(tmp_path, monkeypatch, problem, {"timed_out": "the node was busy"})

    assert checked.problems == [] and not checked.check_failed
    assert checked.checks_capacity == "slow lane: no room"
    # Cut off while its lanes found no room: the gate's own run is not refused for it.
    assert checked.work.checks_timed_out == ""


def test_checks_that_timed_out_on_their_own_are_a_problem_and_are_not_rerun(tmp_path, monkeypatch):
    left = {"timed_out": "the checks themselves are slow", "load": "load 2.0", "image": "img"}

    checked = _check(tmp_path, monkeypatch, "`checks.sh` failed with exit code 124", left)

    assert checked.problems == ["`checks.sh` failed with exit code 124"] and checked.check_failed
    assert checked.checks_capacity == ""
    assert checked.work.checks_timed_out == "the checks themselves are slow"
    assert checked.work.checks_load == "load 2.0" and checked.work._image == "img"


@pytest.mark.parametrize(
    ("cpu_max", "quota", "workers"), [("250000 100000\n", 2.5, 3), ("max 100000\n", 4, 4)]
)
def test_the_load_clock_and_the_worker_count_read_one_quota(tmp_path, monkeypatch, cpu_max, quota, workers):
    (tmp_path / "cpu.max").write_text(cpu_max)
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: {0, 1, 2, 3}, raising=False)
    monkeypatch.setattr(_load_clock, "_CGROUP_CPU_MAX", tmp_path / "cpu.max")

    assert _load_clock.cpu_allowance() == _lane_shards.read_cpu_quota(tmp_path / "cpu.max") == quota
    assert _lane_shards.read_cpu_allowance(tmp_path / "cpu.max") == workers


def test_uncertain_checks_hold_review_without_a_project_failure(tmp_path, monkeypatch):
    problem = _capacity.ChecksUncertain("fast lane: child may still run")
    checked = _check(tmp_path, monkeypatch, problem, {})
    assert checked.problems == [] and not checked.check_failed
    assert checked.work.harness_faults == ["fast lane: child may still run"]


def test_uncertain_lane_records_preserve_real_failures(tmp_path):
    (tmp_path / "fast.xml.result").write_text(
        '{"completed": false, "outcome": "uncertain", "code": 76, "reason": "child may still run"}'
    )
    (tmp_path / "slow.xml.result").write_text('{"completed": true, "code": 0}')
    assert "fast lane" in _capacity.describe_uncertain_checks(tmp_path)
    assert "child may still run" in _capacity.describe_uncertain_checks(tmp_path)
    (tmp_path / "slow.xml.result").write_text('{"completed": true, "code": 1}')
    assert _capacity.describe_uncertain_checks(tmp_path) == ""


def test_gate_classifies_uncertain_run_without_hiding_other_failure():
    uncertain = _gate_tests.HeadRun(76, "child may still run", None, uncertain=True)
    assert (
        _gate_tests.judge_shared_run(uncertain, 76, classify_uncertain=True)
        is _gate_base.Status.HARNESS_FAULT
    )
    uncertain.confirmed_failure = True
    assert _gate_tests.judge_shared_run(uncertain, 76, classify_uncertain=True) is _gate_base.Status.FAIL


def test_request_identity_is_stable_across_restart_and_scoped_to_session_and_review():
    first = _pre_review.name_review_request("run-one", "a" * 40, "DONE: ready", 1)
    assert first == _pre_review.name_review_request("run-one", "a" * 40, "DONE: ready", 1)
    assert first != _pre_review.name_review_request("run-two", "a" * 40, "DONE: ready", 1)
    assert first != _pre_review.name_review_request("run-one", "b" * 40, "DONE: ready", 1)
    assert first != _pre_review.name_review_request("run-one", "a" * 40, "DONE: changed", 1)
    assert first != _pre_review.name_review_request("run-one", "a" * 40, "DONE: ready", 2)
    assert _pre_review.name_review_request("", "a" * 40, "DONE: ready", 1) == ""
    assert _pre_review.name_review_request("run-one", "", "DONE: ready", 1) == ""
