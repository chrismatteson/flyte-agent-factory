import os
import subprocess
import sys
from pathlib import Path

import pytest

from flyte_agent_factory import _lane_snapshot, _slow_lane
from tests.state_git import make_remote, make_store


@pytest.mark.parametrize("command", [False, True])
def test_module_entrypoint_submits_remote_lane(tmp_path, command):
    remote = make_remote(tmp_path)
    (tmp_path / "sitecustomize.py").write_text(
        """
from pathlib import Path
from types import SimpleNamespace
from flyte_agent_factory import _lane_controller, _lane_launcher, _lane_remote, _lane_report
from flyte_agent_factory import _slow_lane, child

child.attach = lambda root: None
_lane_launcher.get_init_config = lambda: SimpleNamespace(project="project", domain="domain", org="org")
async def upload(root):
    return SimpleNamespace(path="s3://bucket/tree"), SimpleNamespace(path="s3://bucket/history")
_slow_lane._upload_lane = upload

class Backend:
    def __init__(self):
        self.sent = False
    async def lookup(self, name):
        state = _lane_remote.State.SUCCEEDED if self.sent else _lane_remote.State.NEVER_CREATED
        return _lane_remote.Observation(state)
    async def submit(self, name):
        self.sent = True
        Path("submitted").write_text(name)
    async def read_outputs(self, name):
        return {"code": 0}
    async def abort(self, name):
        raise AssertionError("unexpected abort")

async def read_outputs(values):
    return values["code"], "", ""
_lane_report.read_outputs = read_outputs
original = _lane_controller.Controller
class Controller(original):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, factory=lambda binding: Backend(), delay=0.01, **kwargs)
_lane_controller.Controller = Controller
"""
    )
    project = Path(__file__).resolve().parents[1]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(tmp_path), str(project / "src"), str(project)]),
        "AGENT_FACTORY_SLOW_LANE": "child",
        "AGENT_FACTORY_STATE_REMOTE": str(remote),
        "AGENT_FACTORY_STATE_BRANCH": "factory-state/test-dev",
        "AGENT_FACTORY_BASE": str(tmp_path / "state"),
        "AGENT_FACTORY_LANE_REQUEST_ID": "cli-test",
        "AGENT_FACTORY_LANE_HEAD": "a" * 40,
        "FLYTE_INTERNAL_IMAGE": "example/image@sha256:" + "a" * 64,
        "AGENT_FACTORY_LANE_CPUS": "3",
        "AGENT_FACTORY_LANE_MAX_SHARDS": "2",
        "AGENT_FACTORY_LANE_TARGET_S": "45",
        "AGENT_FACTORY_LANE_BUDGET_S": "1300",
    }
    args = ["--", "example-command"] if command else ["-m", "slow"]
    result = subprocess.run(
        [sys.executable, "-m", "flyte_agent_factory._slow_lane", *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "submitted").read_text().startswith("lane-")
    store = make_store(tmp_path, remote=remote, name="reader")
    snapshot = _lane_snapshot.open_snapshot(store, "cli-test", "command" if command else "slow")
    assert snapshot.config == _slow_lane.Knobs(3, 2, 45, 1300)
