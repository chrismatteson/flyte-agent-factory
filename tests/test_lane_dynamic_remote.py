import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from connectrpc.code import Code
from connectrpc.errors import ConnectError
from flyte import remote
from flyte.io import File

from flyte_agent_factory._lane_dynamic_remote import DynamicLaneBackend, LaneBinding
from flyte_agent_factory._lane_remote import Observation, State


class Claims:
    def __init__(self):
        self.values = {}

    async def read(self, name, *, fresh=True):
        return self.values.get(name)

    async def claim(self, name, binding):
        if name in self.values:
            return False
        self.values[name] = binding
        return True


def binding(**changes):
    values: dict[str, Any] = dict(
        project="project",
        domain="domain",
        cpus=2,
        interruptible=True,
        runtime_seconds=300,
        image="image@sha256:abc",
        profile="",
        revision="revision",
        tree_uri="s3://bucket/tree",
        history_uri="s3://bucket/history",
        pytest_args='["tests/a.py"]',
        mode="pytest",
    )
    values.update(changes)
    return LaneBinding(**values)


def test_claim_persists_complete_binding_before_dynamic_submission(monkeypatch):
    import flyte

    from flyte_agent_factory import _lane_dynamic_remote as module

    claims = Claims()
    sent = []
    monkeypatch.setattr(module, "_check_namespace", lambda submission: None)
    monkeypatch.setattr(module, "_check_configuration", lambda b: None)
    item = binding().capture_definition()

    async def submit(task, **kwargs):
        assert claims.values["attempt"] == item.serialize("attempt")
        sent.append((task, kwargs))
        raise OSError("lost response")

    contexts = []

    def context(**kwargs):
        contexts.append(kwargs)
        return SimpleNamespace(run=SimpleNamespace(aio=submit))

    monkeypatch.setattr(flyte, "with_runcontext", context)

    async def missing(**kwargs):
        raise ConnectError(Code.NOT_FOUND, "missing")

    monkeypatch.setattr(remote, "Run", SimpleNamespace(get=SimpleNamespace(aio=missing)))
    backend = DynamicLaneBackend(item, claims)
    with pytest.raises(OSError):
        asyncio.run(backend.submit("attempt"))
    assert asyncio.run(backend.lookup("attempt")) == Observation(State.UNKNOWN)
    asyncio.run(DynamicLaneBackend(item, claims).submit("attempt"))
    assert len(sent) == 1
    task, inputs = sent[0]
    assert task.name == item.task_name
    assert inputs == {
        "tree": File.from_existing_remote("s3://bucket/tree"),
        "history": File.from_existing_remote("s3://bucket/history"),
        "pytest_args": '["tests/a.py"]',
        "mode": "pytest",
    }
    assert contexts[0]["version"] == item.compute_version("attempt")
    assert contexts[0]["name"] == "attempt"


def test_owned_run_verifies_task_and_file_uris_before_output_or_abort(monkeypatch):
    from flyte_agent_factory import _lane_dynamic_remote as module

    item = binding()
    claims = Claims()
    asyncio.run(claims.claim("attempt", item.serialize("attempt")))
    monkeypatch.setattr(module, "_check_namespace", lambda submission: None)
    task_id = SimpleNamespace(
        org=item.org,
        project=item.project,
        domain=item.domain,
        name=item.task_name,
        version=item.compute_version("attempt"),
    )
    details = SimpleNamespace(
        action_details=SimpleNamespace(
            pb2=SimpleNamespace(metadata=SimpleNamespace(task=SimpleNamespace(id=task_id)))
        )
    )
    inputs = {
        "tree": File.from_existing_remote(item.tree_uri),
        "history": File.from_existing_remote(item.history_uri),
        "pytest_args": item.pytest_args,
        "mode": item.mode,
    }
    calls = []

    async def value(v):
        return v

    async def abort(**kwargs):
        calls.append(kwargs)

    run = SimpleNamespace(
        phase="running",
        details=SimpleNamespace(aio=lambda: value(details)),
        inputs=SimpleNamespace(aio=lambda: value(inputs)),
        outputs=SimpleNamespace(aio=lambda: value(SimpleNamespace(named_outputs={"code": "0"}))),
        abort=SimpleNamespace(aio=abort),
    )

    async def get(**kwargs):
        return run

    monkeypatch.setattr(remote, "Run", SimpleNamespace(get=SimpleNamespace(aio=get)))
    backend = DynamicLaneBackend(item, claims)
    assert asyncio.run(backend.lookup("attempt")) == Observation(State.RUNNING)
    assert asyncio.run(backend.read_outputs("attempt")) == {"code": "0"}
    inputs["tree"] = File.from_existing_remote("s3://bucket/other")
    with pytest.raises(RuntimeError):
        asyncio.run(backend.abort("attempt"))
    assert not calls
    inputs["tree"] = File.from_existing_remote(item.tree_uri)
    task_id.version = "other"
    with pytest.raises(RuntimeError):
        asyncio.run(backend.abort("attempt"))
    assert not calls


@pytest.mark.parametrize(("reported", "owned"), [("", True), ("local", True), ("other", False)])
def test_a_server_without_organizations_still_owns_the_run(monkeypatch, reported, owned):
    # OSS Flyte: the client initializes with org "local", the server reports the task's org as "".
    from flyte_agent_factory import _lane_dynamic_remote as module

    item = binding(org="local")
    claims = Claims()
    asyncio.run(claims.claim("attempt", item.serialize("attempt")))
    monkeypatch.setattr(module, "_check_namespace", lambda submission: None)
    task_id = SimpleNamespace(
        org=reported,
        project=item.project,
        domain=item.domain,
        name=item.task_name,
        version=item.compute_version("attempt"),
    )
    details = SimpleNamespace(
        action_details=SimpleNamespace(
            pb2=SimpleNamespace(metadata=SimpleNamespace(task=SimpleNamespace(id=task_id)))
        )
    )
    inputs = {
        "tree": File.from_existing_remote(item.tree_uri),
        "history": File.from_existing_remote(item.history_uri),
        "pytest_args": item.pytest_args,
        "mode": item.mode,
    }

    async def value(v):
        return v

    run = SimpleNamespace(
        phase="running",
        details=SimpleNamespace(aio=lambda: value(details)),
        inputs=SimpleNamespace(aio=lambda: value(inputs)),
    )

    async def get(**kwargs):
        return run

    monkeypatch.setattr(remote, "Run", SimpleNamespace(get=SimpleNamespace(aio=get)))
    backend = DynamicLaneBackend(item, claims)
    if owned:
        assert asyncio.run(backend.lookup("attempt")) == Observation(State.RUNNING)
    else:
        with pytest.raises(module.BindingMismatch):
            asyncio.run(backend.lookup("attempt"))


def test_binding_is_complete_and_rejects_unstable_inputs():
    item = binding()
    assert item.serialize("attempt") != binding(runtime_seconds=301).serialize("attempt")
    assert item.compute_version("attempt") != item.compute_version("other")
    with pytest.raises(ValueError):
        binding(tree_uri="/tmp/tree")
    with pytest.raises(ValueError):
        binding(pytest_args="[1]")


def test_claim_mismatch_does_not_authorize_abort(monkeypatch):
    from flyte_agent_factory import _lane_dynamic_remote as module

    claims = Claims()
    asyncio.run(claims.claim("attempt", binding().serialize("attempt")))
    monkeypatch.setattr(module, "_check_namespace", lambda submission: None)
    called = []

    async def get(**kwargs):
        called.append("get")
        return SimpleNamespace()

    monkeypatch.setattr(remote, "Run", SimpleNamespace(get=SimpleNamespace(aio=get)))
    backend = DynamicLaneBackend(binding(mode="command"), claims)
    with pytest.raises(RuntimeError, match="claim"):
        asyncio.run(backend.abort("attempt"))
    assert called == ["get"]


def test_recovery_requests_abort_and_requires_terminal_observation(monkeypatch):
    from flyte_agent_factory import _lane_dynamic_remote as module
    from flyte_agent_factory._lane_remote import RecoveryPolicy, RetryLater, recover_shard

    item = binding()
    claims = Claims()
    asyncio.run(claims.claim("attempt", item.serialize("attempt")))
    monkeypatch.setattr(module, "_check_namespace", lambda submission: None)
    task_id = SimpleNamespace(
        org=item.org,
        project=item.project,
        domain=item.domain,
        name=item.task_name,
        version=item.compute_version("attempt"),
    )
    details = SimpleNamespace(
        action_details=SimpleNamespace(
            pb2=SimpleNamespace(metadata=SimpleNamespace(task=SimpleNamespace(id=task_id)))
        )
    )
    inputs = {
        "tree": File.from_existing_remote(item.tree_uri),
        "history": File.from_existing_remote(item.history_uri),
        "pytest_args": item.pytest_args,
        "mode": item.mode,
    }
    run = SimpleNamespace(phase="running")

    async def value(value):
        return value

    async def abort(**kwargs):
        run.phase = "aborted"

    run.details = SimpleNamespace(aio=lambda: value(details))
    run.inputs = SimpleNamespace(aio=lambda: value(inputs))
    run.abort = SimpleNamespace(aio=abort)

    async def get(**kwargs):
        return run

    monkeypatch.setattr(remote, "Run", SimpleNamespace(get=SimpleNamespace(aio=get)))
    policy = RecoveryPolicy(attempts=1, cleanup_attempts=2, delay=0, rpc_timeout=1)
    with pytest.raises(RetryLater) as exc:
        asyncio.run(recover_shard("attempt", DynamicLaneBackend(item, claims), policy=policy))
    assert exc.value.cleanup_confirmed


def test_definition_fingerprint_detects_drift_before_claim(monkeypatch):
    from flyte_agent_factory import _lane_dynamic_remote as module
    from flyte_agent_factory import _slow_lane

    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "auto")
    item = binding(image="auto").capture_definition()
    assert item == binding(image="auto").capture_definition()
    assert '"definition_fingerprint":"v1:' in item.serialize("attempt")
    monkeypatch.setattr(_slow_lane, "LANE_COMMAND", [*_slow_lane.LANE_COMMAND, "changed"])
    claims = Claims()
    monkeypatch.setattr(module, "_check_namespace", lambda submission: None)
    with pytest.raises(RuntimeError, match="definition"):
        asyncio.run(DynamicLaneBackend(item, claims).submit("attempt"))
    assert not claims.values


def test_submission_requires_definition_fingerprint(monkeypatch):
    from flyte_agent_factory import _lane_dynamic_remote as module

    monkeypatch.setattr(module, "_check_namespace", lambda submission: None)
    monkeypatch.setattr(module, "_check_configuration", lambda submission: None)
    with pytest.raises(RuntimeError, match="definition"):
        asyncio.run(DynamicLaneBackend(binding(), Claims()).submit("attempt"))


def test_definition_fingerprint_covers_task_fields(monkeypatch):
    from flyte_agent_factory import _lane_dynamic_remote as module

    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "auto")
    item = binding(image="auto")
    original = module._make_task(item)
    fingerprint = module._fingerprint_definition(original)
    for field, value in (
        ("_args", ["different"]),
        ("_inputs", {"tree": str}),
        ("resources", module._make_task(binding(image="auto", cpus=3)).resources),
        ("timeout", module._make_task(binding(image="auto", runtime_seconds=301)).timeout),
        ("interruptible", False),
        ("_image", module._make_task(binding(image="auto"))._image.from_base("example:tag")),
    ):
        task = module._make_task(item)
        setattr(task, field, value)
        assert module._fingerprint_definition(task) != fingerprint


def test_fingerprint_matches_fresh_process(monkeypatch):
    import os
    import subprocess
    import sys

    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "auto")
    item = binding(image="auto").capture_definition()
    code = (
        "from flyte_agent_factory._lane_dynamic_remote import LaneBinding; "
        "import json, sys; "
        "print(LaneBinding(**json.loads(sys.argv[1])).capture_definition().definition_fingerprint)"
    )
    import json
    from dataclasses import asdict

    result = subprocess.run(
        [sys.executable, "-c", code, json.dumps(asdict(item))],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == item.definition_fingerprint


@pytest.mark.parametrize("image", ["auto", "example:tag"])
def test_fingerprint_preserves_image_configuration(monkeypatch, image):
    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", image)
    item = binding(image=image).capture_definition()
    assert item.definition_fingerprint == binding(image=image).capture_definition().definition_fingerprint


def test_attempt_bindings_capture_each_exact_definition(monkeypatch):
    from datetime import timedelta

    from flyte_agent_factory import _lane_dynamic_remote as module
    from flyte_agent_factory import _slow_lane

    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "auto")
    base = binding(image="auto").capture_definition()
    args = '[ "tests/a.py", "-k", "x y" ]'
    spot = base.bind_attempt(cpus=3, interruptible=True, runtime_seconds=400, pytest_args=args)
    ondemand = base.bind_attempt(cpus=3, interruptible=False, runtime_seconds=400, pytest_args=args)
    assert spot.pytest_args == ondemand.pytest_args == args
    assert spot.definition_fingerprint == module._fingerprint_definition(module._make_task(spot))
    assert ondemand.definition_fingerprint == module._fingerprint_definition(module._make_task(ondemand))
    assert spot.definition_fingerprint != ondemand.definition_fingerprint
    for attempt in (spot, ondemand):
        task = module._make_task(attempt)
        assert task.name == attempt.task_name
        assert task.resources == _slow_lane.make_lane_resources(3)
        assert task.interruptible is attempt.interruptible
        assert task.timeout.max_runtime == timedelta(seconds=400)
        assert task.timeout.max_queued_time == (
            _slow_lane.QUEUE_BOUND if attempt.interruptible else _slow_lane.ON_DEMAND_QUEUE_BOUND
        )
    assert spot == base.bind_attempt(cpus=3, interruptible=True, runtime_seconds=400, pytest_args=args)
    assert spot.compute_version("attempt") != ondemand.compute_version("attempt")
    assert spot.compute_version("attempt") != base.bind_attempt(
        cpus=3, interruptible=True, runtime_seconds=400, pytest_args='["different"]'
    ).compute_version("attempt")


def test_attempt_reconstruction_rejects_changed_configuration_and_definition(monkeypatch):
    from dataclasses import replace

    from flyte_agent_factory import _lane_dynamic_remote as module
    from flyte_agent_factory._resources import PROFILE_TOML_ENV

    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "auto")
    monkeypatch.setenv(PROFILE_TOML_ENV, "")
    base = binding(image="auto").capture_definition()
    options = dict(cpus=2, interruptible=False, runtime_seconds=300, pytest_args=base.pytest_args)
    with pytest.raises(module.BindingMismatch, match="fingerprint"):
        binding(image="auto").bind_attempt(**options)
    with pytest.raises(module.BindingMismatch, match="definition"):
        replace(base, definition_fingerprint="wrong").bind_attempt(**options)
    with pytest.raises(module.BindingMismatch, match="definition"):
        replace(base, definition_fingerprint="wrong").capture_definition()
    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "other")
    with pytest.raises(module.BindingMismatch, match="configuration"):
        base.bind_attempt(**options)
    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "auto")
    monkeypatch.setenv(PROFILE_TOML_ENV, "changed")
    with pytest.raises(module.BindingMismatch, match="configuration"):
        base.bind_attempt(**options)


def test_submit_rejects_conflicting_existing_claim(monkeypatch):
    from flyte_agent_factory import _lane_dynamic_remote as module

    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "auto")
    monkeypatch.setattr(module, "_check_namespace", lambda submission: None)
    base = binding(image="auto").capture_definition()
    first = base.bind_attempt(cpus=2, interruptible=True, runtime_seconds=300, pytest_args='["first"]')
    second = base.bind_attempt(cpus=2, interruptible=True, runtime_seconds=300, pytest_args='["second"]')
    claims = Claims()
    asyncio.run(claims.claim("attempt", first.serialize("attempt")))
    with pytest.raises(module.BindingMismatch, match="claim"):
        asyncio.run(DynamicLaneBackend(second, claims).submit("attempt"))
    assert claims.values["attempt"] == first.serialize("attempt")


class CountingStore:
    """A state store whose local snapshot can lag the branch tip; counts the reads that fetch."""

    def __init__(self):
        self.cached = {}
        self.tip = {}
        self.fetches = 0

    def read(self, key, *, fresh=False):
        if fresh:
            self.fetches += 1
            self.cached = dict(self.tip)
        return self.cached.get(key)


def _owned_run(monkeypatch, item):
    from flyte_agent_factory import _lane_dynamic_remote as module

    monkeypatch.setattr(module, "_check_namespace", lambda submission: None)
    task_id = SimpleNamespace(
        org=item.org,
        project=item.project,
        domain=item.domain,
        name=item.task_name,
        version=item.compute_version("attempt"),
    )
    details = SimpleNamespace(
        action_details=SimpleNamespace(
            pb2=SimpleNamespace(metadata=SimpleNamespace(task=SimpleNamespace(id=task_id)))
        )
    )
    inputs = {
        "tree": File.from_existing_remote(item.tree_uri),
        "history": File.from_existing_remote(item.history_uri),
        "pytest_args": item.pytest_args,
        "mode": item.mode,
    }
    aborted = []

    async def value(v):
        return v

    async def abort(**kwargs):
        aborted.append(kwargs)

    run = SimpleNamespace(
        phase="running",
        details=SimpleNamespace(aio=lambda: value(details)),
        inputs=SimpleNamespace(aio=lambda: value(inputs)),
        abort=SimpleNamespace(aio=abort),
    )

    async def get(**kwargs):
        return run

    monkeypatch.setattr(remote, "Run", SimpleNamespace(get=SimpleNamespace(aio=get)))
    return aborted


def _state_claims(store):
    from flyte_agent_factory._lane_claims import StateClaims

    return StateClaims(store, "org", "project", "domain")


@pytest.mark.parametrize("cached", ["missing", "other"])
@pytest.mark.parametrize("tip", ["missing", "other"])
def test_a_missing_or_foreign_claim_is_read_fresh_and_refused(monkeypatch, cached, tip):
    from flyte_agent_factory import _lane_dynamic_remote as module

    item = binding()
    store = CountingStore()
    claims = _state_claims(store)
    key = claims._build_claim_key("attempt")
    foreign = binding(revision="someone else").serialize("attempt").encode()
    if cached == "other":
        store.cached[key] = foreign
    if tip == "other":
        store.tip[key] = foreign
    aborted = _owned_run(monkeypatch, item)
    backend = DynamicLaneBackend(item, claims)
    for call in (backend.lookup, backend.abort, backend.lookup):
        before = store.fetches
        with pytest.raises(module.BindingMismatch):
            asyncio.run(call("attempt"))
        assert store.fetches == before + 1
    assert not aborted


def test_a_claim_not_yet_in_the_local_snapshot_is_read_fresh(monkeypatch):
    item = binding()
    store = CountingStore()
    claims = _state_claims(store)
    store.tip[claims._build_claim_key("attempt")] = item.serialize("attempt").encode()
    _owned_run(monkeypatch, item)
    backend = DynamicLaneBackend(item, claims)
    assert asyncio.run(backend.lookup("attempt")) == Observation(State.RUNNING)
    assert store.fetches == 1


def test_polling_an_owned_run_does_not_fetch_the_state_store(monkeypatch):
    item = binding()
    store = CountingStore()
    claims = _state_claims(store)
    store.tip[claims._build_claim_key("attempt")] = item.serialize("attempt").encode()
    aborted = _owned_run(monkeypatch, item)
    backend = DynamicLaneBackend(item, claims)
    assert asyncio.run(backend.lookup("attempt")) == Observation(State.RUNNING)
    first = store.fetches
    for _ in range(5):
        assert asyncio.run(backend.lookup("attempt")) == Observation(State.RUNNING)
    asyncio.run(backend.abort("attempt"))
    assert aborted
    assert store.fetches == first


def test_a_claim_already_in_the_local_snapshot_needs_no_fetch(monkeypatch):
    item = binding()
    store = CountingStore()
    claims = _state_claims(store)
    store.cached[claims._build_claim_key("attempt")] = item.serialize("attempt").encode()
    _owned_run(monkeypatch, item)
    assert asyncio.run(DynamicLaneBackend(item, claims).lookup("attempt")) == Observation(State.RUNNING)
    assert store.fetches == 0
