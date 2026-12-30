"""Run a pytest lane (`slow` by default) of the project in raw-container child actions, sharded by test file.

With `AGENT_FACTORY_SLOW_LANE=child`, the pre-review and gate send pytest lanes to child actions.
The lane defaults to `slow`; `-m "not slow"` selects the fast lane. Locally pytest uses the CPU quota.
If this process cannot attach to its run (nothing was submitted), the lane runs here unless `--no-local`
is given; once children may exist, nothing runs here.
`--result` (default `<junit path>.result` with `--junit`) is the outcome record,
written atomically and removed at the start: `{"completed": true, "code": N}` when pytest ran to the end
with code 0-5, else `{"completed": false, "outcome": "ran out" | "out of memory" | "setup" | "upload" |
"capacity" | "uncertain" | "infrastructure", "code": ..., "reason": ...}`.
A missing record means no completion was recorded.

Remote requests use the caller's stable request ID and full HEAD, a durable state store, and an image
pinned by digest. Inputs, shard selections and the absolute deadline are frozen before submission.
A restarted launcher reattaches to named runs; unresolved work exits 70 with an infrastructure record.
Each confirmed terminal attempt may retry once, using the original spot/on-demand ladder.
Knobs are read at lane start; invalid values are reported and defaulted. CPU, shard count, target runtime
and wall budget defaults are 2, 8, 300s and 1100s. Attempts must fit their queue bound and minimum runtime
within the remaining budget.

When every shard reported, the exit code is pytest's own over the merged shards (the highest of the codes
other than 5, which is "no tests selected": 5 only when every shard had none), and `--junit` is every shard's
report in one file. Otherwise the first of these that applies decides, and a line on stderr names each shard
that did not report and why:

1. `UNCERTAIN` (76): a child may still run; do not retry or run locally.
2. A shard reported pytest code 1-4: exit with its failure, record completion and write cases to `--junit`.
3. A shard that ran out of its own `max_runtime` on its first attempt, or whose child was killed for its
   memory limit (`OOMError`): exit 1, write cases to `--junit`, and record "ran out" or "out of memory".
4. `SETUP_UNAVAILABLE` (78): a shard's child was placed but could not set up the lane (no git, no
   `uv sync`), on its retry on-demand too. No `.capacity` file; the record says "setup".
5. `CAPACITY` (69): a shard was not placed on spot and on-demand, did not report after its retry, ran out of
   the shorter runtime its retry had left after waiting for room, or had no budget left for its retry. The
   reason is one line in `<junit path>.capacity` (and on stderr) and in the record.

In none of these does anything run here, with or without `--no-local`: a lane that cannot be placed is told
apart from a failing one so the caller decides, rather than overrunning on the shared pod. Other codes:

- `UPLOAD_FAILED` (74): the tree could not be uploaded after its retries.
- `NOT_RUN` (75): `--no-local` could not attach.

"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import dataclasses
import functools
import importlib.util
import inspect
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar, cast
from xml.etree import ElementTree

import flyte
import flyte.errors
import httpx
from connectrpc.errors import ConnectError
from flyte.extras import ContainerTask
from flyte.io import File
from obstore.exceptions import BaseError as ObstoreError

from flyte_agent_factory import _lane_report, _lane_shards, _resources
from flyte_agent_factory._lane_permit import (
    ON_DEMAND_QUEUE_BOUND as ON_DEMAND_QUEUE_BOUND,
)
from flyte_agent_factory._lane_permit import (
    QUEUE_BOUND as QUEUE_BOUND,
)
from flyte_agent_factory._lane_permit import (
    Budget as Budget,
)
from flyte_agent_factory._lane_permit import (
    LaneUncertain as LaneUncertain,
)
from flyte_agent_factory._lane_script import _LANE_SCRIPT as _LANE_SCRIPT
from flyte_agent_factory._lane_script import CPU_MAX_VAR as CPU_MAX_VAR
from flyte_agent_factory._lane_script import SETUP_FAILED as SETUP_FAILED

ShardEnd = _lane_report.ShardEnd
_combine_lane_codes = _lane_report._combine_lane_codes
_count_lane_tests = _lane_shards.count_lane_tests
_explain_short = _lane_report._explain_short
_find_marker = _lane_report._find_marker
_name_files = _lane_report._name_files
_name_kind = _lane_report._name_kind


if TYPE_CHECKING:
    # Flyte may be absent in the gate's bare mypy environment; retain the real base at runtime.
    from builtins import Exception as _QueueTimeoutBase
else:
    _QueueTimeoutBase = flyte.errors.MaxQueuedTimeExceededError


class LocalQueueTimeout(LaneUncertain, _QueueTimeoutBase):
    """A queue timeout observed locally, without proof that retrying is safe."""


class LaneEnded(flyte.errors.RuntimeSystemError):
    """The child action ended without succeeding, and the watch did not say so.

    `phase` is the action's phase (an `ActionPhase`, None when unknown) and `error_code` the server's code
    for it, so the shard ladder can tell the change's own timeout or OOM kill from a child that merely died
    without reading the message. The watch would have raised the matching error itself.
    """

    def __init__(self, code: str, message: str, phase: Any = None, error_code: str = "") -> None:
        super().__init__(code, message)
        self.phase = phase
        self.error_code = error_code

    def as_watch_error(self) -> flyte.errors.BaseRuntimeError | None:
        """Return the error the watch raises for this ending, or None when it raises nothing specific."""
        from flyte.models import ActionPhase

        if self.phase == ActionPhase.TIMED_OUT:
            # A queue bound that fired is capacity, not the change: the server says which bound it was.
            if "QUEUED" in self.error_code.upper():
                return flyte.errors.MaxQueuedTimeExceededError(str(self))
            return flyte.errors.MaxRuntimeExceededError(str(self))
        if "OOM" in self.error_code.upper():
            return flyte.errors.OOMError(self.error_code, str(self))
        return None


def _read_lane_outputs(literals: dict[str, Any]) -> tuple[str, File, File]:
    """Return the lane's outputs (code, tail, junit) from the child action's output literals."""
    return (
        literals["code"].scalar.primitive.string_value,
        File.from_existing_remote(literals["tail"].scalar.blob.uri),
        File.from_existing_remote(literals["junit"].scalar.blob.uri),
    )


async def _abort_lane_child(name: str) -> None:
    from flyte import remote

    action = await remote.Action.get.aio(run_name=flyte.ctx().action.run_name, name=name)
    await action.abort.aio(reason="Test lane launcher stopped waiting for this child")


#: Git that runs no hook or fsmonitor of the tree's (a sealed role can write `.git/`), stdlib only: everything
#: this launcher imports must be test harness (`_gates._TEST_HARNESS`), so not `_seal_git`.
_GIT = ("git", *"-c core.hooksPath=/dev/null -c core.fsmonitor=false -c protocol.ext.allow=never".split())
_GIT += ("-c", "safe.bareRepository=explicit")

#: Same name as `_gate_tests.SLOW_LANE_ENV`, which sets it for the pre-review.
ENV_VAR = "AGENT_FACTORY_SLOW_LANE"
#: The longest a shard may run in its container when no budget says less.
MAX_RUNTIME = timedelta(minutes=30)
#: A shard always gets at least this long to run, whatever the budget has left.
MIN_RUNTIME_S = 60
#: How much of pytest's output the child returns; the junit file carries the detail.
TAIL_CHARS = 12000
#: The lane's exit code when a shard's child was placed but could not set up the lane, on its retry too: the
#: environment (an image without git, no network), neither capacity nor the change. 78 is `EX_CONFIG`.
SETUP_UNAVAILABLE = 78
#: The lane's exit code when a shard found no capacity (or never reported even on its retry): nothing is run
#: here. 69 is `EX_UNAVAILABLE`; outside pytest's 0-5, apart from 70, 74, 75 and 78.
CAPACITY = 69
#: What `--no-local` exits with when the lane could not run in a child action: nothing ran. 75 is
#: `EX_TEMPFAIL`; pytest's own codes are 0-5, so a caller can tell it from a test result.
NOT_RUN = 75
UNCERTAIN = 76  #: A child may still be running; another run could duplicate work.
#: With an upload that failed `UPLOAD_ATTEMPTS` times, the exit code: the lane did not run, and is not run
#: here either, with or without `--no-local` (EX_IOERR; outside pytest's 0-5, apart from 70 and 75).
UPLOAD_FAILED = 74
#: Attempts at uploading the packed tree, and the wait before the next (times the attempt). Each asks for
#: a fresh presigned URL, so a refused one (an HTTP 400 seen on this cluster) or an expired one is retried;
#: when every attempt fails the lane fails (`UPLOAD_FAILED`) rather than move to the shared pod.
UPLOAD_ATTEMPTS = 4
UPLOAD_BACKOFF_S = 5.0
#: How often the launcher asks the cluster whether its child has ended, and how long it then still waits for
#: the run's watch to say so. The watch can drop and reconnect without the completion: a pre-review's slow
#: child succeeded at 13:41 while its launcher waited until checks.sh's 900 s ran out at 13:48.
POLL_S = 30.0
GRACE_S = 30.0
RPC_TIMEOUT_S = 10.0
CONFIRM_TIMEOUT_S = 30.0
CONFIRM_POLL_S = 1.0
#: What the container is asked to run: the project's pytest lane, or the command after `--`.
MODE_PYTEST = "pytest"
MODE_COMMAND = "command"
#: Trees are never packed from these, whatever git lists.
_EXCLUDED_DIRS = {".git", ".venv"}

#: The lane's knobs: each variable, its default and its minimum.
CPUS_VAR, CPUS_DEFAULT, CPUS_MIN = "AGENT_FACTORY_LANE_CPUS", _resources.LANE_CPUS_DEFAULT, 1
MAX_SHARDS_VAR, MAX_SHARDS_DEFAULT, MAX_SHARDS_MIN = "AGENT_FACTORY_LANE_MAX_SHARDS", 8, 1
TARGET_S_VAR, TARGET_S_DEFAULT, TARGET_S_MIN = "AGENT_FACTORY_LANE_TARGET_S", 300, 30
BUDGET_S_VAR, BUDGET_S_DEFAULT, BUDGET_S_MIN = "AGENT_FACTORY_LANE_BUDGET_S", 1100, 120
#: The Terraform the Terraform tests expect (`~> 1.9.0`). The same pin as `_images.TERRAFORM_VERSION` and
#: `TERRAFORM_SHA256`, copied because importing `_images` here would put another module ahead of the junit
#: file (`_gates._TEST_HARNESS`); a test keeps the two equal.
TERRAFORM_VERSION = "1.9.8"
TERRAFORM_SHA256 = "186e0145f5e5f2eb97cbd785bc78f21bae4ef15119349f6ad4fa535b83b10df8"
TERRAFORM_URL = f"https://releases.hashicorp.com/terraform/{TERRAFORM_VERSION}/terraform_{TERRAFORM_VERSION}_linux_amd64.zip"

# Under tini: a ContainerTask has no `a0` to re-exec, so PID 1 would be this bash, which does not reap
# orphans either. The same command as `_images.INIT_COMMAND`, copied for the reason `TERRAFORM_VERSION` is;
# a test keeps the two equal.
_INIT_COMMAND = ["tini", "-s", "--"]
LANE_COMMAND = [*_INIT_COMMAND, "bash", "-c", _LANE_SCRIPT, "test-lane"]


def _memory_limit(cpus: int) -> str:
    """Return a shard's memory limit; the one place it is read, so a message cannot drift from it."""
    return _lane_spec(cpus).memory_limit or "unlimited"


def _lane_spec(cpus: int) -> _resources.Spec:
    # The profile's text, not `_profile`: the launcher may import only test-harness modules
    # (`_gates._TEST_HARNESS`).
    return _resources.for_lane_shard(os.environ.get(_resources.PROFILE_TOML_ENV, ""), cpus)


def make_lane_resources(cpus: int) -> flyte.Resources:
    """Return a `cpus`-CPU shard's resources: `_resources.lane_shard` under the profile's `[resources.lanes]`.

    By default the limit is `cpus` (the quota a test sees) and the request 3/4 of it, because a request of a
    node's whole size never places on a node of that size; see `_resources.lane_shard` for memory.
    """
    return _lane_spec(cpus).to_flyte()


def _name_task(cpus: int, interruptible: bool, max_runtime: timedelta) -> tuple[str, str]:
    """Return the task's name and its environment's: they differ for every setting a task is built with."""
    suffix = ""
    if cpus != CPUS_DEFAULT:
        suffix += f"-{cpus}cpu"
    if max_runtime != MAX_RUNTIME:
        suffix += f"-{int(max_runtime.total_seconds())}s"
    if not interruptible:
        suffix += "-on-demand"
    return f"test-lane{suffix}", f"test-lanes{suffix}"


_ENVIRONMENTS: dict[str, flyte.TaskEnvironment] = {}


@functools.cache
def make_lane_task(cpus: int, interruptible: bool, max_runtime: timedelta) -> ContainerTask:
    """Return the lane's container task of `cpus` CPUs; all is set here, as `.override()` drops its command.

    A task per setting, built once and registered in an environment of its own, as a shard's size, spot or
    not, and runtime bound can each differ from the last shard's: the runtime is what the lane's budget has
    left when the attempt is submitted, so a lane's attempts may use several tasks of each kind.
    """
    name, env_name = _name_task(cpus, interruptible, max_runtime)
    lane = ContainerTask(
        name=name,
        image=os.environ.get("FLYTE_INTERNAL_IMAGE", "auto"),
        command=LANE_COMMAND,
        arguments=[
            "/var/inputs",
            "/var/outputs",
            TERRAFORM_URL,
            TERRAFORM_SHA256,
            str(TAIL_CHARS),
        ],
        # `pytest_args` is the JSON list of pytest's arguments, or of the command's when `mode` is "command".
        inputs={"tree": File, "history": File, "pytest_args": str, "mode": str},
        # The junit XML is a File: a large suite's report would not fit a scalar output.
        # A scalar output is capped at 1 KiB on the platform, so the tail is a file like the junit.
        outputs={"code": str, "tail": File, "junit": File},
        resources=make_lane_resources(cpus),
        interruptible=interruptible,
        # Each attempt is bounded, so a full cluster ends in the next attempt instead of an unbounded wait.
        timeout=flyte.Timeout(
            max_queued_time=QUEUE_BOUND if interruptible else ON_DEMAND_QUEUE_BOUND, max_runtime=max_runtime
        ),
    )
    # A task only holds a weak reference to its environment: keep it alive here.
    _ENVIRONMENTS[env_name] = flyte.TaskEnvironment.from_task(env_name, lane)
    return lane


#: The default-sized lane, spot and on-demand, with their environments.
task = make_lane_task(CPUS_DEFAULT, True, MAX_RUNTIME)
env = _ENVIRONMENTS["test-lanes"]
task_on_demand = make_lane_task(CPUS_DEFAULT, False, MAX_RUNTIME)
env_on_demand = _ENVIRONMENTS["test-lanes-on-demand"]


class Outcome(NamedTuple):
    """What a shard's child reported: pytest's exit code, the output tail, the junit XML, the action name."""

    code: int
    tail: str
    junit: str
    action: str = ""


#: Runs one shard on spot (True) or on-demand, given pytest's arguments (the shard's files first) or a command
#: lane's command; returns an `Outcome` or a plain `(code, tail, junit)`, directly or awaited. A plain
#: function is run in a thread.
Submit = Callable[[list[str], bool], Any]


def _listed_files(root: Path) -> list[str]:
    return _lane_shards.list_worktree_files(root, _GIT)


def pack_tree(root: Path) -> bytes:
    """Return a gzipped tar of the repository working tree."""
    return _lane_shards.pack_tree(root, _listed_files(root), _EXCLUDED_DIRS)


def pack_history(root: Path) -> bytes:
    """Return a git bundle of HEAD when the tree can safely reuse it."""
    return _lane_shards.pack_history(root, _GIT)


def _tail(text: str) -> str:
    return text[-TAIL_CHARS:]


def run_in_tree(root: Path, pytest_args: Sequence[str], python: str = sys.executable) -> tuple[int, str, str]:
    """Run the slow lane in the unpacked tree `root`; return exit code, output tail and junit text."""
    junit = root / ".slow-lane-junit.xml"
    proc = subprocess.run(
        [
            python,
            "-m",
            "pytest",
            "tests",
            "-q",
            "-m",
            "slow",
            "-n",
            "auto",
            f"--junitxml={junit}",
            *pytest_args,
        ],
        cwd=root,
        env={**os.environ, "PYTHONPATH": "src"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return proc.returncode, _tail(proc.stdout), junit.read_text() if junit.exists() else ""


def _run_context_dir(start: Path) -> Path | None:
    """Return the directory holding the run context `attach` reads, None when there is none.

    The supervisor writes it at the workspace root, while a project's checks run from its own directory below
    that (`projects/<name>/`): looking only in the working directory sent the lane to run here every time.
    The walk stops at the repository root, so a context outside the repository is never used.
    """
    from flyte_agent_factory.child import context_path

    for base in (start, *start.parents):
        if context_path(base).is_file():
            return base
        if (base / ".git").exists():
            break
    workspace = os.environ.get("AGENT_FACTORY_WORKSPACE")
    if workspace and context_path(workspace).is_file():
        return Path(workspace)
    return None


def _attach() -> None:
    from flyte_agent_factory.child import attach

    attach(_run_context_dir(Path.cwd()))


class UploadFailed(flyte.errors.RuntimeSystemError):
    """The packed tree could not be uploaded in `UPLOAD_ATTEMPTS` attempts."""


async def _upload_tree(
    tarball: Path,
    upload: Callable[[Path], Awaitable[tuple[str, str]]] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> str:
    """Upload the packed tree; return its remote URI, trying up to `UPLOAD_ATTEMPTS` times."""
    if upload is None:
        from flyte import remote

        # A syncified function: `.aio` is its coroutine form, plain calls would block the loop.
        upload = remote.upload_file.aio
    for attempt in range(1, UPLOAD_ATTEMPTS):
        try:
            _, uri = await upload(tarball)
            return uri
        except flyte.errors.BaseRuntimeError as exc:
            print(
                f"slow lane: upload of the tree failed (attempt {attempt}/{UPLOAD_ATTEMPTS}: {exc}); "
                "retrying",
                file=sys.stderr,
            )
            await sleep(UPLOAD_BACKOFF_S * attempt)
    try:
        _, uri = await upload(tarball)
    except flyte.errors.BaseRuntimeError as exc:
        raise UploadFailed(
            "UploadFailed", f"upload of the tree failed {UPLOAD_ATTEMPTS} times, last: {exc}"
        ) from exc
    return uri


_T = TypeVar("_T")
#: What a remote call raises when the cluster or the network fails: `_errors.REMOTE_ERRORS`, copied because
#: importing `_errors` here would put another module ahead of the junit file (`_gates._TEST_HARNESS`); a test
#: keeps the two equal.
_POLL_ERRORS = (ConnectError, RuntimeError, OSError, ObstoreError, httpx.HTTPError, ValueError, KeyError)


async def _settle(
    result: Awaitable[_T],
    finished: Callable[[], Awaitable[_T | None]],
    poll_s: float = POLL_S,
    grace_s: float = GRACE_S,
    deadline: float | None = None,
) -> _T:
    """Await `result`; poll `finished` every `poll_s` and, once it reports the end, wait `grace_s` more.

    `finished` returns None while the child runs, its outputs once it succeeded, and raises `LaneEnded` when
    it ended otherwise. A poll that fails (the network, the API) is not an answer: the wait goes on.
    """
    task = asyncio.ensure_future(result)
    try:
        while True:
            remaining = deadline - time.monotonic() if deadline is not None else None
            if remaining is not None and remaining <= 0:
                raise LaneUncertain("lane budget expired while waiting for the child")
            done, _ = await asyncio.wait(
                {task}, timeout=min(poll_s, remaining) if remaining is not None else poll_s
            )
            if done:
                return task.result()
            try:
                poll_timeout = 2 * RPC_TIMEOUT_S + CONFIRM_TIMEOUT_S
                remaining = deadline - time.monotonic() if deadline is not None else poll_timeout
                if remaining <= 0:
                    raise LaneUncertain("lane budget expired while waiting for the child")
                try:
                    found = await asyncio.wait_for(finished(), timeout=min(poll_timeout, remaining))
                except TimeoutError as exc:
                    raise LaneUncertain("child state request timed out") from exc
            except LaneEnded:
                done, _ = await asyncio.wait(
                    {task},
                    timeout=min(grace_s, max(0, deadline - time.monotonic()))
                    if deadline is not None
                    else grace_s,
                )
                if done:
                    return task.result()
                raise
            except flyte.errors.MaxQueuedTimeExceededError:
                raise
            except LaneUncertain:
                raise
            except _POLL_ERRORS as exc:
                print(f"slow lane: could not read the child's state ({exc}); still waiting", file=sys.stderr)
                continue
            if found is None:
                continue
            done, _ = await asyncio.wait(
                {task},
                timeout=min(grace_s, max(0, deadline - time.monotonic()))
                if deadline is not None
                else grace_s,
            )
            if done:
                return task.result()
            print(
                "slow lane: the child ended but the run's watch did not say so; using its outputs",
                file=sys.stderr,
            )
            return found
    finally:
        if not task.done():
            task.cancel()
            # wait_for waits indefinitely for a coroutine that suppresses cancellation.
            done, _ = await asyncio.wait({task}, timeout=RPC_TIMEOUT_S)
            if done and not task.cancelled():
                task.result()
            if not done:
                task.add_done_callback(lambda future: None if future.cancelled() else future.exception())
                raise LaneUncertain("child watch did not stop; submission outcome may be unknown")


async def _poll_child_outputs(
    names: list[str],
    deadline: float | None = None,
    abort: Callable[[str], Awaitable[None]] = _abort_lane_child,
) -> tuple[str, File, File] | None:
    """Ask the cluster about the lane's child action: None while it runs (or is not submitted yet)."""
    from flyte import remote
    from flyte.models import ActionPhase

    if not names:
        return None

    async def get_details() -> Any:
        try:
            return await asyncio.wait_for(
                remote.ActionDetails.get.aio(run_name=flyte.ctx().action.run_name, name=names[-1]),
                RPC_TIMEOUT_S,
            )
        except (TimeoutError, *_POLL_ERRORS) as exc:
            raise LaneUncertain(f"cannot determine state of child action {names[-1]}: {exc}") from exc

    details = await get_details()
    if not details.done():
        if (
            deadline is not None
            and time.monotonic() >= deadline
            and details.phase in (ActionPhase.QUEUED, ActionPhase.WAITING_FOR_RESOURCES)
        ):
            # Give the server's queue timeout time to provide authoritative evidence before aborting.
            if time.monotonic() < deadline + CONFIRM_TIMEOUT_S:
                return None

            async def abort_and_confirm() -> None:
                nonlocal details
                await asyncio.wait_for(abort(names[-1]), RPC_TIMEOUT_S)
                end = time.monotonic() + CONFIRM_TIMEOUT_S
                while time.monotonic() < end:
                    details = await asyncio.wait_for(get_details(), max(0.001, end - time.monotonic()))
                    if details.done():
                        if details.phase == ActionPhase.ABORTED:
                            raise LocalQueueTimeout(
                                f"child action {names[-1]} was aborted after a queued observation; "
                                "it may have started before the abort"
                            )
                        break
                    await asyncio.sleep(min(CONFIRM_POLL_S, max(0, end - time.monotonic())))
                else:
                    raise LocalQueueTimeout(f"termination of child action {names[-1]} was not confirmed")

            try:
                await abort_and_confirm()
            except LocalQueueTimeout:
                raise
            except (LaneUncertain, TimeoutError, *_POLL_ERRORS) as exc:
                raise LocalQueueTimeout(
                    f"could not abort or confirm child action {names[-1]}: {exc}"
                ) from exc
        else:
            return None
    if details.phase != ActionPhase.SUCCEEDED:
        error = details.error_info
        raise LaneEnded(
            "LaneEnded",
            f"child action {names[-1]} ended {details.phase.value}",
            phase=details.phase,
            error_code=error.code if error else "",
        )
    try:
        return _read_lane_outputs(await asyncio.wait_for(details.output_literals.aio(), RPC_TIMEOUT_S))
    except (TimeoutError, *_POLL_ERRORS) as exc:
        raise LaneUncertain(f"cannot read outputs of child action {names[-1]}: {exc}") from exc


@dataclasses.dataclass(frozen=True)
class Knobs:
    """The lane's settings, from the environment."""

    cpus: int
    max_shards: int
    target_s: int
    budget_s: int


def _read_knob(env: Mapping[str, str], name: str, default: int, minimum: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = minimum - 1
    if value < minimum:
        print(
            f"slow lane: {name} must be a whole number of at least {minimum}; using {default}",
            file=sys.stderr,
        )
        return default
    return value


def read_knobs(env: Mapping[str, str] | None = None) -> Knobs:
    """Read the knobs when the lane starts.

    A value that is not a whole number at its minimum or more is reported and replaced by the default, as a
    typo in an environment variable should not end a pre-review.
    """
    env = os.environ if env is None else env
    return Knobs(
        cpus=_read_knob(env, CPUS_VAR, CPUS_DEFAULT, CPUS_MIN),
        max_shards=_read_knob(env, MAX_SHARDS_VAR, MAX_SHARDS_DEFAULT, MAX_SHARDS_MIN),
        target_s=_read_knob(env, TARGET_S_VAR, TARGET_S_DEFAULT, TARGET_S_MIN),
        budget_s=_read_knob(env, BUDGET_S_VAR, BUDGET_S_DEFAULT, BUDGET_S_MIN),
    )


#: The runtime `_run_shard` chose for the attempt it is making; each shard runs as its own asyncio task, so
#: this is per shard. Without it (a direct call) the submit asks the budget itself.
_ATTEMPT_RUNTIME_S: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "_ATTEMPT_RUNTIME_S", default=None
)


async def _upload_lane(root: Path) -> tuple[File, File]:
    """Pack and upload the tree and its history, once for every shard of the lane."""
    with tempfile.TemporaryDirectory(prefix="slow-lane-") as tmp:
        tarball = Path(tmp) / "tree.tar.gz"
        tarball.write_bytes(pack_tree(root))
        history = Path(tmp) / "history.bundle"
        history.write_bytes(pack_history(root))
        uri = await _upload_tree(tarball)
        history_uri = await _upload_tree(history)
    return File.from_existing_remote(uri), File.from_existing_remote(history_uri)


def _make_child_submit(
    cpus: int, budget: Budget, tree: File, history: File, mode: str = MODE_PYTEST
) -> Submit:
    """Return the submit that runs one shard (or, in `MODE_COMMAND`, the command) in a child action.

    Only tests inject it, through `submit=`: production goes through `_lane_launcher.run`, which is capped.
    """

    async def submit(pytest_args: list[str], interruptible: bool) -> Outcome:
        from flyte_agent_factory import child

        runtime_s = _ATTEMPT_RUNTIME_S.get()
        if runtime_s is None:
            runtime_s = budget.runtime_s(interruptible)
        lane = make_lane_task(cpus, interruptible, timedelta(seconds=runtime_s))
        # A lane that names no marker is the slow lane, as in the local run; a later `-m` wins in pytest.
        args = json.dumps(pytest_args if mode == MODE_COMMAND else ["-m", "slow", *pytest_args])
        names: list[str] = []
        deadline: float | None = None
        terminal = False
        local_timeout: LocalQueueTimeout | None = None

        def record_submission(name: str) -> None:
            nonlocal deadline
            names.append(name)
            deadline = (
                time.monotonic() + (QUEUE_BOUND if interruptible else ON_DEMAND_QUEUE_BOUND).total_seconds()
            )

        with child.track_submissions(record_submission):
            try:
                # The remote task's declared outputs are not visible to the typechecker.
                code, tail, junit = cast(
                    tuple[str, File, File],
                    await _settle(
                        lane.aio(tree=tree, history=history, pytest_args=args, mode=mode),
                        lambda: _poll_child_outputs(names, deadline),
                        deadline=time.monotonic() + max(0, budget.left_s()),
                    ),
                )
                terminal = True
            except LocalQueueTimeout as exc:
                local_timeout = exc
                raise
            except (flyte.errors.BaseRuntimeError, *_POLL_ERRORS) as exc:
                if not names:
                    raise LaneUncertain(f"submission outcome unknown: {exc}") from exc
                if not isinstance(exc, flyte.errors.BaseRuntimeError):
                    raise LaneUncertain(f"child action {names[-1]} outcome unknown: {exc}") from exc
                for name in names[:-1] if isinstance(exc, LaneEnded) else names:
                    try:
                        state = await _poll_child_outputs([name])
                    except LaneEnded:
                        continue
                    if state is None:
                        raise LaneUncertain(f"child action {name} may still run: {exc}") from exc
                terminal = True
                for name in names:
                    print(f"slow lane: child action {name} ended with {type(exc).__name__}", file=sys.stderr)
                raise
            finally:
                # Each submission may have been accepted, including one reported during cancellation.
                # A successful watch only establishes the state of its last action.
                original_error = sys.exception()

                async def clean_up() -> None:
                    known_names = list(names)
                    errors: list[str] = []
                    defects: list[Exception] = []

                    async def abort_one(name: str) -> bool:
                        try:
                            await asyncio.wait_for(_abort_lane_child(name), RPC_TIMEOUT_S)
                            return True
                        except (TimeoutError, *_POLL_ERRORS, flyte.errors.BaseRuntimeError) as exc:
                            print(f"slow lane: could not abort child action {name}: {exc}", file=sys.stderr)
                            return False

                    aborted = await asyncio.gather(
                        *(abort_one(name) for name in known_names), return_exceptions=True
                    )
                    for outcome in aborted:
                        if isinstance(outcome, Exception):
                            defects.append(outcome)
                        elif isinstance(outcome, BaseException):
                            raise outcome

                    async def confirm_one(name: str, abort_ok: bool) -> bool:
                        if terminal and name == known_names[-1]:
                            return True
                        end = time.monotonic() + CONFIRM_TIMEOUT_S
                        retry_abort = False
                        while time.monotonic() < end:
                            try:
                                if retry_abort and not abort_ok:
                                    abort_ok = await asyncio.wait_for(
                                        abort_one(name), max(0.001, end - time.monotonic())
                                    )
                                state = await asyncio.wait_for(
                                    _poll_child_outputs([name]),
                                    min(RPC_TIMEOUT_S, max(0.001, end - time.monotonic())),
                                )
                            except LaneEnded:
                                return True
                            except (LaneUncertain, TimeoutError, *_POLL_ERRORS):
                                # Naming precedes registration; a failed lookup does not prove absence.
                                retry_abort = True
                                state = None
                            if state is not None:
                                return True
                            await asyncio.sleep(min(CONFIRM_POLL_S, max(0, end - time.monotonic())))
                        return False

                    confirmed = await asyncio.gather(
                        *(
                            confirm_one(name, outcome is True)
                            for name, outcome in zip(known_names, aborted, strict=True)
                        ),
                        return_exceptions=True,
                    )
                    for name, confirmation in zip(known_names, confirmed, strict=True):
                        if isinstance(confirmation, Exception):
                            if isinstance(confirmation, (LaneUncertain, TimeoutError, *_POLL_ERRORS)):
                                errors.append(f"could not confirm child action {name}: {confirmation}")
                            else:
                                defects.append(confirmation)
                        elif isinstance(confirmation, BaseException):
                            raise confirmation
                    uncertain = [
                        name for name, done in zip(known_names, confirmed, strict=True) if done is not True
                    ]
                    if uncertain:
                        errors.append(f"child action {', '.join(uncertain)} may still run after cleanup")
                    if defects:
                        for defect in defects[1:]:
                            traceback.print_exception(defect)
                        if errors:
                            raise defects[0] from LaneUncertain("; ".join(errors))
                        raise defects[0]
                    if errors:
                        raise LaneUncertain("; ".join(errors))

                # Shield cleanup from repeated cancellation so every accepted child is accounted for.
                cleanup_task = asyncio.create_task(clean_up())
                cancelled = False
                while not cleanup_task.done():
                    try:
                        await asyncio.shield(cleanup_task)
                    except asyncio.CancelledError:
                        cancelled = True
                    except LaneUncertain:
                        break
                try:
                    cleanup_task.result()
                except LaneUncertain as exc:
                    if isinstance(original_error, Exception) and not isinstance(
                        original_error, (LaneUncertain, flyte.errors.BaseRuntimeError, *_POLL_ERRORS)
                    ):
                        raise original_error from exc
                    if local_timeout is not None:
                        raise LocalQueueTimeout(f"{local_timeout}; {exc}") from exc
                    raise
                if cancelled:
                    raise asyncio.CancelledError
        action = names[-1] if names else ""
        # The pytest code is in hand: a report that cannot be fetched costs that shard's cases in the junit
        # file (the gate then runs them itself), not the lane's result.
        try:
            with tempfile.TemporaryDirectory(prefix="slow-lane-") as tmp:
                await junit.download(str(Path(tmp) / "junit"))
                await tail.download(str(Path(tmp) / "tail"))
                text = (Path(tmp) / "tail").read_text(errors="replace")
                return Outcome(int(code), text, (Path(tmp) / "junit").read_text(), action)
        except _POLL_ERRORS as exc:
            print(f"slow lane: could not fetch the report of child action {action} ({exc})", file=sys.stderr)
            return Outcome(int(code), f"(report of child action {action} could not be fetched)\n", "", action)

    return submit


def _write_record(result: Path | None, fields: dict[str, Any]) -> None:
    if result is None:
        return
    request_id = os.environ.get("AGENT_FACTORY_LANE_REQUEST_ID", "")
    head = os.environ.get("AGENT_FACTORY_LANE_HEAD", "")
    if request_id and head:
        fields = {**fields, "request_id": request_id, "head": head}
    # A reader must see either no record or the whole record, even if the launcher is killed.
    result.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=result.parent, delete=False) as record:
        temporary = Path(record.name)
        try:
            json.dump(fields, record)
            record.close()
            temporary.replace(result)
        finally:
            temporary.unlink(missing_ok=True)


def _write_result(result: Path | None, code: int) -> None:
    """Record that pytest ran to completion with `code`; any other code is no completion and not recorded."""
    if type(code) is int and code in range(6):
        _write_record(result, {"completed": True, "code": code})


def _write_outcome(result: Path | None, outcome: str, code: int, reason: str) -> None:
    """Record that the lane did not complete, why (`outcome`), and the code it exits with."""
    _write_record(result, {"completed": False, "outcome": outcome, "code": code, "reason": reason})


def _choose_python() -> list[str]:
    # The launcher may run on the supervisor's interpreter (it can attach), which has no pytest: the
    # project's own environment runs the tests then.
    return [sys.executable] if importlib.util.find_spec("pytest") else ["uv", "run", "python"]


def _run_local(junit: Path | None, pytest_args: Sequence[str], result: Path | None = None) -> int:
    record = [f"--junitxml={junit}"] if junit is not None else []
    cmd = [*_choose_python(), "-m", "pytest", "tests", "-q", "-m", "slow", *record, *pytest_args]
    # `-n auto` (in pyproject's addopts) counts the node's CPUs, not this pod's quota.
    env = {"PYTEST_XDIST_AUTO_NUM_WORKERS": str(_lane_shards.read_cpu_allowance()), **os.environ}
    code = subprocess.run(cmd, env=env).returncode
    _write_result(result, code)
    return code


def _count_minutes(bound: timedelta) -> int:
    return int(bound.total_seconds() // 60)


async def _call(submit: Submit, pytest_args: list[str], spot: bool) -> Outcome:
    if inspect.iscoroutinefunction(submit):
        found = await submit(pytest_args, spot)
    else:
        found = await asyncio.to_thread(submit, pytest_args, spot)
    return Outcome(*found)


async def _run_shard(
    index: int,
    count: int,
    files: list[str],
    selection: list[str],
    pytest_args: list[str],
    submit: Submit,
    knobs: Knobs,
    budget: Budget,
    expected_s: float = 0.0,
) -> ShardEnd:
    """Run one shard: spot, then on-demand when spot has no capacity or the child did not report.

    A shard expected to take longer than on-demand would have left after a full spot wait (`expected_s`)
    goes on-demand first, with the runtime of the whole budget, and to spot only when on-demand has no room:
    on a cluster without spot capacity it would otherwise wait for spot and then always run out.
    This is the injected-`submit` seam (tests pass one): production calls `_run_lane` with `submit=None`,
    which goes through `_lane_launcher.run`, the path that applies `LANE_CONCURRENCY`.
    """
    label = f"slow lane: shard {index}/{count}"
    problem = tail = ""
    after_wait_s = budget.runtime_after_spot_wait_s()
    ladder = (True, False)
    if expected_s > after_wait_s:
        ladder = (False, True)
        print(
            f"{label} ({_name_files(files)}): about {expected_s:.0f}s, more than the {max(0, after_wait_s)}s "
            "on-demand would have left after waiting for spot; on-demand first",
            file=sys.stderr,
        )
    for attempt, spot in enumerate(ladder):
        kind = _name_kind(spot)
        bound = QUEUE_BOUND if spot else ON_DEMAND_QUEUE_BOUND
        runtime_s = budget.runtime_s(spot)
        if runtime_s < MIN_RUNTIME_S:
            # Submitting anyway would end past the budget, where the caller's limit kills everything.
            print(
                f"{label}: {budget.total_s:.0f}s budget has {max(0.0, budget.left_s()):.0f}s left, "
                f"not enough for a {kind} attempt ({bound.total_seconds():.0f}s queue + {MIN_RUNTIME_S}s)",
                file=sys.stderr,
            )
            problem = "no time left"
            break
        _ATTEMPT_RUNTIME_S.set(runtime_s)
        started = time.monotonic()
        try:
            try:
                outcome = await _call(submit, [*selection, *pytest_args], spot)
            except LaneEnded as ended:
                # The watch was lost and the poll found the end: the change's timeout or OOM kill is the
                # change as the watch's own error would have said, never "unreported" and so capacity.
                watch_error = ended.as_watch_error()
                if watch_error is None:
                    raise
                raise watch_error from ended
        except LocalQueueTimeout as exc:
            spec = _lane_spec(knobs.cpus)
            reason = (
                f"no {kind} capacity within {bound}; requests: CPU {spec.cpu_request or 'none'}, "
                f"memory {spec.memory_request or 'none'}, disk {spec.disk or 'none'}; {exc}"
            )
            return ShardEnd(index, kind=kind, problem="uncertain", tail=reason)
        except LaneUncertain as exc:
            return ShardEnd(index, kind=kind, problem="uncertain", tail=str(exc))
        except flyte.errors.MaxQueuedTimeExceededError:
            print(f"{label}: no {kind} capacity within {bound}", file=sys.stderr)
            problem = "unplaced"
            continue
        except flyte.errors.MaxRuntimeExceededError:
            if attempt:
                # The retry had only what the first attempt (unplaced, or lost) left of the budget: capacity,
                # said with how long it had and why, not the change (with the whole budget, it would be).
                short = ShardEnd(
                    index,
                    1,
                    kind=kind,
                    seconds=time.monotonic() - started,
                    problem="short",
                    runtime_s=runtime_s,
                    first=problem,
                )
                print(f"{label} ({_name_files(files)}) {_explain_short(short)}", file=sys.stderr)
                return short
            # The change makes the shard slow; another child would take as long.
            print(
                f"slow lane: shard {index}/{count} ({_name_files(files)}) ran out of its {runtime_s}s "
                f"in its own {knobs.cpus}-CPU child",
                file=sys.stderr,
            )
            return ShardEnd(
                index,
                1,
                kind=kind,
                seconds=time.monotonic() - started,
                problem="ran out",
                runtime_s=runtime_s,
            )
        except UploadFailed:
            raise
        except flyte.errors.OOMError:
            # The limit is the shard's own, the same on-demand: another child would be killed as well.
            memory = _memory_limit(knobs.cpus)
            print(
                f"{label} ({_name_files(files)}) ran out of its {memory} memory in its own "
                f"{knobs.cpus}-CPU child",
                file=sys.stderr,
            )
            return ShardEnd(
                index,
                1,
                kind=kind,
                seconds=time.monotonic() - started,
                problem="out of memory",
                memory=memory,
            )
        except flyte.errors.BaseRuntimeError as exc:
            # The child died before it reported (image pull, a preempted spot node, a lost watch).
            print(
                f"{label}: the child action failed before reporting ({type(exc).__name__}: {exc})",
                file=sys.stderr,
            )
            problem = "unreported"
            continue
        seconds = time.monotonic() - started
        if outcome.code == SETUP_FAILED:
            # The container could not build the environment: nothing ran; pytest never exits with this code.
            print(f"{label}: setup failed in the child action ({kind})\n{outcome.tail}", file=sys.stderr)
            problem = "setup"
            tail = outcome.tail
            continue
        print(
            f"{label} {kind} child action {outcome.action or '?'} {seconds:.0f}s code {outcome.code}",
            file=sys.stderr,
        )
        return ShardEnd(index, outcome.code, outcome.tail, outcome.junit, kind, outcome.action, seconds)
    return ShardEnd(index, kind=kind, tail=tail if problem == "setup" else "", problem=problem)


def _explain_capacity(ends: list[ShardEnd], cpus: int) -> str:
    unplaced = sum(e.problem == "unplaced" for e in ends)
    unreported = sum(e.problem == "unreported" for e in ends)
    parts = _lane_report._describe_observed_capacity(ends)
    if unplaced:
        parts.append(
            f"{unplaced} of {len(ends)} shards ({cpus} CPUs) not placed within "
            f"{_count_minutes(QUEUE_BOUND)}m spot + {_count_minutes(ON_DEMAND_QUEUE_BOUND)}m on-demand"
        )
    if unreported:
        parts.append(
            f"{unreported} of {len(ends)} shards ({cpus} CPUs) did not report, even on a retry "
            + next(e.kind for e in ends if e.problem == "unreported")
        )
    short = [e for e in ends if e.problem == "short"]
    if short:
        parts.append(f"{len(short)} of {len(ends)} shards ({cpus} CPUs) " + _explain_short(short[0]))
    parts += _lane_report._describe_capacity_waits(ends)
    spec = _lane_spec(cpus)
    requests = (
        f"requests: CPU {spec.cpu_request or 'none'}, memory {spec.memory_request or 'none'}, "
        f"disk {spec.disk or 'none'}"
    )
    return "no capacity: " + "; ".join(parts) + "; " + requests


def _explain_not_run(end: ShardEnd, cpus: int) -> str:
    """Say why a shard did not report pytest's result, for the line that names it."""
    return {
        "observed capacity": "observed queued until the queue bound; terminal abort confirmed",
        "unplaced": f"not placed within {_count_minutes(QUEUE_BOUND)}m spot + "
        f"{_count_minutes(ON_DEMAND_QUEUE_BOUND)}m on-demand",
        "unreported": f"no report, even on a retry {end.kind}",
        "setup": "could not set up the lane in its child action",
        "ran out": f"ran out of its {end.runtime_s}s in its own {cpus}-CPU child",
        "out of memory": f"ran out of its {end.memory} memory in its own {cpus}-CPU child",
        "short": _explain_short(end),
        "no time left": "no budget left for a retry after waiting for capacity",
        "no slot": end.tail,
    }.get(end.problem, end.problem)


class LanePlan(NamedTuple):
    """The shard selections and estimates fixed for one lane invocation."""

    shards: tuple[tuple[str, ...], ...]
    selections: tuple[tuple[str, ...], ...]
    expected_seconds: tuple[float, ...]
    where: tuple[str, ...]
    lane: str
    file_count: int
    total_seconds: float


def _plan_lane(pytest_args: list[str], knobs: Knobs, budget: Budget) -> LanePlan:
    root = Path.cwd()
    files = _lane_shards.discover_test_files(root)
    lane = _find_marker(pytest_args)
    durations = {**_lane_shards.read_seed_durations(root, lane), **_lane_shards.read_durations(root, lane)}
    named = any(not a.startswith("-") and (root / a.split("::")[0]).exists() for a in pytest_args)
    where = ("tests",) if files and not named else ()
    # What the shards will select, counted in the tree as it is now: a recorded duration can be stale, and a
    # split part of a file with fewer tests than parts selects nothing.
    tests = _count_lane_tests(root, _choose_python(), [*where, "-m", lane, *pytest_args])
    if tests is None:
        print(
            "slow lane: could not count the lane's tests; planning from recorded durations", file=sys.stderr
        )
    # A file expected to outrun even the longest child the budget allows (on-demand first, at once) is split
    # by test: on a busy node the Terraform benchmark file (about 830 test-seconds) ran past a 540 s child.
    units, weights = _lane_shards.split_heavy_files(
        files,
        _lane_shards.weigh_files(root, files, durations),
        budget.runtime_s(False) * _lane_shards.FILL,
        tests,
    )
    count = _lane_shards.count_shards(sum(weights.values()), knobs.cpus, knobs.target_s, knobs.max_shards)
    # The plan gives each shard a unit that selects a test, so no shard of only fixture projects or files
    # without this lane's marker selects nothing.
    known = _lane_shards.find_live_units(units, durations, tests)
    shards = _lane_shards.plan_shards(units, weights, count, known) or [[]]
    return LanePlan(
        tuple(tuple(shard) for shard in shards),
        tuple(tuple(selection) for selection in _lane_shards.build_shard_args(shards)),
        tuple(_lane_shards.estimate_shard_seconds(shard, weights, knobs.cpus) for shard in shards),
        where,
        lane,
        len(files),
        sum(weights.values()),
    )


async def _run_lane(
    junit: Path | None, pytest_args: list[str], submit: Submit | None, result: Path | None, knobs: Knobs
) -> int:
    budget = Budget(knobs.budget_s)
    root = Path.cwd()
    if submit is None:
        from flyte_agent_factory import _lane_launcher

        return await _lane_launcher.run(junit, pytest_args, result, knobs)

    plan = _plan_lane(pytest_args, knobs, budget)
    shards = [list(shard) for shard in plan.shards]
    print(
        f"slow lane: {plan.file_count} test files, about {plan.total_seconds:.0f}s, "
        f"in {len(shards)} shards of "
        f"{knobs.cpus} CPUs (budget {knobs.budget_s}s)",
        file=sys.stderr,
    )
    tasks = [
        asyncio.create_task(
            _run_shard(
                i,
                len(shards),
                shard,
                [*plan.where, *selection],
                pytest_args,
                submit,
                knobs,
                budget,
                expected_seconds,
            )
        )
        for i, (shard, selection, expected_seconds) in enumerate(
            zip(shards, plan.selections, plan.expected_seconds, strict=True), 1
        )
    ]
    pending = asyncio.gather(*tasks)
    try:
        ends = await asyncio.shield(pending)
    finally:
        error = sys.exception()
        if error is not None:
            # The first gather may finish after its shield was cancelled.
            pending.add_done_callback(lambda future: None if future.cancelled() else future.exception())
            for task in tasks:
                if not task.done() and not task.cancelling():
                    task.cancel()
            collection = asyncio.gather(*tasks, return_exceptions=True)
            cancelled = isinstance(error, asyncio.CancelledError)
            while not collection.done():
                try:
                    await asyncio.shield(collection)
                except asyncio.CancelledError:
                    cancelled = True
            cleaned = collection.result()
            ends = []
            for i, end in enumerate(cleaned, 1):
                if isinstance(end, ShardEnd):
                    ends.append(end)
                elif isinstance(end, BaseException) and isinstance(end.__cause__, LaneUncertain):
                    ends.append(ShardEnd(i, problem="uncertain", tail=str(end.__cause__)))
                else:
                    ends.append(ShardEnd(i, problem="setup", tail=str(end)))
            defect = (
                error
                if isinstance(error, Exception)
                else next((end for end in cleaned if isinstance(end, Exception)), None)
            )
            for end in ends:
                if end.problem != "uncertain":
                    continue
                # Record once; report a recording failure without hiding the original defect.
                recorded = False
                try:
                    _end_lane(ends, shards, junit, result, knobs)
                    recorded = True
                finally:
                    if not recorded:
                        traceback.print_exc()
                        original = defect if defect is not None else error
                        raise original from original.__cause__
                break
            if defect is not None:
                raise defect from defect.__cause__
            if cancelled:
                raise asyncio.CancelledError from None

    code = _end_lane(ends, shards, junit, result, knobs)
    # Only a lane that every shard ran to a pass says anything about how long its files take.
    if all(not e.problem and e.code not in range(1, 5) for e in ends):
        _lane_shards.record_durations(_lane_shards.merge_junit(e.junit for e in ends), root, plan.lane)
    return code


def _end_lane(
    ends: list[ShardEnd],
    names: list[list[str]],
    junit: Path | None,
    result: Path | None,
    knobs: Knobs,
) -> int:
    """Settle the lane, then print its verdict last: a log kept only by its end still says why it failed."""
    code = _settle_lane(ends, names, junit, result, knobs)
    _print_verdict(ends, code, knobs)
    return code


def _print_verdict(ends: Sequence[ShardEnd], code: int, knobs: Knobs) -> None:
    """Print one line per shard (its pytest summary, failures or why it did not run), then the lane's code."""
    sys.stderr.flush()
    print(f"=== lane verdict: exit {code} ===")
    for e in ends:
        where = f"shard {e.index}/{len(ends)} ({e.kind or 'not placed'}, child action {e.action or '?'})"
        if e.problem:
            label = _lane_report._label_problem(e.problem)
            print(f"{where}: {label}: {_explain_not_run(e, knobs.cpus)}")
            continue
        *failures, summary = _lane_shards.summarize_tail(e.tail) or ["no pytest summary"]
        print(f"{where}: exit {e.code}: {summary}")
        for line in failures:
            print(f"  {line}")
    sys.stdout.flush()


def _settle_lane(
    ends: list[ShardEnd], names: list[list[str]], junit: Path | None, result: Path | None, knobs: Knobs
) -> int:
    """Report how a lane ended, from how each shard did, and return its exit code.

    `names[i]` is what shard `i + 1` is called in a message: its files, or a command lane's command. The
    junit file is written for every ending that has cases, and for a command that wrote none it is the empty
    file a pytest lane that wrote none leaves: the gate reads that as "no junit".
    """
    reported = [e for e in ends if not e.problem]
    failed = any(e.code in range(1, 5) for e in reported)
    if failed or any(e.problem for e in ends):
        for e, shard in zip(ends, names, strict=True):
            if e.problem:
                named_files = f" ({_name_files(shard)})" if shard else ""
                label = _lane_report._label_problem(e.problem)
                print(
                    f"slow lane: shard {e.index}/{len(ends)}{named_files} {label}: "
                    f"{_explain_not_run(e, knobs.cpus)}",
                    file=sys.stderr,
                )
    uncertain = [e.tail for e in ends if e.problem == "uncertain"]
    if uncertain:
        # A different shard's failure cannot establish that this child has stopped.
        print(f"slow lane: {'; '.join(uncertain)}", file=sys.stderr)
        _write_outcome(result, "uncertain", UNCERTAIN, "; ".join(uncertain))
        _write_junit(junit, reported)
        _print_tails(reported, len(ends))
        return UNCERTAIN
    if failed:
        # Preserve pytest's failure even if another shard could not run.
        code = _combine_lane_codes([e.code for e in reported])
        _write_result(result, code)
        _write_junit(junit, reported)
        _print_tails(reported, len(ends))
        return code
    ran_out = [e for e in ends if e.problem in ("ran out", "out of memory")]
    if ran_out:
        reason = "; ".join(
            f"shard {e.index}/{len(ends)} ({_name_files(names[e.index - 1])}) "
            f"{_explain_not_run(e, knobs.cpus)}"
            for e in ran_out
        )
        # Recorded, so that a reader does not take the missing completion for a lane that never reported.
        _write_outcome(result, ran_out[0].problem, 1, reason)
        _write_junit(junit, reported)
        _print_tails(reported, len(ends))
        return 1
    setup = [e for e in ends if e.problem == "setup"]
    if setup:
        # The children were placed and ran: this is the environment, not capacity, and waiting will not help.
        last = setup[-1].tail.strip().splitlines() or ["no output"]
        print(
            f"slow lane: setup failed: {len(setup)} of {len(ends)} shards could not set up the lane in "
            f"their child action, even on a retry on-demand ({last[-1]}); the lane did not run, "
            "and is not run here",
            file=sys.stderr,
        )
        _write_outcome(result, "setup", SETUP_UNAVAILABLE, f"{len(setup)} of {len(ends)} shards: {last[-1]}")
        return SETUP_UNAVAILABLE
    if any(e.problem for e in ends):
        reason = _explain_capacity(ends, knobs.cpus)
        print(f"slow lane: {reason}; the lane did not run to the end, and is not run here", file=sys.stderr)
        if junit is not None:
            junit.parent.mkdir(parents=True, exist_ok=True)
            _locate_capacity_file(junit).write_text(reason + "\n")
        _write_outcome(result, "capacity", CAPACITY, reason)
        return CAPACITY
    code = _combine_lane_codes([e.code for e in ends])
    _write_result(result, code)
    _write_junit(junit, ends)
    _print_tails(ends, len(ends))
    return code


async def _run_command_lane(
    junit: Path | None, command: list[str], submit: Submit | None, result: Path | None, knobs: Knobs
) -> int:
    """Run a command as a lane of one shard: the ladder, the outcomes and the records of a pytest lane."""
    budget = Budget(knobs.budget_s)
    if submit is None:
        from flyte_agent_factory import _lane_launcher

        return await _lane_launcher.run(junit, [], result, knobs, command)
    name = shlex.join(command)
    try:
        end = await _run_shard(1, 1, [name], [], command, submit, knobs, budget)
    except BaseException as exc:
        if isinstance(exc.__cause__, LaneUncertain):
            _end_lane(
                [ShardEnd(1, problem="uncertain", tail=str(exc.__cause__))], [[name]], junit, result, knobs
            )
        raise
    task = asyncio.current_task()
    if end.problem == "uncertain" and task is not None and task.cancelling():
        _end_lane([end], [[name]], junit, result, knobs)
        raise asyncio.CancelledError
    return _end_lane([end], [[name]], junit, result, knobs)


def _write_junit(junit: Path | None, ends: Sequence[ShardEnd]) -> str:
    """Write the merged junit of the shards that reported, and return it."""
    merged = _lane_shards.merge_junit(e.junit for e in ends)
    # No shard left a report (pytest died before writing one): the file stays empty, as a single lane's was,
    # so that the gate sees "no junit" rather than a run of no tests.
    report = merged if len(ElementTree.fromstring(merged)) else ""
    if junit is not None:
        junit.parent.mkdir(parents=True, exist_ok=True)
        junit.write_text(report)
    return report


def _print_tails(ends: Sequence[ShardEnd], count: int) -> None:
    for e in ends:
        print(f"=== shard {e.index}/{count} ({e.kind}, child action {e.action or '?'}) ===")
        print(e.tail, end="" if e.tail.endswith("\n") else "\n")


def _locate_capacity_file(junit: Path) -> Path:
    """Return where the reason for a `CAPACITY` exit goes: beside the junit file."""
    return junit.with_name(junit.name + ".capacity")


def _run_local_command(junit: Path | None, command: Sequence[str], result: Path | None = None) -> int:
    env = {**os.environ, **({"AGENT_FACTORY_LANE_JUNIT": str(junit)} if junit is not None else {})}
    try:
        code = subprocess.run(command, env=env).returncode
    except OSError as exc:
        print(f"slow lane: cannot run {command[0]}: {exc}", file=sys.stderr)
        code = 127
    _write_result(result, code)
    return code


def _run_remote(
    junit: Path | None,
    pytest_args: list[str],
    submit: Submit | None = None,
    result: Path | None = None,
    command: list[str] | None = None,
) -> int:
    """Run the lane (or the `command`) in child actions; return its exit code. Nothing falls back to here."""
    knobs = read_knobs()
    try:

        async def run() -> int:
            loop = asyncio.get_running_loop()
            task = asyncio.current_task()
            terminated = False

            def stop() -> None:
                nonlocal terminated
                terminated = True
                if task is not None:
                    task.cancel()

            main_thread = threading.current_thread() is threading.main_thread()
            previous_handler = signal.getsignal(signal.SIGTERM) if main_thread else None
            if main_thread:
                loop.add_signal_handler(signal.SIGTERM, stop)
            try:
                if command:
                    return await _run_command_lane(junit, command, submit, result, knobs)
                return await _run_lane(junit, pytest_args, submit, result, knobs)
            except Exception as exc:
                if terminated:
                    print("slow lane cleanup failed:", type(exc).__name__, file=sys.stderr)
                    return 128 + signal.SIGTERM
                raise
            except asyncio.CancelledError:
                if terminated:
                    pending = asyncio.all_tasks() - {asyncio.current_task()}
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    return 128 + signal.SIGTERM
                raise
            finally:
                if main_thread:
                    loop.remove_signal_handler(signal.SIGTERM)
                    signal.signal(signal.SIGTERM, previous_handler)

        return asyncio.run(run())
    except UploadFailed as exc:
        # Nothing was submitted, and a lane whose tree could not reach the cluster does not move to the
        # shared pod either.
        print(f"slow lane: {exc}; the lane did not run", file=sys.stderr)
        # A record, so the supervisor can tell the infrastructure from the change: a missing one is what a
        # lane killed by the checks' time limit leaves too.
        _write_outcome(result, "upload", UPLOAD_FAILED, str(exc))
        return UPLOAD_FAILED


def main(
    argv: Sequence[str] | None = None, submit: Submit | None = None, *, missing_image: bool = False
) -> int:
    """Run the `python -m flyte_agent_factory._slow_lane` command line; return pytest's exit status."""
    parser = argparse.ArgumentParser(prog="python -m flyte_agent_factory._slow_lane")
    parser.add_argument("--junit", type=Path, help="where to write the lane's junit XML")
    parser.add_argument(
        "--result", type=Path, help="where to atomically record pytest completion and exit code"
    )
    parser.add_argument(
        "--no-local",
        action="store_true",
        help=f"when this process cannot attach to its run, exit {NOT_RUN} instead of running the lane here",
    )
    parser.add_argument(
        "--on-demand",
        action="store_true",
        help="accepted and ignored: a shard without spot capacity always goes on-demand now",
    )
    argv = list(sys.argv[1:] if argv is None else argv)
    # Arguments after `--` are a command, not pytest arguments.
    command: list[str] = []
    if "--" in argv:
        split = argv.index("--")
        argv, command = argv[:split], argv[split + 1 :]
        if not command:
            parser.error("-- needs a command")
    args, pytest_args = parser.parse_known_args(argv)

    if args.junit is not None:
        # The outcome is recorded beside the junit file unless the caller says where.
        args.result = args.result or args.junit.with_name(args.junit.name + ".result")
        # A reason left by an earlier run would be taken for this one's.
        _locate_capacity_file(args.junit).unlink(missing_ok=True)
    if args.result is not None:
        args.result.unlink(missing_ok=True)
    if missing_image:
        reason = "the run's image could not be looked up, so this lane is not run in a child action, nor here"
        print(f"test lane: {reason}", file=sys.stderr)
        _write_outcome(args.result, "infrastructure", 70, reason)
        return NOT_RUN
    if os.environ.get(ENV_VAR) == "child":
        try:
            _attach()
        # No run context, no controller extension in this interpreter, or no API key: each means run here.
        # Nothing was uploaded or submitted yet, so no child exists that a local run could race with.
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            if args.no_local:
                # The caller decided, so nothing runs here (and nothing was submitted).
                print(f"slow lane: no attach ({exc}); --no-local, so it was not run here", file=sys.stderr)
                return NOT_RUN
            print(f"slow lane: running locally, cannot attach to a Flyte run ({exc})", file=sys.stderr)
        else:
            return _run_remote(args.junit, pytest_args, submit, args.result, command)
    if args.no_local:
        print(f"slow lane: --no-local, so it was not run here (exit {NOT_RUN})", file=sys.stderr)
        return NOT_RUN
    if command:
        return _run_local_command(args.junit, command, args.result)
    return _run_local(args.junit, pytest_args, args.result)


if __name__ == "__main__":
    sys.exit(main())
