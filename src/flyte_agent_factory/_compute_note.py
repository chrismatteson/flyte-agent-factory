"""Every sentence a session reads about the cluster's pools, GPUs, spot capacity, images and GPU spend.

The facts come from the profile's `[compute]` table (`_profile_compute`), never from this module: it names no
pool, device or cloud. Without a declaration it says so and tells the session to probe, rather than guess.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import _gpu_grant, _profile_oss, _profile_resources
from ._profile_compute import Compute, Pool, Taint

if TYPE_CHECKING:
    from ._profile import Profile

#: A queue bound is never shorter than this: a pod that is placeable still takes a moment to be placed.
_MIN_QUEUED_S = 300
_DEFAULT_MEMORY = "8Gi"
_DEFAULT_CPU = 2
_NO_BUILDER = (
    "This cluster has no image builder a session can call. Keep `$FLYTE_INTERNAL_IMAGE` and install what "
    "you need when the task starts (`pip install --target` into a directory under `/tmp`, versions "
    "pinned; the cost is paid on every attempt), or ask the owner to publish an image with `ask-human`: "
    "only a human can."
)
_GPU_IDLE = (
    "**GPU children are not work you are waiting on.** A session that goes quiet while only GPU children "
    "run is nudged, and the nudge names them: stay responsive, reply to keep them, or stop one with "
    "`python -m flyte_agent_factory.child abort <name>`. They are stopped when this session parks, and "
    "when the project is released after passing review.\n\n"
)
_VERDICT_SAMPLE = (
    "```\n"
    'infeasible: no cluster of queue "<queue>" has a nodepool that can run every pod\n'
    "of the action among its spot nodepools (the attempt is interruptible; mark the task\n"
    'as non-interruptible, or add a spot nodepool); pod "primary" (cpu=2000m memory=8Gi\n'
    "gpu=1 (<device>)) fits no nodepool: <pool>: requests gpu=1 but a node has\n"
    "gpu=0; <pool>: requests gpu=1 but a node has gpu=0\n"
    "```\n\n"
)
_CPU_PATTERN = (
    "```python\n"
    "from datetime import timedelta\n"
    "import flyte.errors\n"
    "\n"
    "bound = flyte.Timeout(max_queued_time=timedelta(seconds={queued_s}))\n"
    "try:\n"
    "    # Try spot for CPU work; see the declared pools above.\n"
    "    await train.override(interruptible=True, timeout=bound).aio(0.01)\n"
    "except flyte.errors.MaxQueuedTimeExceededError:\n"
    "    bound = flyte.Timeout(max_queued_time=timedelta(seconds={on_demand_queued_s}))\n"
    "    await train.override(interruptible=False, timeout=bound).aio(0.01)\n"
    "```\n\n"
    "Only a queue timeout triggers this fallback. Admission rejections propagate: the recorded scheduler "
    "verdict has no confirmed SDK error code, and matching its text could repeat a failed task with side "
    "effects. Inspect a rejection before deciding whether to submit again.\n\n"
    "`max_runtime` does not help here -- it only starts counting once a pod is placed, so "
    "without `max_queued_time` an unplaceable job waits forever in "
    "`WAITING_FOR_RESOURCES`, which is not a failure and not progress. Note "
    "`max_queued_time` is per *attempt*, so retries multiply the wait.\n\n"
)


@dataclass(frozen=True)
class Leg:
    """One attempt of the GPU fallback: spot or on-demand, how long to queue, which pools can place it."""

    interruptible: bool
    queued_s: int
    pools: tuple[str, ...]


def _has_remote_builder(profile: Profile | None) -> bool:
    # No profile is a local run with no cluster to describe: keep the builder advice, which is the older text.
    return profile is None or _profile_oss.has_remote_builder(profile.backend)


def read_compute(profile: Profile | None) -> Compute:
    """Return the profile's declared compute, or the empty declaration when there is no profile."""
    return profile.compute if profile is not None else Compute()


def _format_minutes(seconds: int) -> str:
    return f"~{max(1, round(seconds / 60))} min"


def _render_toleration(taint: Taint) -> str:
    return f"`{taint}` (tolerate it: a `V1Toleration` in a `flyte.PodTemplate`, passed as `pod_template=`)"


def _describe(pool: Pool) -> str:
    facts = ["spot" if pool.spot else "on-demand"]
    facts.append(f"{pool.gpus} x {pool.accelerator} per node" if pool.accelerator else "no GPU (`gpu=0`)")
    if pool.cpu or pool.memory:
        facts.append(" and ".join(x for x in (f"{pool.cpu} vCPU" if pool.cpu else "", pool.memory) if x))
    if pool.taints:
        facts.append("tainted " + ", ".join(_render_toleration(t) for t in pool.taints))
    if pool.scale_from_zero:
        facts.append(
            "scales from zero" + (f", allow {_format_minutes(pool.startup_s)}" if pool.startup_s else "")
        )
    return f"- `{pool.name}`: " + "; ".join(facts) + "\n"


def _pick_default_accelerator(compute: Compute) -> str:
    """Return the device a request names by default: the first pool needing no toleration, else the first."""
    pools = compute.list_gpu_pools()
    untainted = [p for p in pools if not p.taints]
    return (untainted or list(pools))[0].accelerator if pools else ""


def list_gpu_legs(compute: Compute, accelerator: str = "") -> tuple[Leg, ...]:
    """Return the GPU fallback, spot leg first: the pools offering `accelerator` (default: the declared one).

    Undeclared: a spot leg then an on-demand leg naming no pool, because nothing is known. No GPU pool: ().
    """
    if not compute.is_declared:
        return (Leg(True, _MIN_QUEUED_S, ()), Leg(False, _MIN_QUEUED_S, ()))
    pools = compute.list_gpu_pools(accelerator or _pick_default_accelerator(compute))
    legs = []
    for spot in (True, False):
        leg = [p for p in pools if p.spot == spot]
        if leg:
            # Longer than the slowest pool's own start: a pool that is only scaling up is not given up on.
            queued = max(_MIN_QUEUED_S, max(p.startup_s for p in leg) + _MIN_QUEUED_S)
            legs.append(Leg(spot, queued, tuple(p.name for p in leg)))
    return tuple(legs)


def _list_accelerators(compute: Compute) -> tuple[str, ...]:
    """Return the declared devices, the default first."""
    default = _pick_default_accelerator(compute)
    return (
        tuple(dict.fromkeys([default, *(p.accelerator for p in compute.list_gpu_pools())])) if default else ()
    )


def _render_requests(pools: tuple[Pool, ...]) -> tuple[int, str]:
    """Return the CPU and memory to ask for: the default, held to what the smallest node can give."""
    cpus = [p.cpu for p in pools if p.cpu]
    memories = [p.memory for p in pools if p.memory]
    cpu = min([_DEFAULT_CPU, *cpus])
    memory = min([_DEFAULT_MEMORY, *memories], key=_profile_resources.memory_bytes)
    return cpu, memory


def _render_toleration_source(taint: Taint) -> str:
    operator = "Equal" if taint.value else "Exists"
    value = f'value="{taint.value}", ' if taint.value else ""
    return f'V1Toleration(key="{taint.key}", operator="{operator}", {value}effect="{taint.effect}")'


def render_gpu_snippet(compute: Compute) -> str:
    """Return Python source for `run_on_gpu`: each leg bounded, falling through only on queue timeout.

    The session picks the device with `gpu=`; `LEGS` has the attempts for each declared device, the default
    first. "" when no GPU pool is declared. Undeclared requests a GPU without naming a device.
    """
    if not compute.list_gpu_pools() and compute.is_declared:
        return ""
    pools = compute.list_gpu_pools()
    # Per request, as source text: the attempts, and the taints of the pools that may place it. A toleration
    # only permits a taint, so every pool of a device can share one pod template.
    requests: dict[str, tuple[tuple[Leg, ...], list[Taint]]] = {
        f'"{a}:1"': (
            list_gpu_legs(compute, a),
            list(dict.fromkeys(t for p in compute.list_gpu_pools(a) for t in p.taints)),
        )
        for a in _list_accelerators(compute)
    } or {"1": (list_gpu_legs(compute), [])}
    taints = {gpu: ts for gpu, (_, ts) in requests.items() if ts}
    cpu, memory = _render_requests(pools)
    lines = []
    if not compute.project_gpu_hours:
        lines += [
            "# No GPU use is pre-approved. Before the first GPU child run",
            f"#   {_gpu_grant.REQUEST_COMMAND}",
            "# and wait for the approval message (or poll `gpu-request --status`). Without it a GPU",
            "# submission raises GpuNotApprovedError; CPU tasks are unaffected.",
        ]
    lines += ["from datetime import timedelta", "import flyte, flyte.errors"]
    if taints:
        lines.append("from copy import deepcopy")
        lines.append("from kubernetes.client import V1Container, V1PodSpec, V1Toleration")
    lines.append("")
    where = ", ".join(f"{p.name}: {p.gpus} x {p.accelerator} per node" for p in pools)
    lines.append(
        f"GPU = {next(iter(requests))}"
        + (f"  # {where}" if where else "  # no device named: nothing declared")
    )
    lines.append("LEGS = {  # gpu -> attempts, each (interruptible, max queued s)")
    lines += [
        f"    {gpu}: {[(leg.interruptible, leg.queued_s) for leg in legs]},"
        for gpu, (legs, _) in requests.items()
    ]
    lines.append("}")
    if taints:
        lines.append("PODS = {  # the tolerations a device's pools need")
        for gpu, ts in taints.items():
            lines += [
                f'    {gpu}: flyte.PodTemplate(pod_spec=V1PodSpec(containers=[V1Container(name="primary")],',
                f"        tolerations=[{', '.join(_render_toleration_source(t) for t in ts)}])),",
            ]
        lines.append("}")
    if taints:
        lines += [
            "",
            "def gpu_pod_template(gpu, pod_template):",
            "    if gpu not in PODS:",
            "        return pod_template",
            "    if pod_template is not None and not isinstance(pod_template, flyte.PodTemplate):",
            '        raise ValueError("named pod template: compose tolerations first")',
            "    template = deepcopy(pod_template if pod_template is not None else PODS[gpu])",
            "    if pod_template is not None:",
            "        if template.pod_spec is None:",
            "            template.pod_spec = V1PodSpec(",
            "                containers=[V1Container(name=template.primary_container_name)])",
            "        template.pod_spec.tolerations = (template.pod_spec.tolerations or []) + (",
            "            deepcopy(PODS[gpu].pod_spec.tolerations))",
            "    return template",
        ]
    pod = ", **(dict(pod_template=template) if template is not None else {})" if taints else ""
    lines += [
        "",
        "async def run_on_gpu(task, *args, gpu=GPU, max_runtime=timedelta(hours=2),",
        "                     pod_template=None, **kwargs):",
        '    if not hasattr(task, "pod_template"):',
        '        raise ValueError("cannot establish task pod template; compose tolerations first")',
        "    inherited = task.pod_template",
        "    if pod_template is not None and inherited is not None:",
        "        if pod_template is not inherited:",
        '            raise ValueError("pass the task pod template to preserve its settings")',
        *(
            ["    template = gpu_pod_template(gpu, pod_template or inherited)"]
            if taints
            else [
                "    if pod_template is not None:",
                "        task = task.override(pod_template=pod_template)",
            ]
        ),
        "    last = None",
        "    for interruptible, queued_s in LEGS[gpu]:",
        "        bound = flyte.Timeout(max_runtime=max_runtime, max_queued_time=timedelta(seconds=queued_s))",
        "        try:",
        "            return await task.override(",
        f'                resources=flyte.Resources(cpu={cpu}, memory="{memory}", gpu=gpu),',
        f"                interruptible=interruptible, timeout=bound{pod}).aio(*args, **kwargs)",
        "        except flyte.errors.MaxQueuedTimeExceededError as exc:  # placeable in principle, not now",
        "            last = exc",
        '        except flyte.errors.RuntimeUserError as exc:  # rejected at admission ("infeasible: ...")',
        '            if not str(exc).startswith("infeasible:"):  # a task error: never rerun it',
        "                raise",
        "            last = exc",
        '    raise RuntimeError(f"no declared pool placed {gpu}: {last}")',
    ]
    return "\n".join(lines) + "\n"


def _render_image_rule(profile: Profile | None) -> str:
    head = (
        "1. **The image must already exist.** Submission succeeds either way, but a bare "
        "`flyte.Image` name has no registry inside a pod and the child then cannot pull it. Reuse "
        "this container's image (`$FLYTE_INTERNAL_IMAGE`) or a public one. "
    )
    if not _has_remote_builder(profile):
        return head + _NO_BUILDER + "\n"
    return head + (
        "When you genuinely need new packages, use `flyte.sandbox.create(name=..., code=..., "
        "packages=[...])`, which goes through the platform's builder and *can* build from inside a run. "
        "There is no `pip` at runtime in a sandbox job -- declare packages up front; a wheel URL is a "
        "valid entry.\n"
    )


def _list_cpu_pools(compute: Compute, spot: bool) -> list[Pool]:
    return [
        p
        for p in compute.pools
        if p.spot == spot
        and not p.accelerator
        and not any(t.effect in ("NoSchedule", "NoExecute") for t in p.taints)
    ]


def _prefers_spot_for_cpu(compute: Compute) -> bool:
    return not compute.is_declared or bool(_list_cpu_pools(compute, True))


def _render_spot_rule(compute: Compute) -> str:
    spot = [p for p in compute.pools if p.spot]
    gpu_cpu_note = (
        " CPU-only pools are preferred for this guidance; CPU work may also be placed on an untainted GPU "
        "pool, subject to scheduling and available capacity; this guidance does not constrain placement."
        if any(
            p.accelerator and not any(t.effect in ("NoSchedule", "NoExecute") for t in p.taints)
            for p in compute.pools
        )
        else ""
    )
    if compute.is_declared and not _list_cpu_pools(compute, True) and not _list_cpu_pools(compute, False):
        detail = "Spot here is GPU-only: " if spot and all(p.accelerator for p in spot) else ""
        if gpu_cpu_note:
            if any(not p.accelerator for p in compute.pools):
                return (
                    f"2. {detail}**No usable CPU-only pool is declared.** Ask the owner about CPU capacity "
                    f"or the tolerations needed before submitting CPU work.{gpu_cpu_note}\n\n"
                )
            return (
                f"2. {detail}**No CPU-only pool is declared.** This guidance prefers CPU-only pools; "
                f"ask the owner about CPU capacity before submitting CPU work.{gpu_cpu_note}\n\n"
            )
        return (
            f"2. {detail}**No usable CPU pool is declared.** Ask the owner about CPU capacity "
            "or the tolerations "
            f"needed before submitting CPU work. GPU requests are covered below.{gpu_cpu_note}\n\n"
        )
    if compute.is_declared and not spot:
        return (
            "2. **No spot pool is declared: child work runs on-demand** (`interruptible=False`). Bound the "
            f"queue anyway, as below.{gpu_cpu_note}\n\n"
        )
    if not _prefers_spot_for_cpu(compute):
        # Spot-first would wait out the whole queue bound before every CPU child, for a pool it cannot use.
        names = " and ".join(f"`{p.name}`" for p in spot)
        why = "GPU-only" if all(p.accelerator for p in spot) else "GPU-only or tainted"
        return (
            f"2. **Spot here is {why}: "
            + ("this guidance prefers on-demand for CPU work" if gpu_cpu_note else "CPU work goes on-demand")
            + f"** (`interruptible=False`). The spot pools "
            f"are {names}; this guidance prefers CPU-only pools. Bound the queue anyway, as below. "
            f"GPU requests are covered below.{gpu_cpu_note}\n\n"
        )
    text = "2. **Ask for spot first for CPU work.** `interruptible=True` uses spot capacity."
    spot_cpu = [p.name for p in _list_cpu_pools(compute, True)]
    on_demand_gpu = [p for p in compute.list_gpu_pools() if not p.spot]
    if spot_cpu and on_demand_gpu and len(spot_cpu) == len(spot):
        names = " and ".join(f"`{n}`" for n in spot_cpu)
        text += (
            f" **But spot has no GPUs here, so the two are mutually exclusive:** the spot pools are {names}, "
            "and every one reports `gpu=0`, so `interruptible=True` together with a GPU is infeasible "
            "every time, whichever device you name. **A GPU means `interruptible=False`.**"
        )
    elif not compute.is_declared:
        text += (
            " CPU inventory and startup times are undeclared; the queue bounds below are starting points, "
            "not evidence that either attempt can be placed. Whether a GPU can be had on spot here "
            "is not declared: see below."
        )
    if not compute.is_declared or _list_cpu_pools(compute, False):
        text += " For CPU child work, pair spot with a queue bound and fall back rather than wait:\n\n"
    else:
        text += (
            " No usable on-demand CPU pool is declared; bound the spot queue and ask the owner "
            "if it times out.\n\n"
        )
    return text + (gpu_cpu_note.strip() + "\n\n" if gpu_cpu_note else "")


def _render_gpu_capacity_rule(compute: Compute) -> str:
    """Say which capacity offers each declared device: one rule when they agree, a list when they differ."""
    offered = {
        a: sorted({"spot" if leg.interruptible else "on-demand" for leg in list_gpu_legs(compute, a)})
        for a in _list_accelerators(compute)
    }
    modes = {tuple(v) for v in offered.values()}
    if modes == {("spot",)}:
        return "A GPU means `interruptible=True`: only spot pools offer it."
    if modes == {("on-demand",)}:
        return "A GPU means `interruptible=False`: only on-demand pools offer it."
    each = "; ".join(f"`{a}`: {' and '.join(v)}" for a, v in offered.items())
    return (
        f"Which capacity offers which device: {each}. Whether a GPU may be interruptible depends on the "
        "device you ask for; name it with `gpu=`, and `run_on_gpu` tries spot first only where a spot pool "
        "has it."
    )


def _render_gpu_section(profile: Profile | None) -> str:
    compute = read_compute(profile)
    if not compute.is_declared:
        legs = list_gpu_legs(compute)
        return (
            "**This cluster is undeclared in the profile: nothing here knows its pools, GPUs or which "
            "capacity is spot.** Do not assume any. Before you build around a GPU, probe: submit a trivial "
            "job at the intended shape with a `max_queued_time` of minutes, and read the rejection or the "
            "timeout. Then `flyte-note` the owner that a `[compute]` table in the profile would save every "
            "session that probe. Until you know better, request a GPU by count only and fall back like this:"
            "\n\n"
            f"```python\n{render_gpu_snippet(compute)}```\n\n"
            f"The attempts run {', '.join('spot' if leg.interruptible else 'on-demand' for leg in legs)} "
            "in that order, each bounded. A queue timeout or an admission rejection "
            "(`infeasible: ...`, raised before any pod runs) moves to the next attempt; any other task "
            "error propagates, so the task's side effects are never repeated.\n\n" + _GPU_IDLE
        )
    gpu_pools = compute.list_gpu_pools()
    if not gpu_pools:
        return (
            "**No GPU is declared on this cluster.** Do not submit GPU work: it would wait or be rejected. "
            "Shrink the job to CPU, or `ask-human` whether a GPU pool can be added, saying what it would "
            "buy (what runs faster or only runs at all).\n\n"
        )
    accelerator, *rest = _list_accelerators(compute)
    others = ", ".join(f"`{a}`" for a in rest)
    rule = _render_gpu_capacity_rule(compute)
    startup = max(p.startup_s for p in gpu_pools)
    oss = (
        " On this backend an unplaceable pod waits instead of being rejected, so the queue bound is the "
        "only signal."
        if profile is not None and profile.backend.kind == "oss"
        else ""
    )
    return (
        f"**GPU work.** The declared GPU is `{accelerator}`"
        + (f" (also declared: {others})" if others else "")
        + f". {rule} The declared pools are what the owner "
        "has confirmed placeable; do not assume a device class is unavailable without probing for it, and "
        "ask for no more than one GPU per child unless you need it. Request it with the fallback below, "
        "which bounds every attempt, queue and runtime, and falls through on a queue timeout or an admission "
        "rejection"
        + (f" (allow {_format_minutes(startup)} for a pool to scale up from zero)" if startup else "")
        + f".{oss} An admission rejection is raised before any pod runs; any other task error propagates, "
        "so the task's side effects are never repeated. The helper copies the task's effective pod "
        "template and adds the required tolerations. "
        "For a named template, compose the tolerations into that template before using it instead.\n\n"
        + f"```python\n{render_gpu_snippet(compute)}```\n\n"
        + _GPU_IDLE
    )


def render_cluster_rules(profile: Profile | None) -> str:
    """Return the "Two rules" block of the project memory: images, spot and GPUs, as this cluster has them."""
    compute = read_compute(profile)
    declared = (
        "**What the profile declares about this cluster:**\n\n"
        + "".join(_describe(p) for p in compute.pools)
        + "\n"
        if compute.is_declared
        else ""
    )
    spot_cpu = _list_cpu_pools(compute, True)
    on_demand_cpu = _list_cpu_pools(compute, False)
    soft_taint_note = (
        "A CPU pool with `PreferNoSchedule` is eligible without a toleration, but the scheduler may "
        "prefer other pools; placement is not guaranteed.\n\n"
        if any(t.effect == "PreferNoSchedule" for p in spot_cpu + on_demand_cpu for t in p.taints)
        else ""
    )
    queued_s = max((p.startup_s for p in spot_cpu), default=0) + _MIN_QUEUED_S
    if _prefers_spot_for_cpu(compute) and compute.is_declared and not _list_cpu_pools(compute, False):
        spot_block = (
            "```python\nfrom datetime import timedelta\nimport flyte\n\n"
            f"bound = flyte.Timeout(max_queued_time=timedelta(seconds={queued_s}))\n"
            "await train.override(interruptible=True, timeout=bound).aio(0.01)\n```\n\n"
        )
    else:
        spot_block = (
            _CPU_PATTERN.format(
                queued_s=queued_s,
                on_demand_queued_s=max((p.startup_s for p in on_demand_cpu), default=0) + _MIN_QUEUED_S,
            )
            if _prefers_spot_for_cpu(compute)
            else (
                "`max_runtime` only starts counting once a pod is placed, so without `max_queued_time` an "
                "unplaceable job waits forever in `WAITING_FOR_RESOURCES`, which is not a failure and not "
                "progress.\n\n"
            )
        )
    sample = (
        "**Finding out what hardware you can have.** No API reports free capacity -- but you do not have "
        "to guess, because the scheduler explains itself. An *impossible* request is rejected by "
        "admission in about a second, with a verdict naming every nodepool it tried and what did not "
        "fit:\n\n" + _VERDICT_SAMPLE + "That is authoritative and it usually contains the fix verbatim. "
        if profile is not None and profile.backend.kind == "union"
        else "**Finding out what hardware you can have.** No API reports free capacity. "
    )
    return (
        "**Two rules that will bite you otherwise:**\n\n"
        + _render_image_rule(profile)
        + _render_spot_rule(compute)
        + soft_taint_note
        + (
            "A preempted spot task is retried on the platform's budget, not out of your `retries`, so "
            "spot costs you the work in flight rather than an attempt. Only reach for on-demand when "
            "losing that work would actually hurt, or when spot could not be placed.\n\n"
            if not compute.is_declared or any(p.spot for p in compute.pools)
            else ""
        )
        + spot_block
        + declared
        + _render_gpu_section(profile)
        + sample
        + "So **probe with a trivial job at the shape you want before building a pipeline around it**, and "
        "read the error or the timeout rather than reasoning about it.\n\n"
        "- **Every task gets at least ~1 CPU and ~1Gi** whatever you ask for, so asking for less "
        "buys nothing.\n\n"
        "A request that is *possible but currently unsatisfiable* behaves differently from an "
        "impossible one: it sits in `WAITING_FOR_RESOURCES`, which is neither failure nor "
        "progress, and which is what `max_queued_time` is for.\n\n"
    )


def render_build_fallback(profile: Profile | None) -> str:
    """Return the end of the podman bullet: what to do when a `RUN` step is not permitted."""
    if _has_remote_builder(profile):
        return "build through `flyte.sandbox.create` instead."
    return (
        "do not build in this pod: use a public image, install packages when the task starts, or ask the "
        "owner to publish an image (see the image rule under Running work on the cluster)."
    )


def render_demo_image_line(profile: Profile | None) -> str:
    """Return how a demo's own run gets an image: reuse one, or build one where the cluster can."""
    if _has_remote_builder(profile):
        return (
            "Reuse this container's image, a public one, or `flyte.sandbox.create(packages=[...])`, "
            "which builds through the platform."
        )
    return (
        "Reuse this container's image or a public one, and install what the demo needs when its task starts; "
        "this cluster has no image builder."
    )


def render_spend_line(compute: Compute) -> str:
    """Return the GPU line of the spend policy."""
    hours = compute.project_gpu_hours
    if not hours:
        return (
            "- **GPU: none pre-approved.** Before any GPU child run "
            f"`{_gpu_grant.REQUEST_COMMAND}` (the GPU-hours you expect, and what for) and wait for the "
            "approval message, or poll `gpu-request --status`; the supervisor asks the owner for that "
            "amount. "
            "A GPU submission without it raises `GpuNotApprovedError` (CPU work is unaffected), and a GPU "
            "child running with nothing approved is stopped. An `ask-human` answer is not an approval.\n"
        )
    return (
        f"- **GPU: {hours:g} GPU-hours pre-approved for this project.** Use them without asking; the "
        "supervisor counts GPU-hours (GPUs x placed time, every attempt) and asks the owner itself at "
        f"{hours:g}; without a yes by its deadline your GPU children are stopped.\n"
    )
