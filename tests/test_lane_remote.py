import asyncio

import pytest

from flyte_agent_factory._lane_remote import (
    Observation,
    RecoveryPolicy,
    RetryLater,
    State,
    recover_shard,
)


class Backend:
    def __init__(self, observations, outputs=(1, "failure", "xml")):
        self.observations = iter(observations)
        self.last = observations[-1]
        self.result = outputs
        self.submissions = 0
        self.aborts = 0

    async def lookup(self, name):
        item = next(self.observations, self.last)
        if isinstance(item, Exception):
            raise item
        return item

    async def submit(self, name):
        self.submissions += 1

    async def read_outputs(self, name):
        return self.result

    async def abort(self, name):
        self.aborts += 1


POLICY = RecoveryPolicy(attempts=3, delay=0, rpc_timeout=1, cleanup_attempts=2)


def run(backend):
    return asyncio.run(recover_shard("shard-1", backend, policy=POLICY))


def test_running_reattaches_and_returns_failed_test_output():
    backend = Backend([Observation(State.RUNNING), Observation(State.SUCCEEDED)])
    assert run(backend) == (1, "failure", "xml")
    assert backend.submissions == 0


def test_fenced_never_created_submits_once():
    backend = Backend([Observation(State.NEVER_CREATED), Observation(State.SUCCEEDED)])
    assert run(backend)[0] == 1
    assert backend.submissions == 1


def test_ambiguous_submission_never_submits_again():
    class Ambiguous(Backend):
        async def submit(self, name):
            self.submissions += 1
            raise OSError("lost response")

    backend = Ambiguous([Observation(State.NEVER_CREATED), Observation(State.UNKNOWN)])
    with pytest.raises(RetryLater) as exc:
        run(backend)
    assert backend.submissions == 1
    assert not exc.value.cleanup_confirmed


def test_infrastructure_errors_are_retried_and_exhaustion_aborts_and_confirms():
    backend = Backend(
        [
            OSError("offline"),
            Observation(State.RUNNING),
            Observation(State.RUNNING),
            Observation(State.RUNNING),
            Observation(State.ABORTED),
        ]
    )
    with pytest.raises(RetryLater) as exc:
        run(backend)
    assert backend.aborts == 1
    assert exc.value.cleanup_confirmed


def test_terminal_infrastructure_failure_is_not_a_test_result():
    backend = Backend([Observation(State.FAILED)])
    with pytest.raises(RetryLater) as exc:
        run(backend)
    assert exc.value.cleanup_confirmed
    assert backend.aborts == 0


def test_flyte_backend_uses_named_run_and_treats_not_found_as_unknown(monkeypatch):
    from types import SimpleNamespace

    from connectrpc.code import Code
    from connectrpc.errors import ConnectError
    from flyte import remote

    from flyte_agent_factory._lane_remote import FlyteBackend

    names = []

    async def get(*, name):
        names.append(name)
        raise ConnectError(Code.NOT_FOUND, "missing")

    monkeypatch.setattr(remote, "Run", SimpleNamespace(get=SimpleNamespace(aio=get)))
    assert asyncio.run(FlyteBackend().lookup("shard-1")) == Observation(State.UNKNOWN)
    assert names == ["shard-1"]


def test_flyte_backend_reads_outputs_and_confirms_abort(monkeypatch):
    from types import SimpleNamespace

    from flyte import remote
    from flyte.models import ActionPhase

    from flyte_agent_factory._lane_remote import FlyteBackend

    calls = []

    async def get(*, name):
        calls.append(name)
        return run

    async def outputs():
        return SimpleNamespace(named_outputs={"code": "1"})

    async def abort(*, reason):
        calls.append(reason)

    run = SimpleNamespace(
        phase=ActionPhase.RUNNING,
        outputs=SimpleNamespace(aio=outputs),
        abort=SimpleNamespace(aio=abort),
    )
    monkeypatch.setattr(remote, "Run", SimpleNamespace(get=SimpleNamespace(aio=get)))
    backend = FlyteBackend()
    assert asyncio.run(backend.lookup("shard-1")) == Observation(State.RUNNING)
    assert asyncio.run(backend.read_outputs("shard-1")) == {"code": "1"}
    asyncio.run(backend.abort("shard-1"))
    assert calls == ["shard-1", "shard-1", "shard-1", "Shard recovery exhausted"]


def test_flyte_claim_is_write_ahead_and_survives_lost_response(monkeypatch):
    from types import SimpleNamespace

    import flyte
    from connectrpc.code import Code
    from connectrpc.errors import ConnectError
    from flyte import remote

    from flyte_agent_factory._lane_remote import FlyteBackend, Submission

    class Claims:
        binding: str | None = None

        async def read(self, name, *, fresh=True):
            return self.binding

        async def claim(self, name, binding):
            if self.binding is not None:
                return False
            self.binding = binding
            return True

    claims = Claims()
    sent = []
    submission = Submission("project", "domain", "task", "version", {"arg": "value"})
    monkeypatch.setattr("flyte_agent_factory._lane_remote._check_namespace", lambda submission: None)

    async def get(*, name):
        raise ConnectError(Code.NOT_FOUND, "missing")

    async def submit(task, **inputs):
        assert claims.binding is not None
        sent.append((task, inputs))
        raise OSError("response lost")

    monkeypatch.setattr(remote, "Run", SimpleNamespace(get=SimpleNamespace(aio=get)))
    monkeypatch.setattr(remote, "Task", SimpleNamespace(get=lambda **kwargs: kwargs))
    monkeypatch.setattr(
        flyte, "with_runcontext", lambda **kwargs: SimpleNamespace(run=SimpleNamespace(aio=submit))
    )
    backend = FlyteBackend(submission, claims)
    with pytest.raises(RetryLater):
        run(backend)
    with pytest.raises(RetryLater):
        run(FlyteBackend(submission, claims))
    assert len(sent) == 1


def test_flyte_concurrent_claim_and_owned_terminal_output(monkeypatch):
    from types import SimpleNamespace

    import flyte
    from flyte import remote

    from flyte_agent_factory._lane_remote import FlyteBackend, Submission

    class Claims:
        binding: str | None = None

        async def read(self, name, *, fresh=True):
            return self.binding

        async def claim(self, name, binding):
            if self.binding is not None:
                return False
            self.binding = binding
            return True

    claims = Claims()
    sent = []
    submission = Submission("project", "domain", "task", "version", {"arg": "value"})
    monkeypatch.setattr("flyte_agent_factory._lane_remote._check_namespace", lambda submission: None)

    async def submit(task, **inputs):
        sent.append(inputs)

    monkeypatch.setattr(remote, "Task", SimpleNamespace(get=lambda **kwargs: kwargs))
    monkeypatch.setattr(
        flyte, "with_runcontext", lambda **kwargs: SimpleNamespace(run=SimpleNamespace(aio=submit))
    )
    backend = FlyteBackend(submission, claims)

    async def concurrent():
        await asyncio.gather(backend.submit("shard-1"), backend.submit("shard-1"))

    asyncio.run(concurrent())
    assert sent == [{"arg": "value"}]

    task_id = SimpleNamespace(name="task", version="version")
    details = SimpleNamespace(
        action_details=SimpleNamespace(
            pb2=SimpleNamespace(metadata=SimpleNamespace(task=SimpleNamespace(id=task_id)))
        )
    )

    async def get(*, name):
        return SimpleNamespace(
            phase="succeeded",
            details=SimpleNamespace(aio=lambda: value(details)),
            inputs=SimpleNamespace(aio=lambda: value({"arg": "value"})),
            outputs=SimpleNamespace(aio=lambda: value(SimpleNamespace(named_outputs={"code": 1}))),
        )

    async def value(item):
        return item

    monkeypatch.setattr(remote, "Run", SimpleNamespace(get=SimpleNamespace(aio=get)))
    assert run(FlyteBackend(submission, claims)) == {"code": 1}
    task_id.version = "other"
    with pytest.raises(RetryLater):
        run(FlyteBackend(submission, claims))


def test_submission_snapshots_inputs_and_binds_identity():
    from flyte_agent_factory._lane_remote import Submission

    inputs = {"args": ["one"]}
    submission = Submission("project", "domain", "task", "version", inputs)
    binding = submission.build_binding("shard-1")
    inputs["args"].append("two")
    assert submission.build_binding("shard-1") == binding
    assert submission.build_binding("shard-2") != binding
    assert (
        Submission("project", "domain", "task", "other", {"args": ["one"]}).build_binding("shard-1")
        != binding
    )
