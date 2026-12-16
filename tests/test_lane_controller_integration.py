import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import pytest
from connectrpc.code import Code
from connectrpc.errors import ConnectError
from flyte._initialize import _InitConfig
from flyteidl2.common import identifier_pb2, phase_pb2  # type: ignore[import-untyped]
from flyteidl2.dataproxy import dataproxy_service_pb2  # type: ignore[import-untyped]
from flyteidl2.workflow import run_definition_pb2, run_service_pb2  # type: ignore[import-untyped]

from flyte_agent_factory import _lane_controller, _lane_dynamic_remote, _lane_remote, _lane_snapshot
from flyte_agent_factory._slow_lane import Knobs, LanePlan
from tests.state_git import make_store


class RemoteAPI:
    def __init__(self):
        self.endpoint = "offline"
        self.dataproxy_service = self
        self.run_service = self
        self.uploads = []
        self.runs = {}
        self.creates = []
        self.lose_response = False
        self.abort_terminal = False
        self.aborts = []

    async def upload_inputs(self, request):
        self.uploads.append(request)
        return dataproxy_service_pb2.UploadInputsResponse()

    async def create_run(self, request):
        self.creates.append(request)
        self.runs[request.run_id.name] = {
            "request": request,
            "inputs": self.uploads[-1].inputs,
            "phase": phase_pb2.ACTION_PHASE_RUNNING,
        }
        if self.lose_response:
            raise OSError("create response lost")
        return run_service_pb2.CreateRunResponse(
            run=run_definition_pb2.Run(
                action=run_definition_pb2.Action(
                    id=identifier_pb2.ActionIdentifier(run=request.run_id, name="a0")
                )
            )
        )

    async def get_run_details(self, request):
        entry = self.runs.get(request.run_id.name)
        if entry is None:
            raise ConnectError(Code.NOT_FOUND, "missing")
        task = entry["request"].task_spec.task_template
        action = run_definition_pb2.ActionDetails(
            id=identifier_pb2.ActionIdentifier(run=request.run_id, name="a0"),
            metadata=run_definition_pb2.ActionMetadata(),
        )
        for field in ("org", "project", "domain", "name", "version"):
            setattr(action.metadata.task.id, field, getattr(task.id, field))
        action.status.phase = entry["phase"]
        action.task.CopyFrom(entry["request"].task_spec)
        return run_service_pb2.GetRunDetailsResponse(details=run_definition_pb2.RunDetails(action=action))

    async def get_action_details(self, request):
        # The root action's own details, which the lookup reads for the error a run's details may omit.
        request = run_service_pb2.GetRunDetailsRequest(run_id=request.action_id.run)
        response = await self.get_run_details(request)
        return run_service_pb2.GetActionDetailsResponse(details=response.details.action)

    async def get_action_data(self, request):
        entry = self.runs[request.action_id.run.name]
        return dataproxy_service_pb2.GetActionDataResponse(
            inputs=entry["inputs"], outputs=entry.get("outputs")
        )

    async def abort_run(self, request):
        self.aborts.append(request)
        if self.abort_terminal:
            self.runs[request.run_id.name]["phase"] = phase_pb2.ACTION_PHASE_ABORTED


@pytest.fixture
def api(monkeypatch, tmp_path):
    from pathlib import Path

    import flyte._code_bundle
    import flyte._initialize as initialize
    import flyte.remote
    from flyte.models import CodeBundle

    async def upload(path):
        return "digest", "s3://bucket/code.tar.gz"

    # What the bundle upload above would have produced, without building it: the real build walks every module
    # the test process loaded and tars them (seconds alone, tens of seconds in a loaded worker), and it is the
    # SDK's work, not the controller's that these tests check.
    async def bundle(*_args, **_kwargs):
        return CodeBundle(computed_version="digest", tgz="s3://bucket/code.tar.gz")

    monkeypatch.setattr(flyte.remote, "upload_file", SimpleNamespace(aio=upload))
    monkeypatch.setattr(flyte._code_bundle, "build_code_bundle", bundle)

    client = RemoteAPI()
    monkeypatch.setattr(
        initialize,
        "_init_config",
        _InitConfig(
            root_dir=Path.cwd(), org="org", project="project", domain="domain", client=cast(Any, client)
        ),
    )
    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "example/image@sha256:" + "a" * 64)
    monkeypatch.delenv("AGENT_FACTORY_PROFILE_TOML", raising=False)
    return client


def setup(tmp_path, lane):
    import os

    from flyte_agent_factory._lane_shards import build_shard_args
    from flyte_agent_factory._resources import PROFILE_TOML_ENV

    shards = (("tests/test_a.py",), ("tests/test_b.py",))
    plan = LanePlan(shards, tuple(map(tuple, build_shard_args(shards))), (1.0, 1.0), ("tests",), lane, 2, 2.0)
    snap = _lane_snapshot.LaunchSnapshot(
        "gate",
        "a" * 40,
        lane,
        plan,
        # Wall-clock budget for the fake backend and git-backed journal, not an asserted bound: a loaded
        # checks run (the whole suite in one pod) can make each journal operation several times slower.
        time.time() + 900,
        Knobs(1, 1, 1, 900),
        "s3://bucket/tree",
        "s3://bucket/history",
        ("-m", "slow" if lane == "slow" else "not slow", "-q"),
    )
    binding = _lane_dynamic_remote.LaneBinding(
        "project",
        "domain",
        2,
        True,
        60,
        os.environ["FLYTE_INTERNAL_IMAGE"],
        os.environ.get(PROFILE_TOML_ENV, ""),
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
        org="org",
    ).capture_definition()
    return snap, binding


@pytest.mark.parametrize("lane", ["fast", "slow"])
def test_adapter_admission_and_outputs(tmp_path, api, lane):
    store = make_store(tmp_path)
    snap, binding = setup(tmp_path, lane)
    run = _lane_controller.Controller(store, snap, binding, "owner", 1, delay=0.01)

    async def exercise():
        task = asyncio.create_task(run.run())
        while len(api.creates) < 1 and not task.done():
            await asyncio.sleep(0.01)
        if task.done():
            await task
        await asyncio.sleep(0.1)
        assert len(api.creates) == 1
        for index in range(2):
            while len(api.creates) <= index and not task.done():
                await asyncio.sleep(0.01)
            if task.done():
                await task
            request = api.creates[index]
            entry = api.runs[request.run_id.name]
            entry["phase"] = phase_pb2.ACTION_PHASE_SUCCEEDED
            from flyte._internal.runtime.convert import convert_from_native_to_outputs
            from flyte.io import File

            values = (
                "0",
                File.from_existing_remote("s3://bucket/tail"),
                File.from_existing_remote("s3://bucket/junit"),
            )
            entry["outputs"] = (
                await convert_from_native_to_outputs(
                    values, _lane_dynamic_remote._make_task(binding).native_interface
                )
            ).proto_outputs
        result = await task
        assert [item["o0"] for item in result] == ["0", "0"]
        assert all(
            {item["o1"].path, item["o2"].path} == {"s3://bucket/tail", "s3://bucket/junit"} for item in result
        )

    asyncio.run(asyncio.wait_for(exercise(), 600))

    from flyte._internal.runtime.convert import Inputs, convert_from_inputs_to_native

    from flyte_agent_factory._lane_recovery import build_attempt_id, build_run_name

    async def check_inputs():
        for request in api.creates:
            index = next(
                i
                for i in range(2)
                if request.run_id.name
                == build_run_name(build_attempt_id(snap.request_id, snap.head, lane, i, 1))
            )
            item = run._build_binding(index)
            assert request.run_id.name.startswith("lane-") and len(request.run_id.name) <= 30
            assert request.task_spec.task_template.id.version == item.compute_version(request.run_id.name)
            assert await cast(_lane_dynamic_remote.DynamicLaneBackend, run.factory(item)).claims.read(
                request.run_id.name
            ) == item.serialize(request.run_id.name)
            values = await convert_from_inputs_to_native(
                _lane_dynamic_remote._make_task(item).native_interface,
                Inputs(api.runs[request.run_id.name]["inputs"]),
            )
            assert values["tree"].path == snap.tree_uri
            assert values["history"].path == snap.history_uri
            assert json.loads(values["pytest_args"]) == [
                *snap.plan.where,
                *snap.plan.selections[index],
                *snap.pytest_args,
            ]
            assert values["mode"] == "pytest"

    asyncio.run(check_inputs())


def test_lost_create_response_restart_and_terminal_cleanup(tmp_path, api):
    store = make_store(tmp_path)
    snap, binding = setup(tmp_path, "fast")
    snap = replace(
        snap,
        plan=LanePlan((snap.plan.shards[0],), ((),), (1.0,), ("tests",), "fast", 1, 1.0),
    )
    run = _lane_controller.Controller(store, snap, binding, "owner", 1, delay=0.01, attempts=1)
    api.lose_response = True

    async def exercise():
        task = asyncio.create_task(run.run())
        while not api.creates and not task.done():
            await asyncio.sleep(0.01)
        if task.done():
            await task
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(api.creates) == 1
        assert len(api.aborts) == 1
        attempt = run.journal.read().attempts[0]
        assert attempt.charged is None
        assert not run.admission.acquire(
            snap.request_id, snap.head, "slow", 0, 1, "other", replace(attempt.remote, name="other")
        )
        reopened = _lane_controller.Controller(
            store, snap, binding, "owner", 1, delay=0.01, attempts=1, recover=True
        )
        recovered = asyncio.create_task(reopened.run())
        await asyncio.sleep(0.2)
        assert not recovered.done()
        assert len(api.creates) == 1
        api.runs[api.creates[0].run_id.name]["phase"] = phase_pb2.ACTION_PHASE_FAILED
        with pytest.raises(_lane_remote.RetryLater) as error:
            await recovered
        assert error.value.cleanup_confirmed
        assert reopened.admission.acquire(
            snap.request_id, snap.head, "slow", 0, 1, "other", replace(attempt.remote, name="other")
        )

    asyncio.run(asyncio.wait_for(exercise(), 600))


@pytest.mark.parametrize("terminal", [True, False])
def test_adapter_queue_abort_lost_reply_requires_terminal(tmp_path, api, monkeypatch, terminal):
    from datetime import timedelta

    from flyte_agent_factory import _lane_permit

    monkeypatch.setattr(_lane_permit, "QUEUE_BOUND", timedelta(seconds=0.05))
    snap, binding = setup(tmp_path, "fast")
    snap = replace(snap, plan=LanePlan((snap.plan.shards[0],), ((),), (1.0,), ("tests",), "fast", 1, 1.0))
    store = make_store(tmp_path)
    run = _lane_controller.Controller(store, snap, binding, "owner", 1, delay=0.01, attempts=1)
    create = api.create_run

    async def queued_create(request):
        response = await create(request)
        api.runs[request.run_id.name]["phase"] = phase_pb2.ACTION_PHASE_WAITING_FOR_RESOURCES
        return response

    async def lost_abort(request):
        api.aborts.append(request)
        if terminal:
            api.runs[request.run_id.name]["phase"] = phase_pb2.ACTION_PHASE_ABORTED
        raise OSError("abort reply lost")

    monkeypatch.setattr(api, "create_run", queued_create)
    monkeypatch.setattr(api, "abort_run", lost_abort)
    with pytest.raises(_lane_remote.RetryLater) as error:
        asyncio.run(asyncio.wait_for(run.run(), 30))
    assert len(api.creates) == len(api.aborts) == 1
    assert error.value.cleanup_confirmed is terminal
    attempt = run.journal.read().attempts[0]
    assert (attempt.charged is not None) is terminal
    assert (
        run.admission.acquire(
            snap.request_id, snap.head, "slow", 0, 1, "other", replace(attempt.remote, name="other")
        )
        is terminal
    )
    if terminal:
        assert "no capacity" in str(error.value)
        assert "CPU" in str(error.value) and "memory" in str(error.value)
        assert "history unknown" in str(error.value)
    else:
        assert "unconfirmed" in str(error.value)


def test_slow_queue_lookups_still_reach_the_queue_bound(tmp_path, api, monkeypatch):
    """Lookups slower than the continuity window (a busy journal) must not keep restarting the queue bound."""
    import time as real_time
    from datetime import timedelta
    from types import SimpleNamespace

    from flyte_agent_factory import _lane_permit

    monkeypatch.setattr(_lane_permit, "QUEUE_BOUND", timedelta(seconds=60))
    clock = [0.0]

    def slow_lookups():
        clock[0] += 25.0  # every lookup is 25 s after the last, beyond the 10 s continuity window
        return clock[0]

    monkeypatch.setattr(
        _lane_controller, "time", SimpleNamespace(time=real_time.time, monotonic=slow_lookups)
    )
    snap, binding = setup(tmp_path, "fast")
    snap = replace(snap, plan=LanePlan((snap.plan.shards[0],), ((),), (1.0,), ("tests",), "fast", 1, 1.0))
    run = _lane_controller.Controller(make_store(tmp_path), snap, binding, "owner", 1, delay=0.01, attempts=1)
    create = api.create_run

    async def queued_create(request):
        response = await create(request)
        api.runs[request.run_id.name]["phase"] = phase_pb2.ACTION_PHASE_WAITING_FOR_RESOURCES
        return response

    monkeypatch.setattr(api, "create_run", queued_create)
    api.abort_terminal = True
    with pytest.raises(_lane_remote.RetryLater) as error:
        asyncio.run(asyncio.wait_for(run.run(), 30))
    assert len(api.creates) == len(api.aborts) == 1
    assert "no capacity" in str(error.value)
    assert "CPU" in str(error.value) and "memory" in str(error.value)


@pytest.mark.parametrize("terminal", [True, False])
def test_sigterm_cleans_up_production_controller(tmp_path, api, monkeypatch, request, terminal):
    import os
    import signal
    import subprocess
    import sys

    if not os.environ.get("LANE_CONTROLLER_SIGTERM_TEST"):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-n",
                "0",
                request.node.nodeid,
            ],
            env={**os.environ, "LANE_CONTROLLER_SIGTERM_TEST": "1"},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return

    from flyte_agent_factory import _slow_lane

    snap, binding = setup(tmp_path, "fast")
    snap = replace(snap, plan=LanePlan((snap.plan.shards[0],), ((),), (1.0,), ("tests",), "fast", 1, 1.0))
    run = _lane_controller.Controller(make_store(tmp_path), snap, binding, "owner", 1, delay=0.01)
    api.abort_terminal = terminal
    create = api.create_run

    async def signal_after_create(request):
        response = await create(request)
        asyncio.get_running_loop().call_later(0.05, os.kill, os.getpid(), signal.SIGTERM)
        return response

    async def lane(*args):
        await run.run()
        return 0

    monkeypatch.setattr(api, "create_run", signal_after_create)
    monkeypatch.setattr(_slow_lane, "_run_lane", lane)
    assert _slow_lane._run_remote(None, []) == 128 + signal.SIGTERM
    assert len(api.creates) == len(api.aborts) == 1
    attempt = run.journal.read().attempts[0]
    assert (attempt.charged == 1) is terminal
    assert (
        run.admission.acquire(
            snap.request_id, snap.head, "slow", 0, 1, "other", replace(attempt.remote, name="other")
        )
        is terminal
    )
