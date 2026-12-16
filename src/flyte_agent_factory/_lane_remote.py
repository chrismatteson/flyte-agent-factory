"""Recover a shard by its deterministic top-level Flyte run name.

Callers must provide a durable, exclusive claim store and a pinned task with its
complete inputs. A claim records that submission may have happened before the RPC;
a missing run after that point is unknown, including after a restart. The store
and namespace must be shared by every submitter and claims must not expire.

A returned value is the remote task's output (including any test exit code). RetryLater
means infrastructure prevented a result, not that a test failed. Its cleanup_confirmed
flag says whether a terminal state was observed; false means work may still exist or
appear later, so the caller must not start a replacement without external fencing.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol

from connectrpc.code import Code
from connectrpc.errors import ConnectError

from flyte_agent_factory._errors import REMOTE_ERRORS


class State(Enum):
    """The evidence a backend has for one shard identity."""

    UNKNOWN = "unknown"
    NEVER_CREATED = "never_created"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ABORTED = "aborted"


class Failure(Enum):
    """Failure categories supported by remote action error details."""

    UNKNOWN = "unknown"
    QUEUE_TIMEOUT = "queue_timeout"
    RUNTIME_TIMEOUT = "runtime_timeout"
    OOM = "oom"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True)
class Observation:
    """A snapshot; NEVER_CREATED requires an exclusive, durable submission fence."""

    state: State
    failure: Failure = Failure.UNKNOWN
    queued: bool = False


class Backend(Protocol):
    """Remote operations for a single, stable namespace of shard names."""

    async def lookup(self, name: str) -> Observation: ...
    async def submit(self, name: str) -> None: ...
    async def read_outputs(self, name: str) -> Any: ...
    async def abort(self, name: str) -> None: ...


@dataclass(frozen=True)
class RecoveryPolicy:
    """Bound the number and duration of recovery and cleanup calls."""

    attempts: int = 12
    delay: float = 5.0
    rpc_timeout: float = 10.0
    cleanup_attempts: int = 3

    def __post_init__(self) -> None:
        if self.attempts < 1 or self.cleanup_attempts < 1 or self.delay < 0 or self.rpc_timeout <= 0:
            raise ValueError("invalid recovery policy")


class RetryLater(Exception):
    """Remote recovery did not produce a test result."""

    def __init__(self, message: str, *, cleanup_confirmed: bool) -> None:
        super().__init__(message)
        self.cleanup_confirmed = cleanup_confirmed


_TERMINAL = {State.SUCCEEDED, State.FAILED, State.ABORTED}
_DEFAULT_POLICY = RecoveryPolicy()


async def _clean_up(name: str, backend: Backend, policy: RecoveryPolicy) -> bool:
    # An abort acknowledgement (and especially a missing run) is not proof it stopped.
    for attempt in range(policy.cleanup_attempts):
        try:
            observation = await asyncio.wait_for(backend.lookup(name), policy.rpc_timeout)
            if observation.state in _TERMINAL:
                return True
            if observation.state == State.RUNNING:
                await asyncio.wait_for(backend.abort(name), policy.rpc_timeout)
        except REMOTE_ERRORS:
            pass
        if attempt + 1 < policy.cleanup_attempts:
            await asyncio.sleep(policy.delay * (attempt + 1))
    return False


async def recover_shard(name: str, backend: Backend, *, policy: RecoveryPolicy = _DEFAULT_POLICY) -> Any:
    """Return remote outputs or raise RetryLater after bounded recovery and cleanup."""
    if not name:
        raise ValueError("a stable shard name is required")
    submitted = False
    reason = "recovery attempts exhausted"
    for attempt in range(policy.attempts):
        try:
            observation = await asyncio.wait_for(backend.lookup(name), policy.rpc_timeout)
            if observation.state == State.SUCCEEDED:
                return await asyncio.wait_for(backend.read_outputs(name), policy.rpc_timeout)
            if observation.state in {State.FAILED, State.ABORTED}:
                raise RetryLater(f"remote run {observation.state.value}", cleanup_confirmed=True)
            if observation.state == State.NEVER_CREATED and not submitted:
                # Set before the RPC: a timeout or lost response can still mean it was accepted.
                submitted = True
                await asyncio.wait_for(backend.submit(name), policy.rpc_timeout)
        except REMOTE_ERRORS as exc:
            reason = f"remote recovery failed: {exc}"
        if attempt + 1 < policy.attempts:
            await asyncio.sleep(policy.delay * (attempt + 1))
    confirmed = await _clean_up(name, backend, policy)
    raise RetryLater(reason, cleanup_confirmed=confirmed)


@dataclass(frozen=True)
class Submission:
    """A pinned deployed task and its complete JSON-compatible inputs."""

    project: str
    domain: str
    task: str
    version: str
    inputs: dict[str, Any]
    _inputs_json: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not all(isinstance(v, str) and v for v in (self.project, self.domain, self.task, self.version)):
            raise ValueError("submission requires a pinned task and namespace")
        # Snapshot inputs so a caller cannot mutate the binding between claim and RPC.
        encoded = json.dumps(self.inputs, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if not isinstance(self.inputs, dict) or json.loads(encoded) != self.inputs:
            raise ValueError("submission inputs must be JSON values")
        object.__setattr__(self, "_inputs_json", encoded)

    def build_binding(self, name: str) -> str:
        value = [name, self.project, self.domain, self.task, self.version, json.loads(self._inputs_json)]
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Claims(Protocol):
    """Durable, linearizable write-once claims in an exclusively owned run namespace.

    `claim` atomically writes the binding before returning True, and only one caller
    may ever receive True for a name. `read` returns that binding or None; with
    `fresh=False` it may answer from a local copy that lags, never from one that is wrong. Claims
    must never expire or be deleted while a request could still reach Flyte. All
    writers to the namespace must use this same store and never reuse a name.
    """

    async def read(self, name: str, *, fresh: bool = True) -> str | None: ...
    async def claim(self, name: str, binding: str) -> bool: ...


def _check_namespace(submission: Submission) -> None:
    # Run.get in SDK 2.13.5 uses the initialized namespace, not runcontext.
    from flyte._initialize import get_init_config

    config = get_init_config()
    if (config.project, config.domain) != (submission.project, submission.domain):
        raise RuntimeError("Flyte initialized in a different namespace")


async def _action_error_info(name: str) -> Any:
    """Read the root action's error, which Union reports there and not in the run's details (#190).

    A lane that timed out in the queue or at its runtime limit otherwise reads as an unknown failure, which
    the controller counts as a fault in the factory rather than as capacity.
    """
    from flyte import remote

    try:
        action = await remote.ActionDetails.get.aio(run_name=name, name="a0")
    except REMOTE_ERRORS:
        return None
    return action.error_info


class FlyteBackend:
    """Recover named runs, optionally submitting through a durable claim store."""

    def __init__(self, submission: Submission | None = None, claims: Claims | None = None) -> None:
        if (submission is None) != (claims is None):
            raise ValueError("submission and claims must be supplied together")
        self.submission = submission
        self.claims = claims

    async def _check_owned(self, name: str, run: Any) -> None:
        if self.submission is None or self.claims is None:
            return
        if await self.claims.read(name) != self.submission.build_binding(name):
            raise RuntimeError("run does not have the expected submission claim")
        details = await run.details.aio()
        task = details.action_details.pb2.metadata.task.id
        inputs = await run.inputs.aio()
        if (task.name, task.version) != (self.submission.task, self.submission.version) or dict(
            inputs
        ) != json.loads(self.submission._inputs_json):
            raise RuntimeError("run task or inputs do not match its claim")

    async def _get(self, name: str) -> Any:
        from flyte import remote

        if self.submission is not None:
            _check_namespace(self.submission)
        run = await remote.Run.get.aio(name=name)
        await self._check_owned(name, run)
        return run

    async def lookup(self, name: str) -> Observation:
        try:
            run = await self._get(name)
        except ConnectError as exc:
            if exc.code == Code.NOT_FOUND:
                if self.claims is not None and await self.claims.read(name) is None:
                    return Observation(State.NEVER_CREATED)
                return Observation(State.UNKNOWN)
            raise
        phase = run.phase.lower()
        if phase in {"succeeded", "recovered"}:
            return Observation(State.SUCCEEDED)
        if phase in {"failed", "timed_out"}:
            # Use the same typed conversion as the SDK's action watch, rather than
            # guessing from error messages or the undifferentiated timed-out phase.
            import flyte.errors
            from flyte._internal.runtime.convert import convert_error_info_to_native

            details = await run.details.aio()
            info = details.action_details.error_info
            if info is None:
                info = await _action_error_info(name)
            error = convert_error_info_to_native(info) if info is not None else None
            failure = Failure.UNKNOWN
            if isinstance(error, flyte.errors.MaxQueuedTimeExceededError):
                failure = Failure.QUEUE_TIMEOUT
            elif isinstance(error, flyte.errors.MaxRuntimeExceededError):
                failure = Failure.RUNTIME_TIMEOUT
            elif isinstance(error, flyte.errors.OOMError):
                failure = Failure.OOM
            elif isinstance(error, flyte.errors.TaskInterruptedError):
                failure = Failure.INTERRUPTED
            return Observation(State.FAILED, failure)
        if phase == "aborted":
            return Observation(State.ABORTED)
        if phase in {"queued", "waiting_for_resources", "initializing", "running", "paused"}:
            return Observation(State.RUNNING, queued=phase in {"queued", "waiting_for_resources"})
        return Observation(State.UNKNOWN)

    async def submit(self, name: str) -> None:
        if self.submission is None or self.claims is None:
            raise RuntimeError("Flyte submission requires a durable claim")
        _check_namespace(self.submission)
        if not await self.claims.claim(name, self.submission.build_binding(name)):
            return
        import flyte
        from flyte import remote

        task = remote.Task.get(
            name=self.submission.task,
            version=self.submission.version,
            project=self.submission.project,
            domain=self.submission.domain,
        )
        await flyte.with_runcontext(
            mode="remote", project=self.submission.project, domain=self.submission.domain, name=name
        ).run.aio(task, **json.loads(self.submission._inputs_json))

    async def read_outputs(self, name: str) -> Any:
        run = await self._get(name)
        return (await run.outputs.aio()).named_outputs

    async def abort(self, name: str) -> None:
        run = await self._get(name)
        await run.abort.aio(reason="Shard recovery exhausted")
