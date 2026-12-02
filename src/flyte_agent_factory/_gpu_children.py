"""Which recorded children of this run hold a GPU, and for how long: the supervisor's read side.

Only reads. What to do about a GPU child (count it, ask the owner, stop it) is `_gpu_budget`. The
information comes from Flyte's `ActionDetails`: the task's resource request says what it asked for, and
each attempt's phase transitions say how long a pod actually had the hardware. The listing of the run's
actions is only a phase hint (it can lag a just-created action): every recorded name is read from its
details, and leaves a look as GPU, non-GPU, unread, unreached or absent (the control plane says the run
has no such action).

A look is a sweep: one call reads a bounded number of children and reports the rest as `unreached`; the
caller continues with the names already read in `skip` and merges the results (`merge_surveys`), and
acts only on the merged look once nothing is unreached. Never on a part of it.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field

from connectrpc.code import Code
from connectrpc.errors import ConnectError
from flyteidl2.common import phase_pb2  # type: ignore[import-untyped]  # no py.typed marker
from flyteidl2.workflow import run_definition_pb2  # type: ignore[import-untyped]  # no py.typed marker

from flyte_agent_factory import child
from flyte_agent_factory._errors import REMOTE_ERRORS

#: The phases in which a pod holds its node, and so its GPU. Queued and waiting-for-resources hold nothing.
PLACED_PHASES = ("INITIALIZING", "RUNNING")

#: Phases after which a child never runs again. Anything else (paused included) may still hold a GPU.
TERMINAL_PHASES = ("SUCCEEDED", "FAILED", "ABORTED", "TIMED_OUT", "RECOVERED")

_PHASE_PREFIX = "ACTION_PHASE_"

#: Most `ActionDetails` reads in one call, and the longest one may spend on them: a run with many
#: unclassified children is swept over several calls instead of one that outlives its timeout.
MAX_DETAILS_PER_LOOK = 8
LOOK_BUDGET_S = 20.0


@dataclass(frozen=True)
class Attempt:
    """One phase an attempt spent time in: `end` is None while it is still in it."""

    phase: str
    start: float
    end: float | None


@dataclass(frozen=True)
class Facts:
    """What one child's `ActionDetails` says about its hardware, and its phases so far."""

    gpus: int
    accelerator: str
    interruptible: bool
    has_max_runtime: bool
    phase: str
    attempts: tuple[Attempt, ...]


@dataclass(frozen=True)
class GpuChild:
    """A recorded child that asked for a GPU."""

    name: str
    accelerator: str
    count: int
    spot: bool
    phase: str
    placed_s: float
    has_max_runtime: bool
    in_flight: bool


@dataclass(frozen=True)
class Survey:
    """One look at the recorded children: the GPU ones, the ones that hold none, or why it failed.

    `error` means the look as a whole failed. `unread` are children whose own details could not be read:
    they are hidden from this look only, and stay unclassified for a later one. `looked` is False when
    there was nothing to ask the control plane, which says nothing about whether it is reachable.
    `unreached` are listed, eligible children this call did not get to (cap or time budget): the sweep is
    not complete while any remain, and the next call reads them. `absent` are names the control plane says
    this run does not have (`NOT_FOUND`): not read, not unreached, settled by the caller.
    """

    gpu: tuple[GpuChild, ...] = ()
    non_gpu: frozenset[str] = frozenset()
    error: str = ""
    unread: tuple[str, ...] = ()
    unread_error: str = ""
    unreached: tuple[str, ...] = ()
    absent: tuple[str, ...] = ()
    looked: bool = field(default=True, compare=False)


def merge_surveys(earlier: Survey, later: Survey) -> Survey:
    """Join two calls of one sweep: the later reading wins for a child in both, the rest is united.

    `unreached` is the later call's alone: it was asked to skip what the earlier one read, so what it
    leaves unreached is all that remains.
    """
    gpu = {c.name: c for c in earlier.gpu}
    gpu.update((c.name, c) for c in later.gpu)
    return Survey(
        gpu=tuple(gpu.values()),
        non_gpu=earlier.non_gpu | later.non_gpu,
        unread=tuple(dict.fromkeys(earlier.unread + later.unread)),
        unread_error=earlier.unread_error or later.unread_error,
        unreached=later.unreached,
        absent=tuple(dict.fromkeys(earlier.absent + later.absent)),
        looked=True,
    )


def _name_phase(value: int) -> str:
    return str(phase_pb2.ActionPhase.Name(value)).removeprefix(_PHASE_PREFIX)


def _to_seconds(stamp: object) -> float:
    return float(getattr(stamp, "seconds", 0)) + float(getattr(stamp, "nanos", 0)) / 1e9


def read_gpu_facts(details: run_definition_pb2.ActionDetails) -> Facts:
    """Read a child's GPU request, spot-ness, runtime bound and attempts from its `ActionDetails`.

    The GPU count is `child.count_template_gpus`, the same reading the submission gate makes: the container's
    resources, else a pod template's containers, else one for a device named without a count.
    """
    template = details.task.task_template
    gpus = child.count_template_gpus(template)
    accelerator = template.extended_resources.gpu_accelerator.device
    timeout = template.metadata.timeout
    attempts = tuple(
        Attempt(
            _name_phase(step.phase),
            _to_seconds(step.start_time),
            _to_seconds(step.end_time) if step.HasField("end_time") else None,
        )
        for attempt in details.attempts
        for step in attempt.phase_transitions
    )
    return Facts(
        gpus=gpus,
        accelerator=accelerator,
        interruptible=template.metadata.interruptible,
        has_max_runtime=bool(timeout.seconds or timeout.nanos),
        phase=_name_phase(details.status.phase),
        attempts=attempts,
    )


def sum_placed_seconds(attempts: Sequence[Attempt], now: float) -> float:
    """Return the seconds spent holding a node (initializing or running), over every attempt.

    A retry pays for its hardware again, so all attempts count; an open one runs up to `now`.
    """
    return sum(
        max(0.0, (a.end if a.end is not None else now) - a.start)
        for a in attempts
        if a.phase in PLACED_PHASES
    )


def _list_phases(run_name: str) -> Mapping[str, str]:
    """Return every action of the run with its phase name: one listing call."""
    from flyte import remote

    return {action.name: action.phase.name for action in remote.Action.listall(for_run_name=run_name)}


def _get_facts(run_name: str, name: str) -> Facts:
    from flyte import remote

    return read_gpu_facts(remote.ActionDetails.get(run_name=run_name, name=name).pb2)


def survey(
    run_name: str,
    own: str,
    recorded: Sequence[str],
    skip: Collection[str],
    *,
    list_phases: Callable[[str], Mapping[str, str]] = _list_phases,
    get_facts: Callable[[str, str], Facts] = _get_facts,
    now: Callable[[], float] = time.time,
) -> Survey:
    """Look at the recorded children not in `skip`; a failed listing gives an error and no picture.

    Only `recorded` names are ever looked at, never `a0` or the supervisor's own action, so what the
    caller does with the result cannot reach outside the caller's own children. The listing supplies the
    phase; a name it does not show is read from its details and classified by them, or reported `absent`
    when the run has no such action. Any past `MAX_DETAILS_PER_LOOK` or
    `LOOK_BUDGET_S` is reported in `unreached`, never dropped. A child whose details cannot be read is
    reported in `unread` and hides only itself.
    """
    names = [name for name in recorded if name not in skip and name not in ("a0", own)]
    if not names:
        return Survey(looked=False)
    started = now()
    try:
        phases = list_phases(run_name)
    except REMOTE_ERRORS as e:  # a status read: a remote failure means "cannot see", never a crash
        return Survey(error=f"{type(e).__name__}: {e}"[:300])
    gpu: list[GpuChild] = []
    non_gpu: set[str] = set()
    unread: list[str] = []
    unread_error = ""
    unreached: list[str] = []
    absent: list[str] = []
    reads = 0
    for name in names:
        if reads >= MAX_DETAILS_PER_LOOK or now() - started > LOOK_BUDGET_S:
            unreached.append(name)
            continue
        reads += 1
        try:
            found = get_facts(run_name, name)
        except REMOTE_ERRORS as e:  # one child's details failing must not hide the others
            if isinstance(e, ConnectError) and e.code is Code.NOT_FOUND:
                absent.append(name)
                continue
            unread.append(name)
            unread_error = unread_error or f"{type(e).__name__}: {e}"[:300]
            continue
        if found.gpus <= 0:
            non_gpu.add(name)
            continue
        phase = phases.get(name) or found.phase
        gpu.append(
            GpuChild(
                name=name,
                accelerator=found.accelerator,
                count=found.gpus,
                spot=found.interruptible,
                phase=phase,
                placed_s=sum_placed_seconds(found.attempts, now()),
                has_max_runtime=found.has_max_runtime,
                in_flight=phase not in TERMINAL_PHASES,
            )
        )
    return Survey(
        gpu=tuple(gpu),
        non_gpu=frozenset(non_gpu),
        unread=tuple(unread),
        unread_error=unread_error,
        unreached=tuple(unreached),
        absent=tuple(absent),
    )
