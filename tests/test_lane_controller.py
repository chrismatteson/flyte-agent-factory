import asyncio
import json
import time

import pytest

from flyte_agent_factory import _lane_controller as controller
from flyte_agent_factory import _lane_dynamic_remote as dynamic
from flyte_agent_factory import _lane_permit as permit
from flyte_agent_factory import _lane_recovery as recovery
from flyte_agent_factory import _lane_remote as remote
from flyte_agent_factory import _lane_snapshot as snapshot
from flyte_agent_factory._slow_lane import Knobs, LanePlan
from tests.state_git import make_store


def inputs(lane):
    plan = LanePlan((("tests/test_a.py",),), ((),), (1.0,), ("tests",), lane, 1, 1.0)
    return snapshot.LaunchSnapshot(
        "gate",
        "a" * 40,
        lane,
        plan,
        time.time() + 60,
        Knobs(1, 1, 1, 60),
        "s3://bucket/tree",
        "s3://bucket/history",
        ("-q",),
    )


class Backend:
    def __init__(self, binding, states):
        self.binding = binding
        self.states = states
        self.sent = []
        self.aborted = []

    async def lookup(self, name):
        return remote.Observation(self.states.get(name, remote.State.NEVER_CREATED))

    async def submit(self, name):
        self.sent.append(name)
        self.states[name] = remote.State.SUCCEEDED

    async def read_outputs(self, name):
        return {"code": 1}

    async def abort(self, name):
        self.aborted.append(name)
        self.states[name] = remote.State.ABORTED


@pytest.mark.parametrize("lane", ["fast", "slow"])
def test_exact_arguments_and_completed_restart(tmp_path, lane):
    store = make_store(tmp_path)
    snap = inputs(lane)
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    states: dict[str, remote.State] = {}
    backends = []

    def factory(value):
        backend = Backend(value, states)
        backends.append(backend)
        return backend

    run = controller.Controller(store, snap, binding, "owner", 1, factory=factory, delay=0.01)
    assert asyncio.run(run.run()) == [{"code": 1}]
    assert backends[0].binding.pytest_args == '["tests", "-q"]'
    assert asyncio.run(run.run()) == [{"code": 1}]
    assert sum(len(b.sent) for b in backends) == 1


def test_terminal_failure_retries_remotely(tmp_path):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    states: dict[str, remote.State] = {}
    sent = []

    class RetryBackend(Backend):
        async def submit(self, name):
            sent.append(name)
            self.states[name] = remote.State.FAILED if len(sent) == 1 else remote.State.SUCCEEDED

    run = controller.Controller(
        store, snap, binding, "owner", 1, factory=lambda b: RetryBackend(b, states), delay=0.01
    )
    assert asyncio.run(run.run()) == [{"code": 1}]
    assert len(sent) == 2 and sent[0] != sent[1]


def test_cancellation_confirms_owned_run(tmp_path):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    states: dict[str, remote.State] = {}
    started = asyncio.Event()

    class RunningBackend(Backend):
        async def submit(self, name):
            self.sent.append(name)
            self.states[name] = remote.State.RUNNING
            started.set()

    backend = RunningBackend(binding, states)
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)

    async def cancel():
        task = asyncio.create_task(run.run())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel())
    assert len(backend.aborted) == 1
    assert list(states.values()) == [remote.State.ABORTED]


def test_peer_cannot_abort_owned_attempt(tmp_path):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    states: dict[str, remote.State] = {}
    started = asyncio.Event()

    class RunningBackend(Backend):
        async def submit(self, name):
            self.states[name] = remote.State.RUNNING
            started.set()

    backend = RunningBackend(binding, states)
    owner = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)
    peer = controller.Controller(store, snap, binding, "peer", 1, factory=lambda b: backend, delay=0.01)

    async def exercise():
        task = asyncio.create_task(owner.run())
        await started.wait()
        with pytest.raises(remote.RetryLater):
            await peer.run()
        assert backend.aborted == []
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())


def test_cross_lane_cap_waits_for_terminal(tmp_path):
    store = make_store(tmp_path)
    states: dict[str, remote.State] = {}
    started = []
    ready = asyncio.Event()

    class HeldBackend(Backend):
        async def submit(self, name):
            started.append(name)
            self.states[name] = remote.State.RUNNING
            ready.set()

    def make(lane):
        snap = inputs(lane)
        binding = dynamic.LaneBinding(
            "project",
            "domain",
            1,
            False,
            60,
            "image",
            "",
            "revision",
            snap.tree_uri,
            snap.history_uri,
            "[]",
            "pytest",
        )
        return controller.Controller(
            store, snap, binding, lane, 1, factory=lambda b: HeldBackend(b, states), delay=0.01
        )

    fast, slow = make("fast"), make("slow")

    async def exercise():
        first = asyncio.create_task(fast.run())
        await ready.wait()
        second = asyncio.create_task(slow.run())
        await asyncio.sleep(0.1)
        assert len(started) == 1
        states[started[0]] = remote.State.SUCCEEDED
        await first
        await asyncio.wait_for(second_started(), 5)
        states[started[1]] = remote.State.SUCCEEDED
        await second

    async def second_started():
        while len(started) < 2:
            await asyncio.sleep(0.01)

    asyncio.run(exercise())


@pytest.mark.parametrize("naming", ["build_run_name", "legacy_run_name"])
def test_restart_reattaches_running_attempt(tmp_path, naming):
    # `legacy_run_name`: an attempt an earlier engine started under its 69-character name is still found.
    from flyte_agent_factory import _lane_recovery as recovery

    store = make_store(tmp_path)
    snap = inputs("slow")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    states: dict[str, remote.State] = {}
    backends = []

    def factory(value):
        backend = Backend(value, states)
        backends.append(backend)
        return backend

    run = controller.Controller(store, snap, binding, "owner", 1, factory=factory, delay=0.01)
    args = ("tests", "-q")
    name = getattr(recovery, naming)(recovery.build_attempt_id(snap.request_id, snap.head, snap.lane, 0, 1))
    execution = recovery.RemoteExecution(
        name, "project", "domain", snap.tree_uri, snap.history_uri, args, "pytest", "image"
    )
    assert run.admission.acquire(snap.request_id, snap.head, snap.lane, 0, 1, "owner", execution)
    run.journal.start(0, 1, 1, remote=execution)
    assert run.journal.claim(0, 1, "owner")
    states[name] = remote.State.RUNNING
    run = controller.Controller(store, snap, binding, "owner", 1, factory=factory, delay=0.01, recover=True)

    async def exercise():
        task = asyncio.create_task(run.run())
        await asyncio.sleep(0.1)
        assert not task.done()
        states[name] = remote.State.SUCCEEDED
        assert await task == [{"code": 1}]

    asyncio.run(exercise())
    assert not backends[0].sent


def test_cancel_missing_claim_retains_permit(tmp_path):
    from flyte_agent_factory import _lane_recovery as recovery

    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    started = asyncio.Event()

    class MissingBackend(Backend):
        async def submit(self, name):
            self.sent.append(name)
            self.states[name] = remote.State.UNKNOWN
            started.set()

    backend = MissingBackend(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)

    async def exercise():
        task = asyncio.create_task(run.run())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())
    assert not backend.aborted
    other = recovery.RemoteExecution(
        "other", "project", "domain", snap.tree_uri, snap.history_uri, (), "pytest", "image"
    )
    assert not run.admission.acquire(snap.request_id, snap.head, "slow", 0, 1, "other", other)


def test_success_output_failure_never_submits_replacement(tmp_path):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    states: dict[str, remote.State] = {}
    sent = []

    class LostOutput(Backend):
        async def submit(self, name):
            sent.append(name)
            await super().submit(name)

        async def read_outputs(self, name):
            raise OSError("lost output response")

    run = controller.Controller(
        store, snap, binding, "owner", 1, factory=lambda b: LostOutput(b, states), delay=0.01
    )
    with pytest.raises(remote.RetryLater):
        asyncio.run(run.run())
    assert len(sent) == 1
    reopened = controller.Controller(
        store, snap, binding, "owner", 1, factory=lambda b: Backend(b, states), delay=0.01, recover=True
    )
    assert asyncio.run(reopened.run()) == [{"code": 1}]
    assert len(sent) == 1


def test_recovery_rejects_changed_full_binding(tmp_path):
    from dataclasses import replace

    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    controller.Controller(store, snap, binding, "owner", 1)
    for changed in (
        replace(binding, org="other"),
        replace(binding, cpus=2),
        replace(binding, revision="other"),
        replace(binding, profile="other"),
        replace(binding, runtime_seconds=61),
        replace(binding, definition_fingerprint="other"),
        replace(binding, pytest_args='["other"]'),
    ):
        with pytest.raises(ValueError, match="binding"):
            controller.Controller(store, snap, changed, "owner", 1, recover=True)


def test_blocked_admission_does_not_block_loop_or_authorize_after_deadline(tmp_path, monkeypatch):
    import threading
    from dataclasses import replace
    from types import SimpleNamespace

    store = make_store(tmp_path)
    snap = replace(inputs("fast"), deadline=time.time() + 60)
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    backend = Backend(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)
    acquire = run.admission.acquire
    entered = threading.Event()
    release = threading.Event()

    def blocked(*args):
        entered.set()
        release.wait(5)
        return acquire(*args)

    monkeypatch.setattr(run.admission, "acquire", blocked)

    async def exercise():
        task = asyncio.create_task(run.run())
        assert await asyncio.to_thread(entered.wait, 5)
        monkeypatch.setattr(controller, "time", SimpleNamespace(time=lambda: snap.deadline + 1))
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(remote.RetryLater):
            await task

    asyncio.run(exercise())
    assert not backend.sent
    assert all(a.submission_owner is None for a in run.journal.read().attempts)


def test_integrity_mismatch_is_not_retried(tmp_path):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )

    class Mismatch(Backend):
        async def lookup(self, name):
            raise dynamic.BindingMismatch("run differs")

    run = controller.Controller(
        store, snap, binding, "owner", 1, factory=lambda b: Mismatch(b, {}), delay=0.01
    )
    with pytest.raises(dynamic.BindingMismatch, match="run differs"):
        asyncio.run(run.run())


def test_same_owner_peer_cancellation_does_not_abort(tmp_path):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    started = asyncio.Event()

    class Running(Backend):
        async def submit(self, name):
            self.states[name] = remote.State.RUNNING
            started.set()

    backend = Running(binding, {})
    owner = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)
    peer = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)

    async def exercise():
        first = asyncio.create_task(owner.run())
        await started.wait()
        second = asyncio.create_task(peer.run())
        await asyncio.sleep(0.1)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        assert not backend.aborted
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert len(backend.aborted) == 1

    asyncio.run(exercise())


def test_exception_cleans_owned_run_without_cancelling_journal(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )

    class Broken(Backend):
        async def submit(self, name):
            self.states[name] = remote.State.RUNNING

    backend = Broken(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)
    # Fail once; cleanup must still be able to observe and abort the run.
    calls = 0

    async def fail_once(name):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TypeError("lookup failed")
        return await Backend.lookup(backend, name)

    monkeypatch.setattr(backend, "lookup", fail_once)
    with pytest.raises(TypeError, match="lookup failed"):
        asyncio.run(run.run())
    assert len(backend.aborted) == 1
    assert run.journal.read().status == "ACTIVE"


def test_failed_cancel_journal_still_cleans_run(tmp_path, monkeypatch):
    from dataclasses import replace

    from flyte_agent_factory import _lane_shards

    store = make_store(tmp_path)
    snap = inputs("fast")
    shards = (("tests/a.py",), ("tests/b.py",))
    plan = LanePlan(
        shards,
        tuple(tuple(args) for args in _lane_shards.build_shard_args(shards)),
        (1.0, 1.0),
        ("tests",),
        "fast",
        2,
        1.0,
    )
    snap = replace(snap, plan=plan)
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    started = asyncio.Event()

    class Running(Backend):
        async def submit(self, name):
            self.states[name] = remote.State.RUNNING
            if len(self.states) == 2:
                started.set()

    backend = Running(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 2, factory=lambda b: backend, delay=0.01)

    def fail(reason):
        raise OSError("journal unavailable")

    monkeypatch.setattr(run.journal, "begin_cancel", fail)

    async def exercise():
        task = asyncio.create_task(run.run())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())
    assert len(backend.aborted) == 2


def test_delayed_create_after_cancellation_retains_permit(tmp_path):
    from flyte_agent_factory import _lane_recovery as recovery

    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    started = asyncio.Event()
    complete = asyncio.Event()

    class Delayed(Backend):
        async def submit(self, name):
            async def create():
                await complete.wait()
                self.states[name] = remote.State.RUNNING

            asyncio.create_task(create())
            started.set()
            await asyncio.Event().wait()

    backend = Delayed(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)

    async def exercise():
        task = asyncio.create_task(run.run())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        complete.set()
        await asyncio.sleep(0)
        assert list(backend.states.values()) == [remote.State.RUNNING]

    asyncio.run(exercise())
    assert not backend.aborted
    other = recovery.RemoteExecution(
        "other", "project", "domain", snap.tree_uri, snap.history_uri, (), "pytest", "image"
    )
    assert not run.admission.acquire(snap.request_id, snap.head, "slow", 0, 1, "other", other)


def test_a_submit_slower_than_a_remote_call_still_creates_its_run(tmp_path, monkeypatch):
    """A submit builds and uploads the code bundle after its claim, over 10 s on a loaded pod. Cut off at the
    per-call cap, the claimed run was unknown rather than absent, and the shard waited out the lane."""
    monkeypatch.setattr(controller, "CALL_CAP_S", 0.05)
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    claimed = set()

    class SlowSubmit(Backend):
        async def lookup(self, name):
            if name in claimed and name not in self.states:
                return remote.Observation(remote.State.UNKNOWN)
            return await super().lookup(name)

        async def submit(self, name):
            claimed.add(name)
            await asyncio.sleep(0.5)  # ten times the cap: the bundle, not the create call
            await super().submit(name)

    backend = SlowSubmit(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)
    assert asyncio.run(run.run()) == [{"code": 1}]
    assert len(backend.sent) == 1


def test_deadline_cleans_running_owned_attempt(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    expired = False

    class Running(Backend):
        async def submit(self, name):
            nonlocal expired
            self.states[name] = remote.State.RUNNING
            expired = True

    backend = Running(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)
    left = run._read_seconds_left

    async def deadline():
        return 0 if expired else await left()

    monkeypatch.setattr(run, "_read_seconds_left", deadline)
    with pytest.raises(remote.RetryLater, match="unresolved"):
        asyncio.run(run.run())
    assert len(backend.aborted) == 1
    assert run.journal.read().status == "ACTIVE"


@pytest.mark.parametrize("outcome", ["aborted", "succeeded", "unconfirmed"])
def test_queued_timeout_confirms_before_reporting(tmp_path, monkeypatch, outcome):
    from datetime import timedelta

    monkeypatch.setattr(permit, "ON_DEMAND_QUEUE_BOUND", timedelta(seconds=0))
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )

    class QueuedBackend(Backend):
        async def submit(self, name):
            self.states[name] = remote.State.RUNNING

        async def lookup(self, name):
            state = self.states.get(name, remote.State.NEVER_CREATED)
            return remote.Observation(state, queued=state == remote.State.RUNNING)

        async def abort(self, name):
            self.aborted.append(name)
            if outcome != "unconfirmed":
                self.states[name] = remote.State(outcome)

    backend = QueuedBackend(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01)
    if outcome == "succeeded":
        assert asyncio.run(run.run()) == [{"code": 1}]
    else:
        with pytest.raises(remote.RetryLater) as exc:
            asyncio.run(run.run())
        assert exc.value.cleanup_confirmed == (outcome == "aborted")
        if outcome == "aborted":
            assert "CPU" in str(exc.value) and "memory" in str(exc.value)
        else:
            assert run.journal.read().attempts[0].charged is None
    assert len(backend.aborted) == 1
    assert run.journal.read().attempts[0].cancel_requested


def test_queued_restart_does_not_gain_abort_authority(tmp_path, monkeypatch):
    from datetime import timedelta

    monkeypatch.setattr(permit, "ON_DEMAND_QUEUE_BOUND", timedelta(seconds=0))
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    backend = Backend(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01)
    execution = recovery.RemoteExecution(
        recovery.build_run_name(recovery.build_attempt_id(snap.request_id, snap.head, snap.lane, 0, 1)),
        binding.project,
        binding.domain,
        binding.tree_uri,
        binding.history_uri,
        ("tests", "-q"),
        binding.mode,
        binding.image,
    )
    run.journal.start(0, 1, 1, remote=execution)
    assert run.journal.claim(0, 1, "owner")
    queued_since = run.journal.observe_queue(0, 1, queued=True).queued_since
    backend.states[execution.name] = remote.State.RUNNING

    async def lookup(name):
        return remote.Observation(remote.State.RUNNING, queued=True)

    monkeypatch.setattr(backend, "lookup", lookup)
    reopened = controller.Controller(
        store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01, recover=True
    )
    with pytest.raises(remote.RetryLater) as exc:
        asyncio.run(reopened.run())
    assert not exc.value.cleanup_confirmed and not backend.aborted
    assert reopened.journal.read().attempts[0].charged is None
    assert reopened.journal.read().attempts[0].queued_since == queued_since


def test_same_owner_queued_peer_does_not_abort(tmp_path, monkeypatch):
    from datetime import timedelta

    monkeypatch.setattr(permit, "ON_DEMAND_QUEUE_BOUND", timedelta(seconds=0.1))
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    started = asyncio.Event()
    release = asyncio.Event()

    class QueuedBackend(Backend):
        async def submit(self, name):
            self.states[name] = remote.State.RUNNING
            started.set()
            await release.wait()

        async def lookup(self, name):
            return remote.Observation(remote.State.RUNNING, queued=True)

    backend = QueuedBackend(binding, {})
    owner = controller.Controller(store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01)
    peer = controller.Controller(store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01)

    async def exercise():
        task = asyncio.create_task(owner.run())
        await started.wait()
        with pytest.raises(remote.RetryLater) as exc:
            await peer.run()
        assert not exc.value.cleanup_confirmed and not backend.aborted
        assert not owner.journal.read().attempts[0].cancel_requested
        release.set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())


def test_queue_abort_does_not_prove_never_started(tmp_path, monkeypatch):
    from datetime import timedelta

    monkeypatch.setattr(permit, "ON_DEMAND_QUEUE_BOUND", timedelta(seconds=0))
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )

    class StartedBetweenPolls(Backend):
        async def submit(self, name):
            self.states[name] = remote.State.RUNNING

        async def lookup(self, name):
            state = self.states[name]
            return remote.Observation(state, queued=state == remote.State.RUNNING)

    backend = StartedBetweenPolls(binding, {})
    run = controller.Controller(make_store(tmp_path), snap, binding, "owner", 1, factory=lambda _: backend)
    with pytest.raises(remote.RetryLater, match="execution history unknown") as exc:
        asyncio.run(run.run())
    assert exc.value.cleanup_confirmed


def test_queue_cleanup_continues_after_deadline(tmp_path, monkeypatch):
    from datetime import timedelta

    monkeypatch.setattr(permit, "ON_DEMAND_QUEUE_BOUND", timedelta(seconds=0))
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    expired = False

    class DeadlineBackend(Backend):
        async def submit(self, name):
            self.states[name] = remote.State.RUNNING

        async def lookup(self, name):
            state = self.states[name]
            return remote.Observation(state, queued=state == remote.State.RUNNING)

        async def abort(self, name):
            nonlocal expired
            expired = True
            await super().abort(name)

    backend = DeadlineBackend(binding, {})
    run = controller.Controller(make_store(tmp_path), snap, binding, "owner", 1, factory=lambda _: backend)
    left = run._read_seconds_left

    async def deadline():
        return 0 if expired else await left()

    monkeypatch.setattr(run, "_read_seconds_left", deadline)
    with pytest.raises(remote.RetryLater, match="execution history unknown") as exc:
        asyncio.run(run.run())
    assert exc.value.cleanup_confirmed
    assert run.journal.read().attempts[0].charged == 1


def test_spot_queue_timeout_retries_on_demand_and_recovers_binding(tmp_path):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        True,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    states = {}
    sent = []

    class TimedOut(Backend):
        async def submit(self, name):
            sent.append((name, self.binding.interruptible))
            states[name] = remote.State.FAILED if self.binding.interruptible else remote.State.SUCCEEDED

        async def lookup(self, name):
            state = states.get(name, remote.State.NEVER_CREATED)
            failure = remote.Failure.QUEUE_TIMEOUT if state == remote.State.FAILED else remote.Failure.UNKNOWN
            return remote.Observation(state, failure=failure)

    def factory(b):
        return TimedOut(b, states)

    run = controller.Controller(store, snap, binding, "owner", 1, factory=factory, delay=0.01)
    assert asyncio.run(run.run()) == [{"code": 1}]
    assert [spot for _, spot in sent] == [True, False]
    assert sent[0][0] != sent[1][0]
    reopened = controller.Controller(
        store, snap, binding, "owner", 1, factory=factory, delay=0.01, recover=True
    )
    assert asyncio.run(reopened.run()) == [{"code": 1}]
    assert len(sent) == 2
    assert all(a.remote.binding for a in reopened.journal.read().attempts)


def test_recovery_uses_saved_on_demand_definition(tmp_path, monkeypatch):
    from dataclasses import replace

    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        True,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
        definition_fingerprint="spot-v1",
    )
    states = {}
    sent = []
    definition = "v1"

    def capture(self):
        fingerprint = ("spot-" if self.interruptible else "demand-") + definition
        if self.definition_fingerprint and self.definition_fingerprint != fingerprint:
            raise dynamic.BindingMismatch("definition changed")
        return replace(self, definition_fingerprint=fingerprint)

    monkeypatch.setattr(dynamic.LaneBinding, "capture_definition", capture)

    class TimedOut(Backend):
        async def submit(self, name):
            sent.append(name)
            states[name] = remote.State.FAILED if self.binding.interruptible else remote.State.SUCCEEDED

        async def lookup(self, name):
            state = states.get(name, remote.State.NEVER_CREATED)
            return remote.Observation(
                state,
                failure=remote.Failure.QUEUE_TIMEOUT
                if state == remote.State.FAILED
                else remote.Failure.UNKNOWN,
            )

    def factory(b):
        return TimedOut(b, states)

    run = controller.Controller(store, snap, binding, "owner", 1, factory=factory, delay=0.01)
    assert asyncio.run(run.run()) == [{"code": 1}]
    definition = "v2"
    reopened = controller.Controller(
        store, snap, binding, "owner", 1, factory=factory, delay=0.01, recover=True
    )
    assert asyncio.run(reopened.run()) == [{"code": 1}]
    assert len(sent) == 2


def test_restart_after_on_demand_create_loses_reply_does_not_resubmit(tmp_path):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        True,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    states = {}
    sent = []
    started = asyncio.Event()

    class LostCreate(Backend):
        async def submit(self, name):
            sent.append((name, self.binding.interruptible))
            if self.binding.interruptible:
                states[name] = remote.State.FAILED
            else:
                states[name] = remote.State.UNKNOWN
                started.set()
                raise OSError("create response lost")

        async def lookup(self, name):
            state = states.get(name, remote.State.NEVER_CREATED)
            return remote.Observation(
                state,
                failure=remote.Failure.QUEUE_TIMEOUT
                if state == remote.State.FAILED
                else remote.Failure.UNKNOWN,
            )

    def factory(b):
        return LostCreate(b, states)

    run = controller.Controller(store, snap, binding, "owner", 1, factory=factory, delay=0.01)

    async def exercise():
        task = asyncio.create_task(run.run())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        states[sent[-1][0]] = remote.State.SUCCEEDED
        reopened = controller.Controller(
            store, snap, binding, "owner", 1, factory=factory, delay=0.01, recover=True
        )
        assert await reopened.run() == [{"code": 1}]

    asyncio.run(exercise())
    assert [spot for _, spot in sent] == [True, False]


@pytest.mark.parametrize("terminal", [True, False])
@pytest.mark.parametrize("reports", [True, False])
def test_expired_restart_reconciles_claimed_attempt(tmp_path, monkeypatch, terminal, reports):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    started = asyncio.Event()

    class RunningBackend(Backend):
        async def submit(self, name):
            self.sent.append(name)
            self.states[name] = remote.State.RUNNING
            started.set()

        async def abort(self, name):
            self.aborted.append(name)
            if terminal:
                self.states[name] = remote.State.ABORTED

    backend = RunningBackend(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01)

    async def exercise():
        task = asyncio.create_task(run.run())
        await started.wait()
        return task

    # Seed the durable state through a real submission, leaving cleanup unconfirmed.
    async def seed():
        task = await exercise()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    # The first abort must leave the run live for the restart to reconcile.
    terminal_on_restart = terminal
    terminal = False
    asyncio.run(seed())
    terminal = terminal_on_restart
    backend.aborted.clear()
    reopened = controller.Controller(
        store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01, recover=True
    )

    async def expired():
        return 0

    monkeypatch.setattr(reopened, "_read_seconds_left", expired)
    if reports:
        result = asyncio.run(reopened.run(reports=True))
        assert result[0].problem == "infrastructure"
    else:
        with pytest.raises(remote.RetryLater):
            asyncio.run(reopened.run(reports=False))
    assert len(backend.sent) == 1
    assert len(backend.aborted) == 1
    attempt = reopened.journal.read().attempts[0]
    assert (attempt.charged is not None) == terminal
    assert (
        reopened.admission.acquire(
            snap.request_id,
            snap.head,
            "slow",
            0,
            1,
            "other",
            recovery.RemoteExecution("other", "project", "domain", "tree", "history", (), "pytest", "image"),
        )
        == terminal
    )


def test_expired_restart_releases_permit_after_interrupted_terminal_settlement(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    backend = Backend(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01)

    def interrupted(*args, **kwargs):
        raise OSError("release interrupted")

    monkeypatch.setattr(run.admission, "release", interrupted)
    with pytest.raises(OSError, match="release interrupted"):
        asyncio.run(run.run())
    assert run.journal.read().attempts[0].charged == 1
    reopened = controller.Controller(
        store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01, recover=True
    )

    async def expired():
        return 0

    monkeypatch.setattr(reopened, "_read_seconds_left", expired)
    with pytest.raises(remote.RetryLater):
        asyncio.run(reopened.run())
    assert reopened.admission.acquire(
        snap.request_id,
        snap.head,
        "slow",
        0,
        1,
        "other",
        recovery.RemoteExecution("other", "project", "domain", "tree", "history", (), "pytest", "image"),
    )
    assert len(backend.sent) == 1


@pytest.mark.parametrize("state", [remote.State.SUCCEEDED, remote.State.NEVER_CREATED])
@pytest.mark.parametrize("reports", [True, False])
def test_expired_restart_reconciles_admission_without_journal(tmp_path, monkeypatch, state, reports):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    run = controller.Controller(store, snap, binding, "owner", 1, delay=0.01)
    saved = run._build_binding(0, reports=reports)
    name = recovery.build_run_name(recovery.build_attempt_id(snap.request_id, snap.head, snap.lane, 0, 1))
    execution = recovery.RemoteExecution(
        name,
        saved.project,
        saved.domain,
        saved.tree_uri,
        saved.history_uri,
        tuple(json.loads(saved.pytest_args)),
        saved.mode,
        saved.image,
        saved.serialize("binding"),
    )
    assert run.admission.acquire(snap.request_id, snap.head, snap.lane, 0, 1, "owner", execution)
    backend = Backend(saved, {name: state})
    reopened = controller.Controller(
        store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01, recover=True
    )

    async def expired():
        return 0

    monkeypatch.setattr(reopened, "_read_seconds_left", expired)
    if reports:
        asyncio.run(reopened.run(reports=True))
    else:
        with pytest.raises(remote.RetryLater):
            asyncio.run(reopened.run())
    other = recovery.RemoteExecution("other", "project", "domain", "tree", "history", (), "pytest", "image")
    assert reopened.admission.acquire(snap.request_id, snap.head, "slow", 0, 1, "other", other) == (
        state == remote.State.SUCCEEDED
    )
    assert not backend.sent


def test_cancelled_admission_thread_commits_after_controller_exits(tmp_path, monkeypatch):
    import threading

    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    backend = Backend(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01)
    acquire = run.admission.acquire
    entered, proceed, committed = threading.Event(), threading.Event(), threading.Event()

    def blocked(*args):
        entered.set()
        proceed.wait(5)
        try:
            return acquire(*args)
        finally:
            committed.set()

    monkeypatch.setattr(run.admission, "acquire", blocked)

    async def exercise():
        task = asyncio.create_task(run.run())
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        proceed.set()
        assert await asyncio.to_thread(committed.wait, 5)

    asyncio.run(exercise())
    attempt = run.journal.read().attempts[0]
    assert attempt.submission_owner is None
    assert not backend.sent
    backend.states[attempt.remote.name] = remote.State.SUCCEEDED
    reopened = controller.Controller(
        store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01, recover=True
    )

    async def expired():
        return 0

    monkeypatch.setattr(reopened, "_read_seconds_left", expired)
    with pytest.raises(remote.RetryLater):
        asyncio.run(reopened.run())
    other = recovery.RemoteExecution("other", "project", "domain", "tree", "history", (), "pytest", "image")
    assert reopened.admission.acquire(snap.request_id, snap.head, "slow", 0, 1, "other", other)


@pytest.mark.parametrize("failure", range(1, 7))
@pytest.mark.parametrize("after", [False, True])
def test_initialization_recovers_after_each_object_write(tmp_path, failure, after):
    from flyte_agent_factory import _state_bucket, _state_volume

    class FailingAdapter(_state_volume.VolumeAdapter):
        remaining = failure

        def _fail(self, path, operation):
            if not path.startswith("state/"):
                return operation()
            self.remaining -= 1
            if self.remaining == 0 and not after:
                raise OSError("interrupted write")
            result = operation()
            if self.remaining == 0:
                raise OSError("interrupted write")
            return result

        def create(self, path, body):
            return self._fail(path, lambda: super(FailingAdapter, self).create(path, body))

        def replace(self, path, body, tag):
            return self._fail(path, lambda: super(FailingAdapter, self).replace(path, body, tag))

    adapter = FailingAdapter(tmp_path)
    store = _state_bucket.BucketStore(adapter)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    with pytest.raises(OSError, match="interrupted"):
        controller.Controller(store, snap, binding, "owner", 1)
    adapter.remaining = 100
    run = controller.Controller(store, snap, binding, "owner", 1, recover=after or failure > 1)
    assert run.journal.read().plan.run_id == snap.request_id


def test_concurrent_initialization_and_missing_ready_record(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from flyte_agent_factory import _state_volume

    store = _state_volume.open_store(str(tmp_path))
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        controllers = list(
            pool.map(lambda _: controller.Controller(store, snap, binding, "owner", 1), range(4))
        )
    assert len({item.journal.read().deadline for item in controllers}) == 1
    store.write({controllers[0].journal.key: None}, "simulate missing journal")
    with pytest.raises(ValueError, match="missing"):
        controller.Controller(store, snap, binding, "owner", 1, recover=True)


def test_expired_unclaimed_admission_is_reclaimed_on_restart(tmp_path, monkeypatch):
    from types import SimpleNamespace

    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    backend = Backend(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01)
    acquire = run.admission.acquire

    def expire(*args):
        result = acquire(*args)
        monkeypatch.setattr(controller, "time", SimpleNamespace(time=lambda: snap.deadline + 1))
        return result

    monkeypatch.setattr(run.admission, "acquire", expire)
    with pytest.raises(remote.RetryLater):
        asyncio.run(run.run())
    reopened = controller.Controller(
        store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01, recover=True
    )
    with pytest.raises(remote.RetryLater):
        asyncio.run(reopened.run())
    other = recovery.RemoteExecution("other", "project", "domain", "tree", "history", (), "pytest", "image")
    assert reopened.admission.acquire(snap.request_id, snap.head, "slow", 0, 1, "other", other)
    assert not backend.sent


@pytest.mark.parametrize("claim_first", [False, True])
def test_reclaim_and_claim_are_serialized_by_journal(tmp_path, claim_first):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    run = controller.Controller(store, snap, binding, "owner", 1)
    execution = recovery.RemoteExecution(
        "name", "project", "domain", "tree", "history", (), "pytest", "image"
    )
    run.journal.start(0, 1, 1, remote=execution)
    assert run.admission.acquire(snap.request_id, snap.head, snap.lane, 0, 1, "owner", execution)
    if claim_first:
        assert run.journal.claim(0, 1, "owner")
    run.admission.reclaim_unclaimed(run.journal, 0, 1, "owner", execution)
    if not claim_first:
        with pytest.raises(ValueError, match="finished"):
            run.journal.claim(0, 1, "owner")
    other = recovery.RemoteExecution("other", "project", "domain", "tree", "history", (), "pytest", "image")
    assert run.admission.acquire(snap.request_id, snap.head, "slow", 0, 1, "other", other) is not claim_first


def test_cancelled_late_acquire_is_reclaimed_without_remote_evidence(tmp_path, monkeypatch):
    import threading

    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    backend = Backend(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda _: backend, delay=0.01)
    acquire = run.admission.acquire
    entered, proceed, finished = threading.Event(), threading.Event(), threading.Event()
    original = run._acquire

    def blocked(*args):
        entered.set()
        proceed.wait(5)
        return acquire(*args)

    def wrapped(*args):
        try:
            return original(*args)
        finally:
            finished.set()

    monkeypatch.setattr(run.admission, "acquire", blocked)
    monkeypatch.setattr(run, "_acquire", wrapped)

    async def exercise():
        task = asyncio.create_task(run.run())
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        proceed.set()
        assert await asyncio.to_thread(finished.wait, 5)

    asyncio.run(exercise())
    reopened = controller.Controller(
        store, snap, binding, "owner", 1, factory=lambda _: backend, recover=True
    )
    other = recovery.RemoteExecution("other", "project", "domain", "tree", "history", (), "pytest", "image")
    assert reopened.admission.acquire(snap.request_id, snap.head, "slow", 0, 1, "other", other)
    assert not backend.sent


def test_concurrent_claim_and_reclaim_do_not_release_claimed_attempt(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )
    run = controller.Controller(store, snap, binding, "owner", 1)
    execution = recovery.RemoteExecution(
        "name", "project", "domain", "tree", "history", (), "pytest", "image"
    )
    run.journal.start(0, 1, 1, remote=execution)
    assert run.admission.acquire(snap.request_id, snap.head, snap.lane, 0, 1, "owner", execution)
    barrier = Barrier(2)

    def claim():
        barrier.wait()
        try:
            return run.journal.claim(0, 1, "owner")
        except ValueError as exc:
            assert "finished" in str(exc)
            return False

    def reclaim():
        barrier.wait()
        run.admission.reclaim_unclaimed(run.journal, 0, 1, "owner", execution)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claim_result = pool.submit(claim)
        reclaim_result = pool.submit(reclaim)
        claimed = claim_result.result()
        reclaim_result.result()
    other = recovery.RemoteExecution("other", "project", "domain", "tree", "history", (), "pytest", "image")
    assert run.admission.acquire(snap.request_id, snap.head, "slow", 0, 1, "other", other) is not claimed


def _plain_binding(snap):
    return dynamic.LaneBinding(
        "project",
        "domain",
        1,
        False,
        60,
        "image",
        "",
        "revision",
        snap.tree_uri,
        snap.history_uri,
        "[]",
        "pytest",
    )


def test_a_failed_submit_fails_the_shard_with_its_error_not_at_the_deadline(tmp_path, monkeypatch):
    """A submit that raised, with Flyte never learning of the child, ends the shard after the grace with the
    submit's error rather than waiting out the lane. It is not resubmitted: that create may still land."""
    monkeypatch.setattr(controller, "SUBMIT_GRACE_S", 0.05)
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = _plain_binding(snap)

    class RefusedSubmit(Backend):
        async def lookup(self, name):
            return remote.Observation(self.states.get(name, remote.State.UNKNOWN))

        async def submit(self, name):
            self.sent.append(name)
            raise ConnectionError("upload refused")

    backend = RefusedSubmit(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)
    started = time.monotonic()
    with pytest.raises(remote.RetryLater) as raised:
        asyncio.run(run.run())
    assert time.monotonic() - started < 10
    assert "submitting child action" in str(raised.value)
    assert "ConnectionError: upload refused" in str(raised.value)
    assert len(backend.sent) == 1


def test_a_submit_that_raised_but_reached_flyte_still_completes(tmp_path, monkeypatch):
    """The error can come back after the create landed: a child Flyte then shows is followed as usual."""
    monkeypatch.setattr(controller, "SUBMIT_GRACE_S", 5.0)
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = _plain_binding(snap)

    class LateReply(Backend):
        async def lookup(self, name):
            return remote.Observation(self.states.get(name, remote.State.UNKNOWN))

        async def submit(self, name):
            await super().submit(name)
            raise TimeoutError("reply lost")

    backend = LateReply(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)
    assert asyncio.run(run.run()) == [{"code": 1}]
    assert len(backend.sent) == 1 and not backend.aborted


def test_intermittent_lookup_failures_keep_the_queue_bound_on_time(tmp_path, monkeypatch):
    """Every other lookup fails. The queued time seen so far survives each failure, so the launcher's own
    bound still fires (OSS Flyte never enforces one) and the shard ends as no capacity, not at the end."""
    from datetime import timedelta

    monkeypatch.setattr(permit, "ON_DEMAND_QUEUE_BOUND", timedelta(seconds=0.3))
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = _plain_binding(snap)
    lookups = 0

    class FlakyQueued(Backend):
        async def submit(self, name):
            self.sent.append(name)
            self.states[name] = remote.State.RUNNING

        async def lookup(self, name):
            nonlocal lookups
            lookups += 1
            if self.states.get(name) == remote.State.ABORTED:
                return remote.Observation(remote.State.ABORTED)
            if lookups % 2 == 0:
                raise ConnectionError("lookup dropped")
            return remote.Observation(remote.State.RUNNING, queued=True)

    backend = FlakyQueued(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.05)
    started = time.monotonic()
    with pytest.raises(remote.RetryLater) as raised:
        asyncio.run(asyncio.wait_for(run.run(), 20))
    elapsed = time.monotonic() - started
    assert "no capacity" in str(raised.value)
    assert elapsed < 5, elapsed
    assert lookups >= 4  # failures happened while the bound was running
    assert backend.aborted == backend.sent


def test_a_run_name_fits_flytes_thirty_characters_and_is_stable():
    from flyte_agent_factory import _lane_recovery as recovery

    first = recovery.build_attempt_id("request", "a" * 40, "slow", 0, 1)
    second = recovery.build_attempt_id("request", "a" * 40, "slow", 0, 2)
    name = recovery.build_run_name(first)
    assert len(name) == 30 and name.startswith("lane-") and first.startswith(name[len("lane-") :])
    assert name == recovery.build_run_name(first) != recovery.build_run_name(second)


def test_a_slow_state_store_does_not_time_out_a_fast_backend(tmp_path, monkeypatch):
    """The cap covers Flyte only: store reads that outlast it (the claim check, the journal) run outside."""
    monkeypatch.setattr(controller, "CALL_CAP_S", 0.2)
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = _plain_binding(snap)

    class SlowClaims(Backend):
        async def prepare(self, name):
            await asyncio.sleep(0.5)  # the claim check's state-store read, behind a busy lock

    backend = SlowClaims(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)
    read = run.journal.read

    def slow_read():
        time.sleep(0.5)
        return read()

    monkeypatch.setattr(run.journal, "read", slow_read)
    assert asyncio.run(run.run()) == [{"code": 1}]


def _count_fresh_reads_over(tmp_path, monkeypatch, polls):
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = _plain_binding(snap)
    fresh_reads = 0
    read = store.read

    def counting_read(key, *, fresh=False):
        nonlocal fresh_reads
        fresh_reads += fresh
        return read(key, fresh=fresh)

    monkeypatch.setattr(store, "read", counting_read)
    lookups = 0

    class Polled(Backend):
        async def lookup(self, name):
            nonlocal lookups
            if self.states.get(name) is None:
                return remote.Observation(remote.State.NEVER_CREATED)
            lookups += 1
            if lookups <= polls:
                return remote.Observation(remote.State.RUNNING)
            return remote.Observation(remote.State.SUCCEEDED)

        async def submit(self, name):
            self.states[name] = remote.State.RUNNING

    backend = Polled(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)
    assert asyncio.run(run.run()) == [{"code": 1}]
    assert lookups == polls + 1
    return fresh_reads


def test_fresh_reads_do_not_grow_with_the_number_of_polls(tmp_path, monkeypatch):
    few = _count_fresh_reads_over(tmp_path / "few", monkeypatch, 2)
    many = _count_fresh_reads_over(tmp_path / "many", monkeypatch, 12)
    assert many == few


def test_slow_polls_still_credit_the_queue_bound_by_elapsed_time(tmp_path, monkeypatch):
    """Each poll takes 0.5 s of real time, which this clock shows as 50 s. The queue bound is 120 s of it: the
    queued time between two polls counts in full, so the bound fires on the third poll, not after the twelve
    polls that crediting at most 10 s a poll needed."""
    from datetime import timedelta
    from types import SimpleNamespace

    scale = 100
    monkeypatch.setattr(
        controller, "time", SimpleNamespace(time=time.time, monotonic=lambda: time.monotonic() * scale)
    )
    monkeypatch.setattr(permit, "ON_DEMAND_QUEUE_BOUND", timedelta(seconds=120))
    store = make_store(tmp_path)
    snap = inputs("fast")
    binding = _plain_binding(snap)

    class Queued(Backend):
        async def submit(self, name):
            self.sent.append(name)
            self.states[name] = remote.State.RUNNING

        async def lookup(self, name):
            if self.states.get(name) == remote.State.ABORTED:
                return remote.Observation(remote.State.ABORTED)
            await asyncio.sleep(0.5)  # a poll held up by the state store's lock
            return remote.Observation(remote.State.RUNNING, queued=True)

    backend = Queued(binding, {})
    run = controller.Controller(store, snap, binding, "owner", 1, factory=lambda b: backend, delay=0.01)
    started = time.monotonic()
    with pytest.raises(remote.RetryLater) as raised:
        asyncio.run(asyncio.wait_for(run.run(), 30))
    assert "no capacity" in str(raised.value)
    assert time.monotonic() - started < 4
    assert backend.aborted == backend.sent
