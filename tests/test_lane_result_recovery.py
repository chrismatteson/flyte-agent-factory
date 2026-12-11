"""Recovery of a launcher result without starting another remote action."""

import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from flyte_agent_factory import (
    _capacity,
    _gate_base,
    _gate_tests,
    _lane_controller,
    _lane_dynamic_remote,
    _lane_remote,
)
from tests.test_gate_speed import _child_lane_project
from tests.test_gate_speed import lane_processes as lane_processes
from tests.test_lane_launcher import launch
from tests.test_lane_launcher import service as service


def test_gate_retries_lost_completion_with_same_request(tmp_path, monkeypatch, lane_processes):
    fake = _gate_base._run
    calls: dict[str, list[str]] = {}

    def run(args, cwd, **kwargs):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            calls.setdefault(lane, []).append(kwargs["env"]["AGENT_FACTORY_LANE_REQUEST_ID"])
            if len(calls[lane]) == 1:
                return 1, "launcher disappeared"
        return fake(args, cwd, **kwargs)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="request")
    )
    assert result is not None and result.code == 0 and result.cases is not None
    assert calls == {"slow": ["request", "request"], "not slow": ["request", "request"]}


def test_gate_lost_completion_exhaustion_is_infrastructure(tmp_path, monkeypatch, lane_processes):
    fake = _gate_base._run
    calls = []

    def run(args, cwd, **kwargs):
        if "flyte_agent_factory._slow_lane" in args:
            calls.append(kwargs["env"]["AGENT_FACTORY_LANE_REQUEST_ID"])
            return 1, "launcher disappeared"
        return fake(args, cwd, **kwargs)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="request")
    )
    assert result is not None and result.code == 70 and result.uncertain and result.cases is None
    assert calls == ["request"] * 4


def test_missing_image_fails_even_with_local_opt_in(tmp_path, monkeypatch, lane_processes):
    """Without the opt-in, a run whose image could not be looked up fails closed and runs nothing here.

    The name predates the 2026-12-06 owner direction: with `AGENT_FACTORY_LANE_RUN_HERE=1` no child was
    launched, so the lane now runs here (`test_missing_image_runs_here_when_opted_in`).
    """
    monkeypatch.delenv("AGENT_FACTORY_LANE_RUN_HERE", raising=False)
    lane_processes.image_lookup = (1, "image lookup failed")
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="request")
    )
    # No image looked up means no launcher and no child: the base exit 75, not run here, and not uncertain.
    assert result is not None and result.code == 75 and not result.uncertain and result.cases is None
    assert "the run's image could not be looked up); not run here either" in result.output
    assert not lane_processes


def test_missing_image_runs_here_when_opted_in(tmp_path, monkeypatch, lane_processes):
    """No image means no child was launched: with the opt-in, the lane runs here and says so."""
    monkeypatch.setenv("AGENT_FACTORY_LANE_RUN_HERE", "1")
    lane_processes.image_lookup = (1, "image lookup failed")
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="request")
    )
    assert result is not None and result.code == 0 and not result.uncertain and result.cases is not None
    assert "image could not be looked up): ran here" in result.output
    # Both lanes ran as local pytest, not through a launcher.
    assert lane_processes and all(proc["args"][1:3] == ["-m", "pytest"] for proc in lane_processes)


def test_completed_remote_is_reattached_after_result_loss(service, tmp_path):
    assert launch(tmp_path)[0] == 0
    name = service.sent[0]
    (tmp_path / "result.json").unlink()
    (tmp_path / "junit.xml").unlink()
    code, record = launch(tmp_path)
    assert code == 0 and record["completed"]
    assert service.sent == [name] and len(service.uploads) == 1
    assert 'testcase name="a"' in (tmp_path / "junit.xml").read_text()


def test_running_remote_is_reattached_after_result_loss(service, tmp_path, monkeypatch):
    service.observations = [_lane_remote.Observation(_lane_remote.State.UNKNOWN)]

    def expire_after_submission():
        if service.sent:
            monkeypatch.setattr(_lane_controller, "time", SimpleNamespace(time=lambda: 10**12))

    service.after_lookup = expire_after_submission
    assert launch(tmp_path)[0] == 70
    name = service.sent[0]
    (tmp_path / "result.json").unlink()
    monkeypatch.setattr(_lane_controller, "time", time)
    service.states[name] = _lane_remote.Observation(_lane_remote.State.RUNNING)
    seen = []

    def finish_after_running():
        seen.append(service.states[name].state)
        if len(seen) == 2:
            service.states[name] = _lane_remote.Observation(_lane_remote.State.SUCCEEDED)

    service.after_lookup = finish_after_running
    code, record = launch(tmp_path)
    assert code == 0 and record["completed"]
    assert _lane_remote.State.RUNNING in seen
    assert service.sent == [name] and len(service.uploads) == 1


def _run_imageless_launcher(tmp_path):
    launcher = _gate_tests.write_lane_launcher(tmp_path)
    marker = tmp_path / "ran-locally"
    command = [str(launcher), "--junit", str(tmp_path / "fast.xml"), "--"]
    command += [sys.executable, "-c", f"open({str(marker)!r}, 'w')"]
    return subprocess.run(command, capture_output=True, text=True, check=False), marker


def test_launcher_without_image_fails_in_run_even_with_local_opt_in(tmp_path, monkeypatch):
    """Without the opt-in, an imageless launcher in a run runs nothing here (75, a 70 record).

    The name predates the 2026-12-06 owner direction: with `AGENT_FACTORY_LANE_RUN_HERE=1` it offers no
    child, so it runs the lane here (`test_launcher_without_image_in_a_run_runs_here_when_opted_in`).
    """
    monkeypatch.setenv("FLYTE_INTERNAL_EXECUTION_ID", "run-under-test")
    monkeypatch.delenv("AGENT_FACTORY_LANE_RUN_HERE", raising=False)
    result, local_marker = _run_imageless_launcher(tmp_path)
    assert result.returncode == 75
    assert "image could not be looked up" in result.stderr
    record = json.loads((tmp_path / "fast.xml.result").read_text())
    assert record["completed"] is False and record["outcome"] == "infrastructure" and record["code"] == 70
    assert "infrastructure" in _capacity.label_infrastructure_failures(tmp_path)
    assert not local_marker.exists()


def test_launcher_without_image_in_a_run_runs_here_when_opted_in(tmp_path, monkeypatch):
    """With `AGENT_FACTORY_LANE_RUN_HERE=1`, an imageless launcher in a run starts no child: it runs here."""
    monkeypatch.setenv("FLYTE_INTERNAL_EXECUTION_ID", "run-under-test")
    monkeypatch.setenv("AGENT_FACTORY_LANE_RUN_HERE", "1")
    result, local_marker = _run_imageless_launcher(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "image could not be looked up" in result.stderr
    assert local_marker.exists()


def test_never_created_remote_is_relaunched(service, tmp_path, monkeypatch):
    attempts = []

    class Backend(_lane_dynamic_remote.DynamicLaneBackend):
        async def submit(self, name):
            attempts.append(name)
            if len(attempts) == 1:
                raise OSError("create failed before submission")
            await super().submit(name)

        async def lookup(self, name):
            if name not in service.states:
                return _lane_remote.Observation(_lane_remote.State.NEVER_CREATED)
            return await super().lookup(name)

    monkeypatch.setattr(_lane_dynamic_remote, "DynamicLaneBackend", Backend)
    code, record = launch(tmp_path)
    assert code == 0 and record["completed"]
    assert len(attempts) == 2 and attempts[0] == attempts[1] == service.sent[0]


def test_gate_retries_infrastructure_completion_with_same_request(tmp_path, monkeypatch, lane_processes):
    fake = _gate_base._run
    calls: dict[str, int] = {}

    def run(args, cwd, **kwargs):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            calls[lane] = calls.get(lane, 0) + 1
            if calls[lane] == 1:
                Path(args[args.index("--result") + 1]).write_text(
                    '{"completed": false, "outcome": "infrastructure", "code": 70}'
                )
                return 70, "temporary infrastructure error"
        return fake(args, cwd, **kwargs)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="request")
    )
    assert result is not None and result.code == 0 and result.cases is not None
    assert calls == {"slow": 2, "not slow": 2}


def test_never_created_exhaustion_runs_cleanup(service, tmp_path, monkeypatch):
    attempts = []
    lookups = []

    class Backend(_lane_dynamic_remote.DynamicLaneBackend):
        async def submit(self, name):
            attempts.append(name)
            raise OSError("create unavailable")

        async def lookup(self, name):
            lookups.append(name)
            return _lane_remote.Observation(_lane_remote.State.NEVER_CREATED)

    monkeypatch.setattr(_lane_dynamic_remote, "DynamicLaneBackend", Backend)
    code, record = launch(tmp_path)
    assert code == 70 and record["outcome"] == "infrastructure"
    assert len(attempts) == 2 and len(set(attempts)) == 1
    assert len(lookups) >= 3 and set(lookups) == set(attempts)
    assert not service.sent
