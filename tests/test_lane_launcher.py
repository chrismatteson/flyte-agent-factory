"""Production launcher with a durable store and a fake remote service."""

import json
import os
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from flyte_agent_factory import _lane_dynamic_remote, _lane_launcher, _lane_remote, _slow_lane, _state_store
from tests.state_git import make_store


@pytest.fixture
def service(tmp_path, monkeypatch):
    import flyte._initialize as initialize

    store = make_store(tmp_path / "state")
    monkeypatch.setattr(_state_store, "_configured", store)
    monkeypatch.setattr(
        initialize, "get_init_config", lambda: SimpleNamespace(org="org", project="project", domain="domain")
    )
    # The launcher may have captured the original function before this fixture ran.
    monkeypatch.setattr(_lane_launcher, "get_init_config", initialize.get_init_config)
    monkeypatch.setenv("AGENT_FACTORY_LANE_REQUEST_ID", "request")
    monkeypatch.setenv("AGENT_FACTORY_LANE_HEAD", "a" * 40)
    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "example/image@sha256:" + "b" * 64)
    monkeypatch.setenv("AGENT_FACTORY_LANE_CONCURRENCY", "1")
    monkeypatch.setenv("AGENT_FACTORY_LANE_BUDGET_S", "1100")
    monkeypatch.delenv("AGENT_FACTORY_PROFILE_TOML", raising=False)
    project = tmp_path / "project"
    (project / "tests").mkdir(parents=True)
    (project / "tests/test_a.py").write_text("def test_a(): pass\n")
    monkeypatch.chdir(project)
    api = SimpleNamespace(
        store=store,
        uploads=[],
        sent=[],
        states={},
        bindings=[],
        codes=[0],
        lost=False,
        observations=[],
        after_lookup=None,
        download_error=False,
        abort_result=None,
        abort_lost=False,
    )

    async def upload(root):
        api.uploads.append(root)
        return SimpleNamespace(path="s3://bucket/tree"), SimpleNamespace(path="s3://bucket/history")

    monkeypatch.setattr(_slow_lane, "_upload_lane", upload)

    class Artifact:
        def __init__(self, body):
            self.body = body

        async def download(self, path):
            if api.download_error:
                raise OSError("download unavailable")
            Path(path).write_text(self.body)

    class Backend:
        def __init__(self, binding, claims):
            self.binding = binding

        async def submit(self, name):
            api.sent.append(name)
            api.bindings.append(self.binding)
            index = len(api.sent) - 1
            api.states[name] = (
                api.observations[min(index, len(api.observations) - 1)]
                if api.observations
                else _lane_remote.Observation(_lane_remote.State.SUCCEEDED)
            )
            if api.lost:
                raise OSError("lost create response")

        async def lookup(self, name):
            if api.after_lookup:
                api.after_lookup()
            return api.states.get(name, _lane_remote.Observation(_lane_remote.State.UNKNOWN))

        async def read_outputs(self, name):
            index = api.sent.index(name)
            code = api.codes[min(index, len(api.codes) - 1)]
            return {
                "code": str(code),
                "tail": Artifact("pytest finished\n"),
                "junit": Artifact('<testsuites><testsuite><testcase name="a"/></testsuite></testsuites>'),
            }

        async def abort(self, name):
            api.states[name] = api.abort_result or _lane_remote.Observation(_lane_remote.State.ABORTED)
            if api.abort_lost:
                raise OSError("lost abort response")

    monkeypatch.setattr(_lane_dynamic_remote, "DynamicLaneBackend", Backend)
    return api


def launch(tmp_path, args=None):
    result = tmp_path / "result.json"
    code = _slow_lane._run_remote(tmp_path / "junit.xml", args or ["-m", "not slow"], result=result)
    return code, json.loads(result.read_text())


def test_service_uses_fake_namespace_when_launcher_was_already_imported(service, tmp_path):
    assert launch(tmp_path)[0] == 0
    assert (service.bindings[0].project, service.bindings[0].domain) == ("project", "domain")


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], ["-m", "slow", "tests"]),
        (["-k", "a"], ["-m", "slow", "tests", "-k", "a"]),
        (
            ["tests/test_a.py::test_a", "-m", "not slow", "-k", "a"],
            ["tests/test_a.py::test_a", "-m", "not slow", "-k", "a"],
        ),
        (["-m", "slow", "-m", "not slow"], ["tests", "-m", "slow", "-m", "not slow"]),
    ],
)
def test_launcher_preserves_marker_and_selection(service, tmp_path, args, expected):
    result = tmp_path / "result.json"
    assert _slow_lane._run_remote(None, args, result=result) == 0
    assert json.loads(service.bindings[0].pytest_args) == expected


def test_launcher_runtime_uses_scaled_deadline(service, tmp_path, monkeypatch):
    from flyte_agent_factory import _lane_snapshot

    monkeypatch.setenv("AGENT_FACTORY_LANE_BUDGET_S", "4000")
    started = time.time()
    assert launch(tmp_path)[0] == 0
    binding = service.bindings[0]
    snap = _lane_snapshot.open_snapshot(service.store, "request", "not slow")
    assert binding.runtime_seconds > 1800
    assert started + 120 + binding.runtime_seconds <= snap.deadline


def test_launcher_lost_create_response_and_restart_use_frozen_inputs(service, tmp_path, monkeypatch):
    service.lost = True
    service.codes = [1]
    code, record = launch(tmp_path, ["tests/test_a.py::test_a", "-m", "not slow", "-k", "a"])
    assert code == 1 and record["completed"]
    assert len(service.sent) == 1
    assert json.loads(service.bindings[0].pytest_args) == [
        "tests/test_a.py::test_a",
        "-m",
        "not slow",
        "-k",
        "a",
    ]
    Path("tests/test_b.py").write_text("def test_b(): pass\n")
    monkeypatch.setenv("AGENT_FACTORY_LANE_CPUS", "3")
    assert launch(tmp_path, ["tests/test_a.py::test_a", "-m", "not slow", "-k", "a"])[0] == 1
    assert len(service.sent) == len(service.uploads) == 1


def test_launcher_retries_setup_on_demand(service, tmp_path):
    service.codes = [_slow_lane.SETUP_FAILED, 0]
    assert launch(tmp_path)[0] == 0
    assert [b.interruptible for b in service.bindings] == [True, False]
    assert len(set(service.sent)) == 2
    assert launch(tmp_path)[0] == 0
    assert len(service.sent) == 2


def test_launcher_rejects_changed_selection(service, tmp_path):
    assert launch(tmp_path)[0] == 0
    code, record = launch(tmp_path, ["-m", "not slow", "-k", "other"])
    assert code not in range(6) and record["outcome"] == "infrastructure"
    assert len(service.sent) == len(service.uploads) == 1


@pytest.mark.parametrize("cap", ["abc", "1.5", "0", "-1", "١", " 2"])
def test_an_invalid_cap_is_a_configuration_error_and_nothing_is_submitted(
    service, tmp_path, monkeypatch, cap
):
    monkeypatch.setenv("AGENT_FACTORY_LANE_CONCURRENCY", cap)
    code, record = launch(tmp_path)
    assert code == _slow_lane.SETUP_UNAVAILABLE and code not in (0, 69, 70, 75, 76)
    assert (record["completed"], record["outcome"], record["code"]) == (False, "setup", code)
    assert "AGENT_FACTORY_LANE_CONCURRENCY" in record["reason"] and repr(cap) in record["reason"]
    assert "a whole number, 1 or more" in record["reason"]
    assert "infrastructure" not in record["reason"]
    assert service.sent == [] and service.uploads == []


def test_launcher_missing_identity_fails_closed(service, tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_FACTORY_LANE_REQUEST_ID")
    code, record = launch(tmp_path)
    assert code not in range(6) and record["outcome"] == "infrastructure"
    assert not service.sent and not service.uploads


@pytest.mark.parametrize("code", range(6))
def test_launcher_preserves_pytest_exit_when_report_download_fails(service, tmp_path, code):
    service.codes = [code]
    service.download_error = True
    exit_code, record = launch(tmp_path)
    assert exit_code == code
    assert record["completed"] and record["code"] == code
    assert len(service.sent) == 1


@pytest.mark.parametrize(
    ("failure", "expected", "outcome", "spots"),
    [
        (_lane_remote.Failure.QUEUE_TIMEOUT, 69, "capacity", [True, False]),
        (_lane_remote.Failure.RUNTIME_TIMEOUT, 1, "ran out", [True]),
        (_lane_remote.Failure.OOM, 1, "out of memory", [True]),
        (_lane_remote.Failure.INTERRUPTED, 0, None, [True, False]),
    ],
)
def test_launcher_classifies_only_terminal_remote_failures(
    service, tmp_path, failure, expected, outcome, spots
):
    service.observations = [_lane_remote.Observation(_lane_remote.State.FAILED, failure)]
    if failure == _lane_remote.Failure.INTERRUPTED:
        service.observations.append(_lane_remote.Observation(_lane_remote.State.SUCCEEDED))
    code, record = launch(tmp_path)
    assert code == expected
    assert record.get("outcome") == outcome
    assert [binding.interruptible for binding in service.bindings] == spots


def test_unresolved_create_retains_shared_cap_and_restart_reattaches(service, tmp_path, monkeypatch):
    from flyte_agent_factory import _lane_admission, _lane_controller, _lane_recovery

    service.observations = [_lane_remote.Observation(_lane_remote.State.UNKNOWN)]
    clock = time
    service.after_lookup = lambda: monkeypatch.setattr(
        _lane_controller, "time", SimpleNamespace(time=lambda: 10**12)
    )
    code, record = launch(tmp_path)
    assert code == 70 and record["outcome"] == "infrastructure"
    admission = _lane_admission.Admission(service.store, "request", 1, recover=True)
    remote = _lane_recovery.RemoteExecution(
        "other", "project", "domain", "s3://bucket/tree", "s3://bucket/history", (), "pytest", "image"
    )
    assert not admission.acquire("request", "a" * 40, "slow", 0, 1, "request", remote)
    assert len(service.sent) == 1
    service.after_lookup = None
    monkeypatch.setattr(_lane_controller, "time", clock)
    service.states[service.sent[0]] = _lane_remote.Observation(_lane_remote.State.SUCCEEDED)
    assert launch(tmp_path)[0] == 0
    assert len(service.sent) == len(service.uploads) == 1
    assert admission.acquire("request", "a" * 40, "slow", 0, 1, "request", remote)


def test_expired_snapshot_does_not_upload_or_submit_again(service, tmp_path, monkeypatch):
    from flyte_agent_factory import _lane_snapshot

    assert launch(tmp_path)[0] == 0
    snap = _lane_snapshot.open_snapshot(service.store, "request", "not slow")
    key = _lane_snapshot._build_snapshot_key("request", "not slow")
    service.store.write({key: _lane_snapshot._encode(replace(snap, deadline=1.0))}, "expire request")
    assert launch(tmp_path)[0] == 70
    assert len(service.sent) == len(service.uploads) == 1


@pytest.mark.parametrize("code", [0, 1, 127])
def test_command_uses_same_durable_protocol(service, tmp_path, code):
    service.codes = [code]
    result = tmp_path / "command.json"
    command = ["python", "-c", "print('hello')"]
    assert _slow_lane._run_remote(None, [], result=result, command=command) == code
    assert service.bindings[0].mode == "command"
    assert json.loads(service.bindings[0].pytest_args) == command
    assert _slow_lane._run_remote(None, [], result=result, command=command) == code
    assert len(service.sent) == 1


def test_retry_runtime_respects_original_absolute_deadline(service, tmp_path, monkeypatch):
    from flyte_agent_factory import _lane_controller, _lane_snapshot

    clock = time
    service.observations = [
        _lane_remote.Observation(_lane_remote.State.FAILED, _lane_remote.Failure.QUEUE_TIMEOUT),
        _lane_remote.Observation(_lane_remote.State.SUCCEEDED),
    ]
    service.after_lookup = lambda: monkeypatch.setattr(
        _lane_controller, "time", SimpleNamespace(time=lambda: clock.time() + 200)
    )
    assert launch(tmp_path)[0] == 0
    first, retry = service.bindings
    assert first.runtime_seconds > retry.runtime_seconds >= _slow_lane.MIN_RUNTIME_S
    snap = _lane_snapshot.open_snapshot(service.store, "request", "not slow")
    assert clock.time() + 200 + retry.runtime_seconds + 180 <= snap.deadline


def test_missing_recovery_binding_does_not_start_a_new_request(service, tmp_path):
    from flyte_agent_factory import _lane_snapshot

    assert launch(tmp_path)[0] == 0
    key = _lane_snapshot._build_snapshot_key("request", "not slow").replace(
        "lane-snapshots/", "lane-bindings/"
    )
    service.store.write({key: None}, "lose binding")
    code, record = launch(tmp_path)
    assert code == 70 and record["outcome"] == "infrastructure"
    assert len(service.sent) == len(service.uploads) == 1


def test_missing_image_is_rejected_before_upload(service, tmp_path, monkeypatch):
    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "")
    code, record = launch(tmp_path)
    assert code == 78 and record["outcome"] == "setup"
    assert "FLYTE_INTERNAL_IMAGE" in record["reason"]
    assert not service.sent and not service.uploads


def test_mutable_image_is_rejected_before_upload(service, tmp_path, monkeypatch):
    """Owner direction 001 reversed this: a mutable tag is no longer refused but launched exactly as given.

    The name is kept from the test this updates, so its history stays one test; only an empty image is refused
    now (test_missing_image_is_rejected_before_upload).
    """
    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "example/image:latest")
    code, record = launch(tmp_path)
    assert code == 0 and record["completed"]
    assert service.uploads and service.sent
    assert [b.image for b in service.bindings] == ["example/image:latest"] * len(service.bindings)


def test_tag_only_image_launches_as_given(service, tmp_path, monkeypatch):
    image = "docker.io/someone/agent-factory:14501fd2d536707a19b30a49ea6a7299"
    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", image)
    code, record = launch(tmp_path)
    assert code == 0 and record["completed"]
    assert service.sent and [b.image for b in service.bindings] == [image] * len(service.bindings)


def test_digest_pinned_image_passes_through_unchanged(service, tmp_path, monkeypatch):
    image = "docker.io/someone/agent-factory@sha256:" + "c" * 64
    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", image)
    code, record = launch(tmp_path)
    assert code == 0 and record["completed"]
    assert service.sent and [b.image for b in service.bindings] == [image] * len(service.bindings)


def test_infrastructure_record_is_a_retryable_checks_outcome(tmp_path):
    from flyte_agent_factory import _capacity

    (tmp_path / "fast.xml.result").write_text(
        json.dumps({"completed": False, "outcome": "infrastructure", "code": 70, "reason": "unknown run"})
    )
    assert "unknown run" in _capacity.describe_uncertain_checks(tmp_path)
    assert "recover the same request" in _capacity.label_infrastructure_failures(tmp_path)


@pytest.mark.parametrize("problem", ["setup", "unreported"])
def test_exhausted_remote_retries_are_infrastructure(service, tmp_path, problem):
    if problem == "setup":
        service.codes = [_slow_lane.SETUP_FAILED]
    else:
        failure = _lane_remote.Failure.UNKNOWN
        service.observations = [_lane_remote.Observation(_lane_remote.State.FAILED, failure)]
    code, record = launch(tmp_path)
    assert code == 70 and record["outcome"] == "infrastructure"
    assert problem in record["reason"]
    assert len(service.sent) == 2 and len(set(service.sent)) == 2
    assert [b.interruptible for b in service.bindings] == [True, False]
    assert all(name in record["reason"] for name in service.sent)
    if problem == "setup":
        assert "pytest finished" in record["reason"]


def test_exhausted_unplaced_retries_are_capacity(service, tmp_path):
    """Never placed on spot or on-demand (server queue timeout): no child ran, so it is capacity (69)."""
    failure = _lane_remote.Failure.QUEUE_TIMEOUT
    service.observations = [_lane_remote.Observation(_lane_remote.State.FAILED, failure)]
    code, record = launch(tmp_path)
    assert len(service.sent) == 2 and len(set(service.sent)) == 2
    assert [b.interruptible for b in service.bindings] == [True, False]
    assert code == 69 and record["outcome"] == "capacity"
    assert record["reason"].startswith("no capacity: ") and "\n" not in record["reason"]
    assert "CPU" in record["reason"] and "memory" in record["reason"]


@pytest.mark.parametrize(
    "message", ["initialize lane", "acquire lane admission", "update lane recovery journal"]
)
@pytest.mark.parametrize("after", [False, True])
def test_restart_across_initialization_writes(service, tmp_path, monkeypatch, message, after):
    original = service.store.transact
    failed = False

    def interrupt(decide, description):
        nonlocal failed
        if description == message and not failed:
            failed = True
            if after:
                original(decide, description)
            raise OSError("injected interruption")
        return original(decide, description)

    monkeypatch.setattr(service.store, "transact", interrupt)
    assert launch(tmp_path)[0] == 70
    assert failed
    assert launch(tmp_path)[0] == 0
    assert len(service.sent) == 1


def test_lost_admission_response_retains_reservation_for_restart(service, tmp_path, monkeypatch):
    from flyte_agent_factory import _lane_recovery

    original = service.store.transact
    failed = False

    def interrupt(decide, description):
        nonlocal failed
        if description == "acquire lane admission" and not failed:
            failed = True
            original(decide, description)
            raise OSError("lost admission response")
        return original(decide, description)

    monkeypatch.setattr(service.store, "transact", interrupt)
    assert launch(tmp_path)[0] == 70
    key = "lane-recovery/" + _lane_recovery._hash_parts(["request", "not slow"]) + ".json"
    state = _lane_recovery._decode(service.store.read(key, fresh=True))
    assert state.attempts[0].charged is None
    assert state.attempts[0].submission_owner is None
    assert not service.sent
    assert launch(tmp_path)[0] == 0
    assert len(service.sent) == 1


def test_restart_recovers_legacy_permit_without_attempt(service, tmp_path, monkeypatch):
    from flyte_agent_factory import _lane_recovery

    original = service.store.transact
    failed = False

    def interrupt(decide, description):
        nonlocal failed
        if description == "acquire lane admission" and not failed:
            failed = True
            original(decide, description)
            raise OSError("injected interruption")
        return original(decide, description)

    monkeypatch.setattr(service.store, "transact", interrupt)
    assert launch(tmp_path)[0] == 70
    key = "lane-recovery/" + _lane_recovery._hash_parts(["request", "not slow"]) + ".json"
    state = _lane_recovery._decode(service.store.read(key, fresh=True))
    service.store.write({key: _lane_recovery._encode(replace(state, attempts=()))}, "simulate old crash")
    assert launch(tmp_path)[0] == 0
    assert len(service.sent) == 1


@pytest.mark.parametrize("lost", [False, True])
def test_observed_queue_bound_reports_capacity_after_confirmed_abort(service, tmp_path, monkeypatch, lost):
    from datetime import timedelta

    from flyte_agent_factory import _lane_permit

    monkeypatch.setattr(_lane_permit, "QUEUE_BOUND", timedelta(seconds=0.01))
    monkeypatch.setattr(_lane_permit, "ON_DEMAND_QUEUE_BOUND", timedelta(seconds=0.01))
    service.observations = [_lane_remote.Observation(_lane_remote.State.RUNNING, queued=True)]
    service.abort_lost = lost
    code, record = launch(tmp_path)
    assert code == 69 and record["outcome"] == "capacity"
    assert record["reason"].startswith("no capacity: ")
    assert "observed" in record["reason"] and "CPU" in record["reason"] and "memory" in record["reason"]
    # The client-side bound on spot goes on-demand before capacity is reported, as the server's does.
    assert [b.interruptible for b in service.bindings] == [True, False]


def test_queue_abort_race_with_success_reports_result(service, tmp_path, monkeypatch):
    from datetime import timedelta

    from flyte_agent_factory import _lane_permit

    monkeypatch.setattr(_lane_permit, "QUEUE_BOUND", timedelta(seconds=0.01))
    service.observations = [_lane_remote.Observation(_lane_remote.State.RUNNING, queued=True)]
    service.abort_result = _lane_remote.Observation(_lane_remote.State.SUCCEEDED)
    assert launch(tmp_path)[0] == 0
    assert len(service.sent) == 1


def test_unconfirmed_queue_abort_retains_permit(service, tmp_path, monkeypatch):
    from datetime import timedelta

    from flyte_agent_factory import _lane_admission, _lane_permit, _lane_recovery

    monkeypatch.setattr(_lane_permit, "QUEUE_BOUND", timedelta(seconds=0.01))
    service.observations = [_lane_remote.Observation(_lane_remote.State.RUNNING, queued=True)]
    service.abort_result = _lane_remote.Observation(_lane_remote.State.RUNNING, queued=True)
    code, record = launch(tmp_path)
    assert code == 70 and record["outcome"] == "infrastructure"
    assert len(service.sent) == 1
    admission = _lane_admission.Admission(service.store, "request", 1, recover=True)
    remote = _lane_recovery.RemoteExecution(
        "other", "project", "domain", "s3://bucket/tree", "s3://bucket/history", (), "pytest", "image"
    )
    assert not admission.acquire("request", "a" * 40, "slow", 0, 1, "request", remote)
    service.states[service.sent[0]] = _lane_remote.Observation(_lane_remote.State.ABORTED)
    # The confirmed spot abort moves on to on-demand, which the same bound then ends.
    monkeypatch.setattr(_lane_permit, "ON_DEMAND_QUEUE_BOUND", timedelta(seconds=0.01))
    service.abort_result = None
    code, record = launch(tmp_path)
    assert code == 69 and record["outcome"] == "capacity"
    assert len(service.sent) == 2
    # The confirmed abort released the permit, and in the same transaction closed the request as no
    # capacity: no entry is held, and the other lane is refused rather than submitting into a full cluster.
    entries, closed = admission._load(service.store.read(admission.key, fresh=True))
    assert entries and all(entry["released"] for entry in entries.values())
    assert closed is not None and admission.read_closed() == closed
    with pytest.raises(_lane_admission.RequestClosed):
        admission.acquire("request", "a" * 40, "slow", 0, 1, "request", remote)


@pytest.mark.parametrize("completed", [0, 1])
def test_launcher_recovers_interrupted_initialization(service, tmp_path, monkeypatch, completed):
    transact = service.store.transact
    count = 0

    def interrupted(decide, message):
        nonlocal count
        if message == "complete lane initialization":
            if count == completed:
                raise OSError("interrupted initialization")
            count += 1
        return transact(decide, message)

    monkeypatch.setattr(service.store, "transact", interrupted)
    assert launch(tmp_path)[0] == 70
    assert not service.sent
    monkeypatch.setattr(service.store, "transact", transact)
    assert launch(tmp_path)[0] == 0
    assert len(service.uploads) == 1
    assert len(service.sent) == 1


def test_permit_wait_longer_than_the_runtime_slack_does_not_fail_the_shard(service, tmp_path, monkeypatch):
    from flyte_agent_factory import _lane_controller

    calls: list[object] = []
    waited = [0.0]
    acquire = _lane_controller.Controller._acquire

    def acquire_after_wait(self, *args):
        if not calls:
            calls.append(args)
            waited[0] += 65  # another shard held the permit for over a minute
            return False
        return acquire(self, *args)

    monkeypatch.setattr(_lane_controller.Controller, "_acquire", acquire_after_wait)
    monkeypatch.setattr(
        _lane_controller,
        "time",
        SimpleNamespace(time=lambda: time.time() + waited[0], monotonic=time.monotonic),
    )
    code, record = launch(tmp_path)
    assert (code, record["outcome"] if "outcome" in record else "") == (0, "")
    assert calls and len(service.sent) == 1


class FakeClock:
    """Time that moves only when the fake backend is polled, so minutes-long shards take no real time."""

    def __init__(self):
        self.start = time.time()
        self.offset = 0.0

    def time(self):
        return self.start + self.offset

    def monotonic(self):
        return self.offset


def test_capped_run_of_several_shards_fits_the_scaled_deadline(service, tmp_path, monkeypatch):
    """Cap 1 across both lanes: shards wait their turn, and the run ends inside the scaled deadline."""
    import threading

    from flyte_agent_factory import _capacity, _lane_controller, _lane_shards

    for name in "bcd":
        (Path("tests") / f"test_{name}.py").write_text("def test_x(): pass\n")
    files = [f"tests/test_{name}.py" for name in "abcd"]
    monkeypatch.setattr(
        _lane_shards, "read_durations", lambda root=None, lane="": dict.fromkeys(files, 100.0)
    )
    monkeypatch.setenv("AGENT_FACTORY_LANE_MAX_SHARDS", "2")
    monkeypatch.setenv("AGENT_FACTORY_LANE_TARGET_S", "30")
    scaled = _capacity.scale_suite_timeout(
        Path.cwd(), {"AGENT_FACTORY_LANE_CONCURRENCY": "1", **os.environ}, 1200, 100
    )
    monkeypatch.setenv("AGENT_FACTORY_LANE_BUDGET_S", str(scaled - 100))

    clock = FakeClock()
    shard_s = 6 * 60
    ends_at: dict[str, float] = {}
    in_flight: set[str] = set()
    peak = [0]
    guard = threading.Lock()
    monkeypatch.setattr(_lane_controller, "time", SimpleNamespace(time=clock.time, monotonic=clock.monotonic))
    init = _lane_controller.Controller.__init__
    monkeypatch.setattr(
        _lane_controller.Controller,
        "__init__",
        lambda self, *args, **kwargs: init(self, *args, **{"delay": 0.2, **kwargs}),
    )

    class Artifact:
        def __init__(self, body):
            self.body = body

        async def download(self, path):
            Path(path).write_text(self.body)

    class OneShardBackend:
        """A cluster with room for one shard, which the cap must never exceed."""

        def __init__(self, binding, claims=None):
            self.binding = binding

        async def submit(self, name):
            with guard:
                in_flight.add(name)
                peak[0] = max(peak[0], len(in_flight))
                ends_at[name] = clock.time() + shard_s
                service.sent.append(name)
                service.bindings.append(self.binding)

        async def lookup(self, name):
            with guard:
                if name not in ends_at:
                    return _lane_remote.Observation(_lane_remote.State.NEVER_CREATED)
                # Two minutes per poll keeps the number of (slow, git-backed) journal reads small.
                clock.offset += 120
                if clock.time() < ends_at[name]:
                    return _lane_remote.Observation(_lane_remote.State.RUNNING)
                in_flight.discard(name)
                return _lane_remote.Observation(_lane_remote.State.SUCCEEDED)

        async def read_outputs(self, name):
            return {
                "code": "0",
                "tail": Artifact("pytest finished\n"),
                "junit": Artifact('<testsuites><testsuite><testcase name="a"/></testsuite></testsuites>'),
            }

        async def abort(self, name):
            raise AssertionError("nothing should be aborted")

    monkeypatch.setattr(_lane_dynamic_remote, "DynamicLaneBackend", OneShardBackend)
    codes = {}

    def lane(marker):
        codes[marker] = _slow_lane._run_remote(
            tmp_path / f"{marker}.xml", ["-m", marker, "tests"], result=tmp_path / f"{marker}.json"
        )

    threads = [threading.Thread(target=lane, args=(marker,)) for marker in ("not slow", "slow")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=300)
    assert not any(thread.is_alive() for thread in threads)
    assert codes == {"not slow": 0, "slow": 0}
    assert len(service.sent) >= 3 and peak[0] == 1 and not in_flight
    assert clock.offset > 1200
    assert clock.offset <= scaled


@pytest.mark.parametrize("ending", ["exit", "exception", "sigterm"])
def test_launcher_ending_leaves_no_queued_or_running_child(service, tmp_path, monkeypatch, ending):
    """However the production launcher ends while a child runs, the fake backend is left with none."""
    import os
    import signal
    import threading

    from flyte_agent_factory import _lane_controller

    # The launcher handles SIGTERM on the main thread, which is where pytest (and each xdist worker) runs.
    assert threading.current_thread() is threading.main_thread()
    service.observations = [_lane_remote.Observation(_lane_remote.State.RUNNING, queued=True)]
    fired: list[object] = []

    def end_the_launcher():
        if fired or not service.sent:
            return
        fired.append(ending)
        if ending == "exit":
            # The lane's deadline passes with the child still running: the launcher returns.
            monkeypatch.setattr(
                _lane_controller,
                "time",
                SimpleNamespace(time=lambda: time.time() + 3600, monotonic=time.monotonic),
            )
        elif ending == "exception":
            raise ZeroDivisionError("unexpected defect")
        else:
            os.kill(os.getpid(), signal.SIGTERM)

    service.after_lookup = end_the_launcher
    result = tmp_path / "result.json"
    if ending == "exception":
        with pytest.raises(ZeroDivisionError):
            _slow_lane._run_remote(tmp_path / "junit.xml", ["-m", "not slow"], result=result)
    else:
        code = _slow_lane._run_remote(tmp_path / "junit.xml", ["-m", "not slow"], result=result)
        assert code == (128 + signal.SIGTERM if ending == "sigterm" else 70)
    assert fired == [ending] and service.sent
    assert all(
        observation.state == _lane_remote.State.ABORTED and not observation.queued
        for observation in service.states.values()
    )


def _wait_for_a_permit(monkeypatch, seconds):
    """Make the first admission attempt fail after `seconds` of (fake) waiting; returns the clock offset."""
    from flyte_agent_factory import _lane_controller

    offset = [0.0]
    calls: list[object] = []
    acquire = _lane_controller.Controller._acquire

    def acquire_after_wait(self, *args):
        if not calls:
            calls.append(args)
            offset[0] += seconds  # another shard held the permit this long
            return False
        return acquire(self, *args)

    monkeypatch.setattr(_lane_controller.Controller, "_acquire", acquire_after_wait)
    monkeypatch.setattr(
        _lane_controller,
        "time",
        SimpleNamespace(time=lambda: time.time() + offset[0], monotonic=time.monotonic),
    )
    init = _lane_controller.Controller.__init__
    monkeypatch.setattr(
        _lane_controller.Controller,
        "__init__",
        lambda self, *args, **kwargs: init(self, *args, **{"delay": 0.05, **kwargs}),
    )
    return offset


def test_child_submitted_after_a_permit_wait_gets_a_runtime_cap_that_fits_the_deadline(
    service, tmp_path, monkeypatch
):
    from flyte_agent_factory import _lane_permit, _lane_snapshot

    offset = _wait_for_a_permit(monkeypatch, 600)
    service.observations = [_lane_remote.Observation(_lane_remote.State.RUNNING)]
    # The deadline passes while the child runs: 120 s per poll of the fake cluster.
    service.after_lookup = lambda: offset.__setitem__(0, offset[0] + 120)
    code, record = launch(tmp_path)

    snap = _lane_snapshot.open_snapshot(service.store, "request", "not slow")
    bound = _lane_permit.QUEUE_BOUND.total_seconds()
    submitted_at = snap.deadline - 1100 + 600  # the start of the budget, plus the wait
    child = service.bindings[0]
    assert child.runtime_seconds % 60 == 0 and child.runtime_seconds >= _slow_lane.MIN_RUNTIME_S
    assert child.runtime_seconds <= snap.deadline - submitted_at - bound + 5
    # It was cancelled at the deadline and the abort was confirmed: a definite outcome, not "unresolved".
    assert (code, record["outcome"]) == (1, "ran out"), record
    assert "unresolved" not in record["reason"]
    attempt = _lane_controller_attempts(service)[0]
    assert attempt.charged is not None and attempt.submitted_runtime_s == child.runtime_seconds


def _lane_controller_attempts(service):
    from flyte_agent_factory import _lane_recovery

    (key,) = service.store.list("lane-recovery/")
    return _lane_recovery._decode(service.store.read(key)).attempts


def test_a_child_that_times_out_in_its_own_cap_is_ran_out_not_uncertain(service, tmp_path, monkeypatch):
    offset = _wait_for_a_permit(monkeypatch, 600)
    started: dict[str, float] = {}

    def child_clock():
        offset[0] += 60
        if service.sent:
            started.setdefault("at", offset[0])
            if offset[0] - started["at"] >= service.bindings[0].runtime_seconds:
                service.states[service.sent[0]] = _lane_remote.Observation(
                    _lane_remote.State.FAILED, _lane_remote.Failure.RUNTIME_TIMEOUT
                )

    service.observations = [_lane_remote.Observation(_lane_remote.State.RUNNING)]
    service.after_lookup = child_clock
    code, record = launch(tmp_path)
    assert (code, record["outcome"]) == (1, "ran out"), record
    assert service.bindings[0].runtime_seconds < 960


def test_a_permit_wait_that_uses_the_budget_is_no_capacity_and_nothing_is_submitted(
    service, tmp_path, monkeypatch
):
    from flyte_agent_factory import _lane_admission

    _wait_for_a_permit(monkeypatch, 1000)
    code, record = launch(tmp_path)
    assert code == 69 and record["outcome"] == "capacity", record
    assert service.sent == []
    reason = record["reason"]
    assert reason.startswith("no capacity: ") and "\n" not in reason
    assert "concurrency slot (LANE_CONCURRENCY=1)" in reason and "s left" in reason
    assert "infrastructure" not in reason and "insufficient time" not in reason
    # The permit was released: another attempt of the lane may take the one slot.
    admission = _lane_admission.Admission(service.store, "request", 1, recover=True)
    assert not admission.list_owned("request", "a" * 40, "not slow", "request")


def test_restart_after_a_capped_submission_reattaches_to_the_same_child(service, tmp_path, monkeypatch):
    from flyte_agent_factory import _lane_controller

    clock = time
    _wait_for_a_permit(monkeypatch, 600)
    service.observations = [_lane_remote.Observation(_lane_remote.State.UNKNOWN)]
    service.after_lookup = lambda: monkeypatch.setattr(
        _lane_controller, "time", SimpleNamespace(time=lambda: 10**12, monotonic=time.monotonic)
    )
    assert launch(tmp_path)[0] == 70
    (attempt,) = _lane_controller_attempts(service)
    frozen = json.loads(attempt.remote.binding)["lane"]["runtime_seconds"]
    assert attempt.submitted_runtime_s is not None and attempt.submitted_runtime_s < frozen
    assert service.bindings[0].runtime_seconds == attempt.submitted_runtime_s

    service.after_lookup = None
    monkeypatch.setattr(_lane_controller, "time", clock)
    service.states[service.sent[0]] = _lane_remote.Observation(_lane_remote.State.SUCCEEDED)
    assert launch(tmp_path)[0] == 0
    assert len(service.sent) == 1


class CappedCluster:
    """A fake cluster for two lanes under one cap: each poll moves the fake clock 10 s.

    `fates` decides, in submission order, what each child does: "queued" stays queued until aborted, and a
    pytest code (an int) runs for `runs_for` fake seconds, then reports that code.
    """

    def __init__(self, clock, fates, runs_for=0.0):
        import threading

        self.clock, self.fates, self.runs_for = clock, list(fates), runs_for
        self.sent: list[tuple[float, str]] = []
        self.states: dict[str, object] = {}
        self.started: dict[str, float] = {}
        self.guard = threading.Lock()
        self.read: list[str] = []

    def __call__(self, binding, claims=None):
        return self

    async def submit(self, name):
        with self.guard:
            fate = self.fates[min(len(self.sent), len(self.fates) - 1)]
            self.sent.append((self.clock.offset, name))
            self.states[name] = fate
            self.started[name] = self.clock.offset

    async def lookup(self, name):
        with self.guard:
            if name not in self.states:
                return _lane_remote.Observation(_lane_remote.State.NEVER_CREATED)
            state = self.states[name]
            if state == "aborted":
                return _lane_remote.Observation(_lane_remote.State.ABORTED)
            self.clock.offset += 10
            if state == "queued":
                return _lane_remote.Observation(_lane_remote.State.RUNNING, queued=True)
            if self.clock.offset - self.started[name] < self.runs_for:
                return _lane_remote.Observation(_lane_remote.State.RUNNING)
            return _lane_remote.Observation(_lane_remote.State.SUCCEEDED)

    async def read_outputs(self, name):
        class Artifact:
            def __init__(self, body: str) -> None:
                self.body = body

            async def download(self, path: str) -> None:
                Path(path).write_text(self.body)

        self.read.append(name)
        code = self.states[name]
        return {
            "code": str(code),
            "tail": Artifact("1 failed\n" if code else "1 passed\n"),
            "junit": Artifact('<testsuites><testsuite><testcase name="a"/></testsuite></testsuites>'),
        }

    async def abort(self, name):
        with self.guard:
            if self.states[name] == "queued":
                self.states[name] = "aborted"

    def unfinished(self) -> list[str]:
        """Children that are neither aborted nor past their run."""
        return [
            name
            for name, state in self.states.items()
            if state == "queued"
            or (state != "aborted" and self.clock.offset - self.started[name] < self.runs_for)
        ]


def _run_both_lanes_under_a_cap(
    service, tmp_path, monkeypatch, cluster, clock, files, cap, markers=("not slow", "slow"), max_shards=2
):
    """Run the lanes of one request at once, as checks.sh does; return their codes and reasons."""
    import threading

    from flyte_agent_factory import _capacity, _lane_controller, _lane_shards

    for name in files:
        (Path("tests") / f"test_{name}.py").write_text("def test_x(): pass\n")
    names = [f"tests/test_{name}.py" for name in files]
    monkeypatch.setattr(
        _lane_shards, "read_durations", lambda root=None, lane="": dict.fromkeys(names, 100.0)
    )
    monkeypatch.setenv("AGENT_FACTORY_LANE_CONCURRENCY", str(cap))
    monkeypatch.setenv("AGENT_FACTORY_LANE_MAX_SHARDS", str(max_shards))
    monkeypatch.setenv("AGENT_FACTORY_LANE_TARGET_S", "30")
    scaled = _capacity.scale_suite_timeout(Path.cwd(), dict(os.environ), 1200, 100)
    monkeypatch.setenv("AGENT_FACTORY_LANE_BUDGET_S", str(scaled - 100))
    monkeypatch.setattr(_lane_controller, "time", SimpleNamespace(time=clock.time, monotonic=clock.monotonic))
    init = _lane_controller.Controller.__init__
    monkeypatch.setattr(
        _lane_controller.Controller,
        "__init__",
        lambda self, *args, **kwargs: init(self, *args, **{"delay": 0.2, **kwargs}),
    )
    monkeypatch.setattr(_lane_dynamic_remote, "DynamicLaneBackend", cluster)
    codes: dict[str, int] = {}
    reasons: dict[str, str] = {}

    def lane(marker: str) -> None:
        result = tmp_path / f"{marker}.json"
        junit = tmp_path / f"{marker}.xml"
        codes[marker] = _slow_lane._run_remote(junit, ["-m", marker, "tests"], result=result)
        reasons[marker] = json.loads(result.read_text()).get("reason", "")

    threads = [threading.Thread(target=lane, args=(marker,)) for marker in markers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=600)
    assert not any(thread.is_alive() for thread in threads)
    return codes, reasons


def test_unplaceable_shards_under_a_cap_fail_once_within_one_shards_bounds(service, tmp_path, monkeypatch):
    """Cap 1, four shards over two lanes, no room: the first shard to prove it closes the run for all."""
    from flyte_agent_factory import _lane_permit

    clock = FakeClock()
    cluster = CappedCluster(clock, ["queued"])
    codes, reasons = _run_both_lanes_under_a_cap(service, tmp_path, monkeypatch, cluster, clock, "abcd", 1)
    assert codes == {"not slow": 69, "slow": 69}, (codes, reasons)
    bounds = (_lane_permit.QUEUE_BOUND + _lane_permit.ON_DEMAND_QUEUE_BOUND).total_seconds()
    assert clock.offset <= bounds + 60, (clock.offset, cluster.sent)
    # One shard's spot attempt and its on-demand retry; no other shard is submitted once it proved no room.
    assert len(cluster.sent) == 2, cluster.sent
    assert not cluster.unfinished()
    assert all(reason.startswith("no capacity: ") and "\n" not in reason for reason in reasons.values())
    assert all("LANE_CONCURRENCY=1" in reason for reason in reasons.values()), reasons
    assert all("CPU " in reason and "memory " in reason for reason in reasons.values()), reasons


@pytest.mark.parametrize(("code", "lane_code"), [(0, 69), (1, 1)])
def test_a_shard_running_when_the_run_closes_finishes_and_the_waiting_shard_never_starts(
    service, tmp_path, monkeypatch, code, lane_code
):
    """Cap 2, three shards: one runs, one is never placed, one waits. Only the running one goes on."""
    clock = FakeClock()
    # The first child runs past the second's spot and on-demand bounds (each poll of either moves the clock,
    # so the bounds take about twice their length); every later child stays queued.
    cluster = CappedCluster(clock, [code, "queued"], runs_for=1000.0)
    codes, reasons = _run_both_lanes_under_a_cap(
        service, tmp_path, monkeypatch, cluster, clock, "abc", 2, markers=("not slow",), max_shards=3
    )
    assert codes == {"not slow": lane_code}, (codes, reasons)
    # The running shard, and the unplaceable shard's spot and on-demand attempts: the third never starts.
    assert len(cluster.sent) == 3, cluster.sent
    assert not cluster.unfinished()
    # The running child was left to finish, not aborted, and its result was read and kept: in the lane's junit
    # when a test failed, and in the shard lines beside the capacity reason when every test passed.
    running = cluster.sent[0][1]
    assert cluster.states[running] == code and cluster.read == [running]
    if lane_code == 1:
        assert 'testcase name="a"' in (tmp_path / "not slow.xml").read_text()
    else:
        assert reasons["not slow"].startswith("no capacity: ") and "LANE_CONCURRENCY=2" in reasons["not slow"]


def test_a_relaunch_after_no_capacity_places_new_shards_under_the_retry_identity(
    service, tmp_path, monkeypatch
):
    """The supervisor's capacity retry names a new lane request; the closed one would refuse every shard."""
    from flyte_agent_factory import _supervise_support

    clock = FakeClock()
    cluster = CappedCluster(clock, ["queued"])
    codes, _ = _run_both_lanes_under_a_cap(
        service, tmp_path, monkeypatch, cluster, clock, "ab", 1, markers=("not slow",)
    )
    assert codes == {"not slow": 69} and len(cluster.sent) == 2

    # Room now: every new child runs and passes. The children already seen stay as they ended.
    cluster.fates = ["queued", "queued", 0]
    codes, reasons = _run_both_lanes_under_a_cap(
        service, tmp_path, monkeypatch, cluster, clock, "ab", 1, markers=("not slow",)
    )
    assert codes == {"not slow": 69} and len(cluster.sent) == 2, (reasons, cluster.sent)

    monkeypatch.setenv("AGENT_FACTORY_LANE_REQUEST_ID", _supervise_support._name_lane_request("request", 1))
    codes, reasons = _run_both_lanes_under_a_cap(
        service, tmp_path, monkeypatch, cluster, clock, "ab", 1, markers=("not slow",)
    )
    assert codes == {"not slow": 0}, reasons
    assert len(cluster.sent) == 4 and not cluster.unfinished()
