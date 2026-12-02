"""Let the session run work as child actions of its own run.

The session is a subprocess of the agent task, so it has no task context, and
anything it submits would become a *new run*. `attach()` restores the parent's
context in the calling process, after which ordinary Flyte code produces child
actions of this run -- own container, own hardware, own logs, one run to watch.

This replaced a CLI with six verbs, a JSON file protocol and a runner, about
450 lines, all of it a worse version of calling Flyte directly.

    import asyncio, flyte
    from flyte_agent_factory.child import attach

    attach()

    env = flyte.TaskEnvironment(name="train", image="<an image that exists>",
                                resources=flyte.Resources(cpu=2, memory="8Gi"))

    @env.task
    async def train(lr: float) -> float:
        ...

    print(asyncio.run(train(0.01)))

Two caveats, both load-bearing:

**Images must already exist.** Submission works regardless, but a bare
`flyte.Image` name has no registry inside a pod, so the child fails to pull.
Reuse this container's image, or a public one. Where the cluster has an
image builder, `flyte.sandbox.create(packages=[...])` goes through it and can
produce a new image from inside a run; whether this one does is in CLAUDE.md.

**It leans on two private APIs.** `flyte.load_interactive_ctx` is public but
documented for debuggers; `create_controller` is not, and neither is the
`write_interactive_run_context` the supervisor uses to drop the context file.
If a future SDK moves them this breaks loudly and immediately, and it is twenty
lines to re-pin -- which is the trade against maintaining a bridge forever.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from flyte.models import TaskContext

from . import _names

CONTEXT_SUBPATH = Path(".flyte") / "run_context.json"
CHILDREN_SUBPATH = Path(".flyte") / "children.json"

#: Names the workspace root's `.flyte` directory (the one holding `run_context.json`). The engine sets it
#: wherever it starts lanes or checks, so a tool running in `projects/<x>/` attaches to the run's context
#: and not to whatever `.flyte` the project folder holds.
RUN_CONTEXT_ENV = "AGENT_FACTORY_RUN_CONTEXT"

#: What an action name looks like. Anything else (a glob, a list, a path) is refused rather than
#: interpreted: an abort by pattern is how a project's root action was once killed.
_ACTION_NAME = re.compile(r"[A-Za-z0-9_-]+")


def context_path(base_dir: str | Path) -> Path:
    """Where the supervisor drops the run context for `attach` to find."""
    return Path(base_dir) / CONTEXT_SUBPATH


def find_base_dir(start: str | Path | None = None) -> Path:
    """Return the directory whose `.flyte` holds the run context `attach` should use.

    `RUN_CONTEXT_ENV` wins when it names a context, so a `.flyte` inside a project folder is never preferred
    to the engine's. Otherwise `start` (default: the cwd) if it has a context, else its nearest ancestor that
    does: a lane launched from `projects/<x>/` finds the workspace root's. With none, `start` itself
    (`attach` then reports every place it looked, see `describe_missing_context`).
    """
    here = Path(start) if start is not None else Path.cwd()
    for directory in _list_candidate_bases(here):
        if context_path(directory).is_file():
            return directory
    return here


def _list_candidate_bases(here: Path) -> list[Path]:
    """List the base directories `find_base_dir` tries, in order: the engine-named one, then `here` upward."""
    bases = []
    if explicit := os.environ.get(RUN_CONTEXT_ENV):
        # The context file, its `.flyte` directory, or the directory holding that: all name the same base.
        named = Path(explicit)
        if named.name == CONTEXT_SUBPATH.name:
            named = named.parent.parent
        elif named.name == CONTEXT_SUBPATH.parent.name:
            named = named.parent
        bases.append(named)
    # Once each, in order: the engine may name the cwd or one of its ancestors.
    return list(dict.fromkeys([*bases, here, *here.resolve().parents]))


def describe_missing_context(start: str | Path | None = None) -> str:
    """Return the error for a run context found nowhere: the variable's state and every path searched."""
    here = Path(start) if start is not None else Path.cwd()
    explicit = os.environ.get(RUN_CONTEXT_ENV)
    named = f"{RUN_CONTEXT_ENV}={explicit!r}" if explicit else f"{RUN_CONTEXT_ENV} is not set"
    searched = ", ".join(str(context_path(base)) for base in _list_candidate_bases(here))
    return f"no run context found ({named}); searched {searched}"


def find_base(start: str | Path | None = None) -> Path:
    """Return the run-context directory for `start`; the same lookup as `find_base_dir`."""
    return find_base_dir(start)


def write_context(base_dir: str | Path) -> Path:
    """Persist the current task's context so subprocesses can attach to it.

    Called by the supervisor, which *is* in a task. Only the debug-mode VS Code
    path does this normally, so the parameters are assembled from the live
    context rather than read from somewhere. It also names the context in
    `RUN_CONTEXT_ENV`, so tools this process starts from a project folder,
    where `<cwd>/.flyte` is not this one, attach to it (see `find_base_dir`).
    """
    import flyte
    from flyte._interactive_run_context import write_interactive_run_context

    ctx = flyte.ctx()
    if not ctx:  # outside a task this is a falsy null context, not None
        raise RuntimeError("write_context must be called from inside a task")

    bundle = ctx.code_bundle
    checkpoints = ctx.checkpoint_paths
    params = {
        "name": ctx.action.name,
        "run_name": ctx.action.run_name,
        "project": ctx.action.project,
        "domain": ctx.action.domain,
        "org": ctx.action.org,
        "version": ctx.version,
        "inputs": ctx.input_path,
        "outputs_path": ctx.output_path,
        "run_base_dir": ctx.run_base_dir,
        "raw_data_path": ctx.raw_data_path.path,
        "checkpoint_path": checkpoints.checkpoint_path if checkpoints else None,
        "prev_checkpoint": checkpoints.prev_checkpoint_path if checkpoints else None,
        "run_start_time": ctx.run_start_time.isoformat() if ctx.run_start_time else None,
        "tgz": bundle.tgz if bundle else None,
        "pkl": bundle.pkl if bundle else None,
        "dest": bundle.destination if bundle else None,
    }
    path = Path(write_interactive_run_context(params, base_dir=base_dir))
    os.environ[RUN_CONTEXT_ENV] = str(path.parent)
    return path


def attach(base_dir: str | Path | None = None) -> TaskContext:
    """Join the agent's run, so submitted tasks become child actions of it.

    Returns the restored `TaskContext`. Safe to call more than once.
    """
    import flyte
    from flyte._internal.controllers import create_controller, get_controller

    from . import _union_identity

    if base_dir is None:
        base = find_base_dir()
        if not context_path(base).is_file():
            raise FileNotFoundError(describe_missing_context())
    else:
        base = Path(base_dir)
    ctx = flyte.load_interactive_ctx(path=context_path(base))

    # `load_interactive_ctx` installs the context but deliberately creates no
    # controller -- it was written for debuggers, which only read. Submission
    # goes through one. "remote" with `controller_kwargs` acts as this pod's tier key; "rust" would
    # authenticate as the key Union injects into every pod, which is another tier's identity.
    try:
        get_controller()
    except RuntimeError:
        create_controller("remote", **_union_identity.controller_kwargs())

    # Whatever is submitted from here on is this caller's to stop, and nobody else's.
    _install_hook()
    # And a GPU task is refused until GPU-hours are approved (see `_gpu_grant`); only in attached processes.
    install_gpu_gate(base, str(getattr(getattr(ctx, "action", None), "run_name", "") or ""))
    global _process_sink
    _process_sink = lambda name: record_child(base, ctx.action.name, name)  # noqa: E731 -- replaces, not stacks
    return ctx


# --- who started what ------------------------------------------------------------------------
#
# A session shares its run with the root action, the other sessions and every sub-agent, so "the
# actions of this run" is not "my actions". Aborting by what a listing shows once killed the whole
# project. Instead each caller records the names it submitted, and `abort_children` touches only those.
#
# A caller is a Flyte action name: the one in the context it attached with. Everything in one pod --
# the session and every helper it runs in the same container -- attaches as that pod's action, so they
# share one record and may stop each other's children. That is the granularity Flyte gives. a0 is
# always refused, and so is anything another pod started: only this pod's record is consulted.
#
# Every controller names a child through `convert.generate_sub_action_id_and_output_path`, called as a
# module attribute, so wrapping it sees every submission without touching the controller (which is a
# compiled extension in some controllers). The listing was the alternative: it cannot tell siblings apart.

#: The sink for submissions made anywhere in this process (set by `attach`, so a second call replaces it),
#: and the sinks for those made in one asyncio task tree.
_process_sink: Callable[[str], None] | None = None
_scoped_sinks: ContextVar[tuple[Callable[[str], None], ...]] = ContextVar("child_sinks", default=())


def notify_submitted(name: str) -> None:
    """Tell every interested sink that this process just named a child action."""
    for sink in (_process_sink, *_scoped_sinks.get()):
        if sink is not None:
            sink(name)


def _install_hook() -> None:
    from flyte._internal.runtime import convert

    original = convert.generate_sub_action_id_and_output_path
    if getattr(original, "_records_submissions", False):
        return

    def recording(*args, **kwargs):  # type: ignore[no-untyped-def]  # mirrors the SDK function
        action_id, output_path = original(*args, **kwargs)
        notify_submitted(action_id.name)
        return action_id, output_path

    recording._records_submissions = True  # type: ignore[attr-defined]  # marker read via getattr above
    convert.generate_sub_action_id_and_output_path = recording


# --- the GPU gate ----------------------------------------------------------------------------------
#
# No GPU use is pre-approved at the default allowance (see `_gpu_grant`, which holds the protocol). Telling a
# GPU template from a CPU one is done here, with protobuf alone, so that importing this module, and
# submitting CPU tasks, loads no other package module: the slow-lane launcher attaches through it.

#: The ledger directory and run the gate checks against; None in a process that never attached.
_gpu_gate: tuple[Path, str] | None = None


def _count_quantity(value: object) -> int:
    """Return how many devices a resource quantity asks for: "2" is 2, "0" or "" none, unreadable one."""
    try:
        return max(0, math.ceil(float(value)))  # type: ignore[arg-type]  # anything float() refuses is below
    except (TypeError, ValueError, OverflowError):
        return 1 if value else 0  # a quantity we cannot read is treated as a request


def _is_gpu_key(key: str) -> bool:
    # The SDK writes a pod template's GPU as the bare "gpu"; a hand-written spec names the vendor's resource.
    return key == "gpu" or key.endswith("/gpu")


def _count_asked_gpus(quantities: object) -> int:
    if not isinstance(quantities, dict):
        return 0
    return max((_count_quantity(v) for k, v in quantities.items() if _is_gpu_key(str(k))), default=0)


def _count_pod_gpus(pod_spec: dict[str, Any]) -> int:
    """Return the GPUs a pod spec's containers ask for: per container the larger of its limit and request.

    A spec of the wrong shape counts only what can be read from it; it never raises.
    """
    total = 0
    for group in ("containers", "initContainers"):
        containers = pod_spec.get(group)
        for container in containers if isinstance(containers, list) else []:
            resources = container.get("resources") if isinstance(container, dict) else None
            if isinstance(resources, dict):
                total += max(
                    _count_asked_gpus(resources.get("limits")), _count_asked_gpus(resources.get("requests"))
                )
    return total


def count_template_gpus(template: Any) -> int:
    """Return how many GPUs a wire `TaskTemplate` asks for, wherever it says so.

    The container's resources (the larger of limit and request: a zero or empty limit does not hide a
    request), else the pod template's
    containers (with a pod template the SDK leaves `container` empty and writes the GPU there). A device
    named without a count is one device. The gate and the supervisor's accounting both read this, so a
    task the gate holds back is the same task the supervisor counts.
    """
    from flyteidl2.core import tasks_pb2  # type: ignore[import-untyped]  # no py.typed marker

    resources = template.container.resources
    gpus = max(
        (
            _count_quantity(e.value)
            for e in [*resources.limits, *resources.requests]
            if e.name == tasks_pb2.Resources.GPU
        ),
        default=0,
    )
    if not gpus and template.HasField("k8s_pod"):
        from google.protobuf import json_format  # type: ignore[import-untyped]  # no stubs installed

        gpus = _count_pod_gpus(json_format.MessageToDict(template.k8s_pod.pod_spec))
    if not gpus and template.extended_resources.gpu_accelerator.device:
        gpus = 1
    return gpus


def requests_gpu(template: Any) -> bool:
    """Whether a wire `TaskTemplate` asks for a GPU: container resources, accelerator or pod template."""
    return count_template_gpus(template) > 0


def install_gpu_gate(base: str | Path, run: str) -> None:
    """Refuse GPU task submissions in this process unless the ledger under `base` authorizes them.

    Called by `attach`; idempotent. Wraps `convert.generate_task_identity_hash`, which in the installed
    SDK both remote controllers call with the full `TaskTemplate` before the action is created:
    `flyte/_internal/controllers/remote/_controller.py` lines 274 (tasks) and 673 (task refs), and
    `_r_controller.py` lines 251 and 643. Only a process that called this is gated.
    """
    from flyte._internal.runtime import convert

    global _gpu_gate
    _gpu_gate = (Path(base), run)  # a second attach replaces it
    original = convert.generate_task_identity_hash
    if getattr(original, "_gates_gpu", False):
        return

    def gate_gpu_template(task_template):  # type: ignore[no-untyped-def]  # mirrors the SDK function
        if _gpu_gate is not None and requests_gpu(task_template):
            from . import _gpu_grant  # only a GPU template loads the protocol

            why = _gpu_grant.explain_refusal(*_gpu_gate)
            if why:
                raise _gpu_grant.GpuNotApprovedError(_gpu_grant.render_gate_message(why))
        return original(task_template)

    gate_gpu_template._gates_gpu = True  # type: ignore[attr-defined]  # marker read via getattr above
    convert.generate_task_identity_hash = gate_gpu_template


@contextlib.contextmanager
def track_submissions(sink: Callable[[str], None]) -> Iterator[None]:
    """Call `sink(name)` for each child action submitted inside the block, by this task and its subtasks."""
    _install_hook()
    token = _scoped_sinks.set((*_scoped_sinks.get(), sink))
    try:
        yield
    finally:
        _scoped_sinks.reset(token)


def children_path(base_dir: str | Path) -> Path:
    """Return the file recording which child actions each caller submitted."""
    return Path(base_dir) / CHILDREN_SUBPATH


def recorded_children(base_dir: str | Path, caller: str) -> list[str]:
    """Return the child action names `caller` has submitted, oldest first."""
    try:
        return list(json.loads(children_path(base_dir).read_text()).get(caller, []))
    except (OSError, ValueError):
        return []


def record_child(base_dir: str | Path, caller: str, name: str) -> None:
    """Add `name` to `caller`'s children. Several processes share the file, so it is locked."""
    path = children_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            known = json.loads(path.read_text())
        except (OSError, ValueError):
            known = {}
        if name in known.get(caller, []):
            return
        known[caller] = [*known.get(caller, []), name]
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".children-")
        with os.fdopen(fd, "w") as f:
            json.dump(known, f)
        os.replace(tmp, path)


class AbortRefused(RuntimeError):
    """The names do not all belong to the caller; nothing was aborted."""


def abort_children(names: Sequence[str], reason: str, base_dir: str | Path | None = None) -> None:
    """Abort exactly these child actions, all of which this caller must have started.

    Refuses the whole batch, aborting nothing, if any name is the root `a0`, the caller's own action,
    not in the caller's record, or not a plain action name (a pattern, a list, a path).
    """
    import flyte
    import flyte.remote as remote

    ctx = flyte.ctx()
    if ctx is None or ctx.action is None:
        raise RuntimeError("abort_children must be called after attach()")
    own, run_name = ctx.action.name, ctx.action.run_name
    mine = recorded_children(base_dir if base_dir is not None else find_base_dir(), own)

    if not names:
        raise AbortRefused("no action names given")
    for name in names:
        if not _ACTION_NAME.fullmatch(name):
            raise AbortRefused(f"{name!r} is not an exact action name; patterns are never accepted")
        if name == "a0":
            raise AbortRefused("a0 is the root action of the project; aborting it kills everything")
        if name == own:
            raise AbortRefused(f"{name} is your own action")
        if name not in mine:
            raise AbortRefused(f"{name} was not started by this action ({own}); it is not yours to abort")
    for name in names:
        # `abort` is an instance method: the action has to be fetched first.
        remote.Action.get(run_name=run_name, name=name).abort(reason=reason)


def _parse_hours_arg(text: str) -> float:
    from . import _gpu_grant

    try:
        return _gpu_grant.parse_hours(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _run_gpu_request(args: argparse.Namespace, base: Path) -> int:
    """Run `gpu-request`: file the request, or print the state; return the exit status."""
    from . import _gpu_grant

    # The run name is in the context file; no Flyte controller is needed to ask.
    run = str(json.loads(context_path(base).read_text()).get("run_name") or "")
    if args.status:
        print(_gpu_grant.describe_state(base, run))
        return 0
    request, new = _gpu_grant.file_request(base, args.hours, args.why.strip(), run)
    if new:
        print(
            f"requested {request['hours']:g} GPU-hours ({request['id']}). The supervisor asks the owner; "
            "wait for its approval message, or poll `gpu-request --status`, before submitting GPU work."
        )
    else:
        print(
            f"a request is already waiting for the owner ({request['id']}: {request['hours']:g} GPU-hours); "
            "not filing another."
        )
    return 0


def main(argv: Sequence[str] | None = None, base_dir: str | Path | None = None) -> int:
    """Run the `python -m flyte_agent_factory.child` command line; return the exit status."""
    parser = argparse.ArgumentParser(prog="python -m flyte_agent_factory.child")
    sub = parser.add_subparsers(dest="verb", required=True)
    abort = sub.add_parser("abort", help="abort child actions this session started, by exact name")
    abort.add_argument("names", nargs="+", metavar="name")
    abort.add_argument("--reason", default="Aborted by the session that started it.")
    request = sub.add_parser(
        "gpu-request",
        help="ask the owner for GPU-hours (none are pre-approved by default), or show the state",
    )
    request.add_argument(
        "--hours", type=_parse_hours_arg, help="GPU-hours you expect to use: finite, above 0"
    )
    request.add_argument("--why", default="", help="what the GPU is for")
    request.add_argument("--status", action="store_true", help="print the allowance, grants and any request")
    args = parser.parse_args(argv)
    if args.verb == "gpu-request" and not args.status and (args.hours is None or not args.why.strip()):
        parser.error('gpu-request needs --hours N and --why "<what for>" (or --status)')

    base = Path(base_dir) if base_dir is not None else find_base()
    if not context_path(base).is_file():
        # The record of who started what lives beside the context, so another directory has neither.
        where = _names.getenv("AGENT_FACTORY_WORKSPACE") or "the workspace root"
        print(f"refused, nothing aborted: no run context here ({base}); run from {where}", file=sys.stderr)
        return 1
    if args.verb == "gpu-request":
        return _run_gpu_request(args, base)
    attach(base)
    try:
        abort_children(args.names, args.reason, base)
    except AbortRefused as exc:
        print(f"refused, nothing aborted: {exc}", file=sys.stderr)
        return 1
    print(f"aborted: {' '.join(args.names)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
