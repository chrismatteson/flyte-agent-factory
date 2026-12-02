"""What a session reads about the cluster, per cluster shape: what it is told, and what it must not be."""

from __future__ import annotations

import ast
import asyncio
import hashlib
from datetime import timedelta
from typing import Any

import flyte
import flyte.errors
import pytest

from flyte_agent_factory import _compute_note, _design_seed, _instructions
from flyte_agent_factory._compute_note import Leg
from tests import compute_profiles


def memory(monkeypatch, cluster: str) -> str:
    compute_profiles.use(monkeypatch, cluster)
    return _instructions._project_memory(False)


# --- criteria 5-8: what each cluster shape is told --------------------------------------------------------


def test_union_like_memory_states_its_gpu_facts_and_no_other_clusters(monkeypatch):
    text = memory(monkeypatch, "union")
    assert "`cpu-spot-a`" in text and "`cpu-spot-b`" in text
    assert "no GPU (`gpu=0`)" in text
    assert "A GPU means `interruptible=False`" in text
    assert "The declared GPU is `T4`" in text and 'GPU = "T4:1"' in text
    assert "gpu-big`: on-demand; 1 x L40s per node; tainted `example.com/gpu=big:NoSchedule`" in text
    assert "V1Toleration" in text  # how to tolerate it
    assert "fits no nodepool" in text and '"<queue>"' in text  # the admission sample, with placeholders
    assert "confirmed placeable" in text and "without probing" in text
    for gke_fact in (
        "gpu-l4-spot",
        "g2-standard-4",
        "1 x L4 per node",
        "nvidia.com/gpu=present",
        "scales from zero",
    ):
        assert gke_fact not in text
    for never in ("only way to get a GPU", "can never be placed", "undeclared"):
        assert never not in text


def test_gke_like_memory_states_its_gpu_facts_and_no_other_clusters(monkeypatch):
    text = memory(monkeypatch, "gke")
    assert "`gpu-l4-spot`: spot; 1 x L4 per node" in text
    assert "scales from zero, allow ~10 min" in text
    assert "`nvidia.com/gpu=present:NoSchedule`" in text and "pod_template=template" in text
    assert "A GPU means `interruptible=True`" in text
    assert "waits instead of being rejected" in text
    for union_fact in ("awst3axlargespot", "awsc54xlargespot", "nvidia-tesla-t4", "oc-production", "gpu-t4"):
        assert union_fact not in text
    assert "fits no nodepool" not in text  # Union's admission verdict does not exist here
    assert "mutually exclusive" not in text


def test_an_undeclared_cluster_is_probed_and_nothing_is_claimed(monkeypatch):
    text = memory(monkeypatch, "none")
    assert "undeclared in the profile" in text and "probe" in text
    assert "trivial job at the intended shape" in text and "`max_queued_time` of minutes" in text
    assert "`flyte-note`" in text and "`[compute]`" in text
    assert "gpu-request" in text  # the approval command, which is not a pool name
    unclaimed = text.replace("gpu-request", "")
    for claim in (
        "gpu-",
        "cpu-spot",
        "T4",
        "L4",
        "L40s",
        "no GPU (`gpu=0`)",
        "confirmed placeable",
        "mutually exclusive",
    ):
        assert claim not in unclaimed
    assert "GPU = 1" in text  # no device named


def test_a_cluster_with_no_gpu_says_so_and_what_to_do_instead(monkeypatch):
    text = memory(monkeypatch, "cpu")
    assert "No GPU is declared on this cluster" in text
    assert "Do not submit GPU work" in text and "`ask-human`" in text and "shrink" in text.lower()
    assert "run_on_gpu" not in text and "GPU = " not in text


def test_the_idle_rule_is_told_wherever_a_gpu_can_be_requested(monkeypatch):
    for cluster in ("union", "gke", "none"):
        text = memory(monkeypatch, cluster)
        assert "GPU children are not work you are waiting on" in text
        assert "child abort <name>" in text and "when this session parks" in text
    assert "GPU children are not work you are waiting on" not in memory(monkeypatch, "cpu")


# --- criterion 9: images ----------------------------------------------------------------------------------


def test_without_a_remote_builder_the_session_is_not_sent_to_the_sandbox_builder(monkeypatch):
    text = memory(monkeypatch, "gke")
    assert "sandbox.create(packages" not in text and "flyte.sandbox.create(name=" not in text
    assert "no image builder" in text and "`pip install --target`" in text and "`/tmp`" in text
    assert "ask the owner to publish an image" in text
    assert "build through `flyte.sandbox.create`" not in text  # the podman bullet too


def test_with_a_builder_the_sandbox_builder_is_still_recommended(monkeypatch):
    text = memory(monkeypatch, "union")
    assert "`flyte.sandbox.create(name=..., code=..., packages=[...])`" in text
    assert "build through `flyte.sandbox.create` instead." in text
    assert "`flyte.sandbox.create(packages=[...])`" not in memory(monkeypatch, "gke")


def test_an_oss_cluster_with_a_remote_builder_keeps_the_sandbox_advice(monkeypatch):
    import dataclasses

    from flyte_agent_factory import _session_config

    compute_profiles.use(monkeypatch, "gke")
    profile = _session_config._PROFILE
    assert profile is not None
    remote = dataclasses.replace(profile.backend, image_builder="remote")
    monkeypatch.setattr(_session_config, "_PROFILE", dataclasses.replace(profile, backend=remote))
    assert "flyte.sandbox.create(name=" in _instructions._project_memory(False)


def test_the_design_seed_is_the_same_everywhere_and_points_at_claude_md():
    seed = _design_seed.SEED
    assert "sandbox.create(packages" not in seed
    assert "CLAUDE.md" in seed
    assert "spot first" not in seed.lower()  # which capacity to try is the cluster's fact, not the seed's


def test_the_previous_seed_is_still_recognised_as_untouched():
    """A project seeded before #99 holds the old text; its hash must stay in `EARLIER_SEEDS`."""
    seed = _design_seed.SEED
    old = (
        seed.replace(
            "`MaxQueuedTimeExceededError` follow CLAUDE.md's guidance for this cluster: retry\n"
            "  if a fallback is declared, otherwise ask the owner. A job with no queue bound\n"
            "  waits forever and that is not a failure.",
            "`MaxQueuedTimeExceededError` fall back as CLAUDE.md's pattern for this\n"
            "  cluster says. A job with no queue bound waits forever and that is not a\n  failure.",
        )
        .replace(
            "how to get a new one on this cluster is in CLAUDE.md.",
            "use `flyte.sandbox.create(packages=[...])` when you genuinely need a\n  new one built.",
        )
        .replace(
            "fall back as CLAUDE.md's pattern for this\n  cluster says.",
            "fall back -- spot first, then on-demand with the\n  timeout cleared.",
        )
    )
    assert old != seed
    assert hashlib.sha256(old.encode()).hexdigest() in _design_seed.EARLIER_SEEDS


# --- criterion 10 and 11: the GPU request ----------------------------------------------------------------


def test_gpu_legs_per_cluster():
    gke = _compute_note.list_gpu_legs(compute_profiles.compute("gke"))
    assert gke == (Leg(True, 900, ("gpu-l4-spot",)),)  # the declared 600 s start, and five minutes
    union = _compute_note.list_gpu_legs(compute_profiles.compute("union"))
    assert union == (Leg(False, 300, ("gpu-t4",)),)  # the untainted T4, not the tainted pool that sorts first
    assert _compute_note.list_gpu_legs(compute_profiles.compute("union"), "L40s") == (
        Leg(False, 300, ("gpu-big",)),
    )
    assert _compute_note.list_gpu_legs(compute_profiles.compute("cpu")) == ()


def test_undeclared_legs_try_spot_then_on_demand_without_naming_a_pool():
    from flyte_agent_factory._profile_compute import Compute

    assert _compute_note.list_gpu_legs(Compute()) == (Leg(True, 300, ()), Leg(False, 300, ()))


def test_the_queue_bound_is_never_shorter_than_the_declared_start():
    from flyte_agent_factory._profile_compute import parse

    slow = parse(
        {
            "pools": [
                {
                    "name": "a",
                    "spot": True,
                    "accelerator": "T4",
                    "gpus": 1,
                    "scale_from_zero": True,
                    "startup_s": 1800,
                },
                {
                    "name": "b",
                    "spot": True,
                    "accelerator": "T4",
                    "gpus": 1,
                    "scale_from_zero": True,
                    "startup_s": 60,
                },
            ]
        }
    )
    [leg] = _compute_note.list_gpu_legs(slow)
    assert leg.queued_s >= 1800 and set(leg.pools) == {"a", "b"}


class FakeTask:
    """Records what `.override()` was given and fails the first calls as scripted."""

    def __init__(self, *failures: BaseException) -> None:
        self.pod_template: flyte.PodTemplate | str | None = None
        self.failures = list(failures)
        self.overrides: list[dict[str, Any]] = []

    def override(self, **kwargs: Any) -> FakeTask:
        self.overrides.append(kwargs)
        return self

    async def aio(self, *args: Any, **kwargs: Any) -> str:
        if self.failures:
            raise self.failures.pop(0)
        return "ran"


def run_on_gpu(cluster: str, task: FakeTask, **kwargs: Any) -> str:
    namespace: dict[str, Any] = {}
    exec(
        compile(_compute_note.render_gpu_snippet(compute_profiles.compute(cluster)), "<snippet>", "exec"),
        namespace,
    )
    return str(asyncio.run(namespace["run_on_gpu"](task, **kwargs)))


@pytest.mark.parametrize("cluster", sorted(compute_profiles.TABLES))
def test_the_snippet_is_python(cluster):
    ast.parse(_compute_note.render_gpu_snippet(compute_profiles.compute(cluster)))


def test_the_gke_snippet_requests_a_spot_l4_with_a_bounded_queue_and_the_toleration():
    task = FakeTask()
    assert run_on_gpu("gke", task) == "ran"
    [kw] = task.overrides
    assert kw["interruptible"] is True
    assert kw["resources"].gpu == "L4:1"
    assert kw["timeout"].max_queued_time >= timedelta(seconds=600) and kw["timeout"].max_runtime
    [toleration] = kw["pod_template"].pod_spec.tolerations
    assert (toleration.key, toleration.value, toleration.effect) == (
        "nvidia.com/gpu",
        "present",
        "NoSchedule",
    )


def test_the_union_snippet_requests_the_on_demand_t4_and_needs_no_toleration():
    task = FakeTask()
    run_on_gpu("union", task)
    [kw] = task.overrides
    assert kw["interruptible"] is False and kw["resources"].gpu == "T4:1"
    assert "pod_template" not in kw


def test_the_snippet_caps_cpu_and_memory_at_what_the_pool_has():
    from flyte_agent_factory._profile_compute import parse

    small = parse(
        {"pools": [{"name": "s", "spot": False, "accelerator": "T4", "gpus": 1, "cpu": 1, "memory": "4Gi"}]}
    )
    text = _compute_note.render_gpu_snippet(small)
    assert "cpu=1" in text and 'memory="4Gi"' in text


def test_an_undeclared_snippet_falls_back_from_spot_to_on_demand_after_an_infeasible_rejection():
    from flyte_agent_factory._profile_compute import Compute

    namespace: dict[str, Any] = {}
    exec(_compute_note.render_gpu_snippet(Compute()), namespace)
    task = FakeTask(flyte.errors.RuntimeUserError("InfeasibleError", "infeasible: spot pools have gpu=0"))
    assert asyncio.run(namespace["run_on_gpu"](task)) == "ran"
    assert [kw["interruptible"] for kw in task.overrides] == [True, False]
    assert all(kw["resources"].gpu == 1 for kw in task.overrides)


@pytest.mark.parametrize("cluster", ["union", "gke", "cpu", "none", "tainted_spot"])
def test_spot_guidance_includes_the_preemption_retry_budget(monkeypatch, cluster):
    text = memory(monkeypatch, cluster)
    assert "retried on the platform's budget, not out of your `retries`" in text


def test_gpu_task_failure_containing_infeasible_propagates_without_retry():
    from flyte_agent_factory._profile_compute import Compute

    namespace: dict[str, Any] = {}
    exec(_compute_note.render_gpu_snippet(Compute()), namespace)
    failure = flyte.errors.RuntimeUserError("ValueError", "the task found the problem infeasible")
    task = FakeTask(failure)
    with pytest.raises(flyte.errors.RuntimeUserError) as raised:
        asyncio.run(namespace["run_on_gpu"](task))
    assert raised.value is failure
    assert len(task.overrides) == 1


def test_a_queue_timeout_moves_to_the_next_leg_and_an_unrelated_error_does_not():
    from flyte_agent_factory._profile_compute import Compute

    namespace: dict[str, Any] = {}
    exec(_compute_note.render_gpu_snippet(Compute()), namespace)
    queued = FakeTask(flyte.errors.MaxQueuedTimeExceededError("queued too long"))
    assert asyncio.run(namespace["run_on_gpu"](queued)) == "ran"
    assert len(queued.overrides) == 2
    broken = FakeTask(flyte.errors.RuntimeUserError("ValueError", "the task itself failed"))
    with pytest.raises(flyte.errors.RuntimeUserError, match="the task itself failed"):
        asyncio.run(namespace["run_on_gpu"](broken))
    assert len(broken.overrides) == 1


def test_when_every_leg_fails_the_session_gets_a_plain_error():
    from flyte_agent_factory._profile_compute import Compute

    namespace: dict[str, Any] = {}
    exec(_compute_note.render_gpu_snippet(Compute()), namespace)
    task = FakeTask(*(flyte.errors.MaxQueuedTimeExceededError("no") for _ in range(2)))
    with pytest.raises(RuntimeError, match="no declared pool placed 1"):
        asyncio.run(namespace["run_on_gpu"](task))


def test_the_snippet_in_the_memory_handles_both_failures(monkeypatch):
    for cluster in ("union", "gke", "none"):
        text = memory(monkeypatch, cluster)
        assert "except flyte.errors.MaxQueuedTimeExceededError" in text
        assert 'if not str(exc).startswith("infeasible:")' in text  # an admission verdict, not any error text
        assert "max_runtime=max_runtime" in text  # every leg bounded both ways


# --- C1: two devices on different capacity ----------------------------------------------------------------


def test_with_devices_on_different_capacity_the_text_says_which_capacity_offers_each(monkeypatch):
    text = memory(monkeypatch, "mixed")
    assert "only spot pools offer it" not in text and "only on-demand pools offer it" not in text
    assert "`T4`: spot" in text and "`A100`: on-demand" in text
    assert "The declared GPU is `T4`" in text and "also declared: `A100`" in text
    assert 'GPU = "T4:1"' in text  # the default is the untainted device


def test_the_legs_for_each_device_follow_the_pools_that_offer_it():
    mixed = compute_profiles.compute("mixed")
    assert _compute_note.list_gpu_legs(mixed, "T4") == (
        Leg(True, 420, ("t4-spot",)),
    )  # 120 s start + five minutes
    assert _compute_note.list_gpu_legs(mixed, "A100") == (Leg(False, 300, ("a100-od",)),)


def test_the_snippet_lets_the_session_pick_the_device_default_first():
    snippet = _compute_note.render_gpu_snippet(compute_profiles.compute("mixed"))
    assert snippet.index('"T4:1": [(True, 420)]') < snippet.index('"A100:1": [(False, 300)]')
    task = FakeTask()
    run_on_gpu("mixed", task)
    run_on_gpu("mixed", task, gpu="A100:1")
    t4, a100 = task.overrides
    assert (t4["resources"].gpu, t4["interruptible"]) == ("T4:1", True) and "pod_template" not in t4
    assert (a100["resources"].gpu, a100["interruptible"]) == ("A100:1", False)
    [toleration] = a100["pod_template"].pod_spec.tolerations
    assert (toleration.key, toleration.value, toleration.effect) == ("dedicated", "gpu", "NoSchedule")


def test_a_device_with_spot_and_on_demand_pools_tries_spot_first_and_bounds_each_leg_by_its_pools():
    from flyte_agent_factory._profile_compute import parse

    both = parse(
        {
            "pools": [
                {
                    "name": "s",
                    "spot": True,
                    "accelerator": "L4",
                    "gpus": 1,
                    "scale_from_zero": True,
                    "startup_s": 900,
                },
                {"name": "d", "spot": False, "accelerator": "L4", "gpus": 1},
            ]
        }
    )
    assert _compute_note.list_gpu_legs(both) == (Leg(True, 1200, ("s",)), Leg(False, 300, ("d",)))


# --- C2: spot that CPU work cannot use ----------------------------------------------------------------------


def test_when_no_spot_pool_can_take_cpu_work_it_is_told_to_go_on_demand(monkeypatch):
    text = memory(monkeypatch, "tainted_spot")
    assert "CPU work goes on-demand" in text
    assert "Ask for spot first" not in text
    assert "await train.override(interruptible=True" not in text  # the spot-first CPU snippet


def test_gpu_only_and_tainted_spot_are_named_for_what_they_are(monkeypatch):
    assert "Spot here is GPU-only:" in memory(monkeypatch, "gke")
    assert "Spot here is GPU-only or tainted:" in memory(monkeypatch, "tainted_spot")


@pytest.mark.parametrize("cluster", ["union", "mixed", "none"])
def test_an_untainted_cpu_spot_pool_or_an_undeclared_cluster_keeps_spot_first(monkeypatch, cluster):
    text = memory(monkeypatch, cluster)
    assert "Ask for spot first for CPU work" in text
    assert "await train.override(interruptible=True" in text


# --- criterion 12: spend ----------------------------------------------------------------------------------


def test_the_spend_block_states_the_real_gpu_allowance(monkeypatch):
    compute_profiles.use(monkeypatch, "union")
    none = _instructions.spend_policy_block()
    assert "GPU: none pre-approved" in none
    assert 'child gpu-request --hours N --why "<what for>"' in none and "gpu-request --status" in none
    assert "GpuNotApprovedError" in none and "An `ask-human` answer is not an approval" in none
    assert "`ask-human --approve`" not in none
    compute_profiles.use(monkeypatch, "gke")
    four = _instructions.spend_policy_block()
    assert "GPU: 4 GPU-hours pre-approved" in four and "stopped" in four
    for text in (none, four):
        assert "profile threshold" not in text
        assert "paid cloud resource outside this run's child actions" in text


def test_cpu_spot_without_usable_on_demand_has_no_fallback(monkeypatch):
    import dataclasses

    from flyte_agent_factory import _session_config
    from flyte_agent_factory._profile_compute import parse

    compute = parse(
        {
            "pools": [
                {"name": "spot", "spot": True, "scale_from_zero": True, "startup_s": 900},
                {"name": "tainted", "spot": False, "taints": ["dedicated=yes:NoSchedule"]},
            ]
        }
    )
    assert _session_config._PROFILE is not None
    monkeypatch.setattr(
        _session_config, "_PROFILE", dataclasses.replace(_session_config._PROFILE, compute=compute)
    )
    text = _instructions._project_memory(False)
    assert "timedelta(seconds=1200)" in text
    assert "await train.override(interruptible=False" not in text
    assert "No usable on-demand CPU pool" in text


def test_no_usable_cpu_pool_does_not_recommend_on_demand(monkeypatch):
    import dataclasses

    from flyte_agent_factory import _session_config
    from flyte_agent_factory._profile_compute import parse

    compute = parse({"pools": [{"name": "tainted", "spot": False, "taints": ["dedicated=yes:NoSchedule"]}]})
    assert _session_config._PROFILE is not None
    monkeypatch.setattr(
        _session_config, "_PROFILE", dataclasses.replace(_session_config._PROFILE, compute=compute)
    )
    text = _instructions._project_memory(False)
    assert "No usable CPU pool" in text
    assert "child work runs on-demand" not in text
    assert "CPU work goes on-demand" not in text


def test_cpu_spot_fallback_uses_usable_on_demand_and_slowest_spot_start(monkeypatch):
    import dataclasses

    from flyte_agent_factory import _session_config
    from flyte_agent_factory._profile_compute import parse

    compute = parse(
        {
            "pools": [
                {"name": "fast", "spot": True},
                {"name": "slow", "spot": True, "scale_from_zero": True, "startup_s": 600},
                {"name": "demand", "spot": False},
                {
                    "name": "excluded",
                    "spot": True,
                    "scale_from_zero": True,
                    "startup_s": 1800,
                    "taints": ["dedicated=yes:NoSchedule"],
                },
            ]
        }
    )
    assert _session_config._PROFILE is not None
    monkeypatch.setattr(
        _session_config, "_PROFILE", dataclasses.replace(_session_config._PROFILE, compute=compute)
    )
    text = _instructions._project_memory(False)
    assert "timedelta(seconds=900)" in text
    assert "await train.override(interruptible=False" in text


@pytest.mark.parametrize(
    "effect,usable", [("NoSchedule", False), ("NoExecute", False), ("PreferNoSchedule", True)]
)
def test_cpu_pool_taint_effects(effect, usable):
    import dataclasses

    from flyte_agent_factory import _session_config
    from flyte_agent_factory._profile_compute import parse

    compute = parse({"pools": [{"name": "cpu", "spot": True, "taints": [f"dedicated=yes:{effect}"]}]})
    assert bool(_compute_note._list_cpu_pools(compute, True)) is usable
    if usable:
        assert _session_config._PROFILE is not None
        assert "PreferNoSchedule" in _compute_note.render_cluster_rules(
            dataclasses.replace(_session_config._PROFILE, compute=compute)
        )


def test_gke_has_no_cpu_recommendation(monkeypatch):
    text = memory(monkeypatch, "gke")
    assert "No usable CPU pool is declared" in text
    assert "Ask for spot first for CPU work" not in text
    assert "CPU work goes on-demand" not in text
    assert "child work runs on-demand" not in text


def test_gpu_only_spot_with_on_demand_cpu_recommends_on_demand():
    from flyte_agent_factory._profile_compute import parse

    compute = parse(
        {
            "pools": [
                {"name": "gpu", "spot": True, "accelerator": "L4", "gpus": 1},
                {"name": "cpu", "spot": False},
            ]
        }
    )
    assert (
        "Spot here is GPU-only: this guidance prefers on-demand for CPU work"
        in _compute_note._render_spot_rule(compute)
    )


def test_cpu_fallback_bounds_both_attempts_and_only_retries_queue_timeout(monkeypatch):
    import dataclasses

    from flyte_agent_factory import _session_config
    from flyte_agent_factory._profile_compute import parse

    compute = parse(
        {
            "pools": [
                {"name": "spot", "spot": True, "scale_from_zero": True, "startup_s": 600},
                {"name": "demand", "spot": False, "scale_from_zero": True, "startup_s": 1200},
                {
                    "name": "blocked",
                    "spot": False,
                    "scale_from_zero": True,
                    "startup_s": 3000,
                    "taints": ["dedicated=yes:NoExecute"],
                },
            ]
        }
    )
    assert _session_config._PROFILE is not None
    monkeypatch.setattr(
        _session_config, "_PROFILE", dataclasses.replace(_session_config._PROFILE, compute=compute)
    )
    text = _compute_note.render_cluster_rules(_session_config._PROFILE)
    snippet = text.split("```python\n", 1)[1].split("```", 1)[0]
    namespace: dict[str, Any] = {"flyte": flyte}
    exec("async def run(train):\n" + "\n".join("    " + line for line in snippet.splitlines()), namespace)
    task = FakeTask(flyte.errors.MaxQueuedTimeExceededError("queued"))
    asyncio.run(namespace["run"](task))
    assert [kw["interruptible"] for kw in task.overrides] == [True, False]
    assert [kw["timeout"].max_queued_time for kw in task.overrides] == [
        timedelta(seconds=900),
        timedelta(seconds=1500),
    ]
    for failure in (
        flyte.errors.RuntimeUserError("ValueError", "task failed"),
        flyte.errors.RuntimeUserError("ValueError", "the task found the problem infeasible"),
        flyte.errors.RuntimeUserError("InfeasibleError", "infeasible: no pool"),
    ):
        task = FakeTask(failure)
        with pytest.raises(flyte.errors.RuntimeUserError) as raised:
            asyncio.run(namespace["run"](task))
        assert raised.value is failure
        assert len(task.overrides) == 1


def test_cpu_guidance_acknowledges_untainted_gpu_pools_without_promising_capacity():
    from flyte_agent_factory._profile_compute import parse

    compute = parse({"pools": [{"name": "gpu", "spot": True, "accelerator": "L4", "gpus": 1}]})
    text = _compute_note._render_spot_rule(compute)
    assert "CPU-only" in text
    assert "untainted GPU" in text
    assert "may" in text
    assert "does not constrain placement" in text
    demand = parse(
        {
            "pools": [
                {"name": "gpu", "spot": False, "accelerator": "L4", "gpus": 1},
                {"name": "cpu", "spot": False},
            ]
        }
    )
    assert "untainted GPU" in _compute_note._render_spot_rule(demand)


def test_gpu_snippet_preserves_supplied_pod_template():
    from kubernetes.client import V1Container, V1PodSpec, V1Volume

    template = flyte.PodTemplate(
        pod_spec=V1PodSpec(
            containers=[V1Container(name="primary")],
            volumes=[V1Volume(name="data")],
            node_selector={"zone": "a"},
        ),
        labels={"app": "train"},
    )
    task = FakeTask()
    run_on_gpu("gke", task, pod_template=template)
    result = task.overrides[0]["pod_template"]
    assert result.pod_spec.volumes[0].name == "data"
    assert result.pod_spec.node_selector == {"zone": "a"} and result.labels == {"app": "train"}
    assert result.pod_spec.tolerations[0].key == "nvidia.com/gpu"
    assert template.pod_spec is not None
    assert not template.pod_spec.tolerations


def test_seed_defers_timeout_decision_to_profile_guidance():
    assert "fall back as" not in _design_seed.SEED
    assert "if a fallback is declared" in _design_seed.SEED


def test_full_cpu_advice_for_untainted_gpu_only_and_mixed_profiles(monkeypatch):
    import dataclasses

    from flyte_agent_factory import _session_config
    from flyte_agent_factory._profile_compute import parse

    assert _session_config._PROFILE is not None
    for pools in (
        [{"name": "gpu", "spot": True, "accelerator": "L4", "gpus": 1}],
        [{"name": "gpu", "spot": True, "accelerator": "L4", "gpus": 1}, {"name": "cpu", "spot": False}],
    ):
        profile = dataclasses.replace(_session_config._PROFILE, compute=parse({"pools": pools}))
        text = _compute_note.render_cluster_rules(profile)
        assert "untainted GPU" in text and "may" in text
        assert "No usable CPU pool" not in text
        assert "CPU work goes on-demand" not in text
        assert "prefers CPU-only" in text or "CPU-only pools are preferred" in text


def test_gpu_helper_preserves_real_inherited_template_and_rejects_named_template():
    from kubernetes.client import V1Container, V1PodSpec, V1Volume

    template = flyte.PodTemplate(
        pod_spec=V1PodSpec(containers=[V1Container(name="primary")], volumes=[V1Volume(name="data")])
    )
    env = flyte.TaskEnvironment(name="test-template", pod_template=template)

    @env.task
    async def task():
        pass

    namespace: dict[str, Any] = {}
    exec(_compute_note.render_gpu_snippet(compute_profiles.compute("gke")), namespace)
    result = namespace["gpu_pod_template"]("L4:1", task.pod_template)
    assert result.pod_spec.volumes[0].name == "data"
    assert result.pod_spec.tolerations[0].key == "nvidia.com/gpu"
    with pytest.raises(ValueError, match="named"):
        namespace["gpu_pod_template"]("L4:1", "named")
    assert "task.pod_template" in _compute_note.render_gpu_snippet(compute_profiles.compute("gke"))


def test_gpu_helper_uses_inherited_template_and_fails_closed():
    from kubernetes.client import V1Container, V1PodSpec, V1Volume

    template = flyte.PodTemplate(
        pod_spec=V1PodSpec(containers=[V1Container(name="primary")], volumes=[V1Volume(name="data")])
    )
    task = FakeTask()
    task.pod_template = template
    run_on_gpu("gke", task)
    assert task.overrides[0]["pod_template"].pod_spec.volumes[0].name == "data"
    task.pod_template = "named"
    with pytest.raises(ValueError, match="named"):
        run_on_gpu("gke", task)
    with pytest.raises(ValueError, match="preserve"):
        run_on_gpu("gke", task, pod_template=template)
    from flyte_agent_factory._profile_compute import Compute

    namespace: dict[str, Any] = {}
    exec(_compute_note.render_gpu_snippet(Compute()), namespace)
    with pytest.raises(ValueError, match="preserve"):
        asyncio.run(namespace["run_on_gpu"](task, pod_template=template))


@pytest.mark.parametrize("effect", ["NoSchedule", "NoExecute"])
@pytest.mark.parametrize("spot", [True, False])
def test_cpu_guidance_distinguishes_blocked_pool_from_absent_with_gpu(effect, spot):
    from flyte_agent_factory._profile_compute import parse

    gpu = {"name": "gpu", "spot": spot, "accelerator": "L4", "gpus": 1}
    cpu = {"name": "cpu", "spot": spot, "taints": [f"dedicated=yes:{effect}"]}
    absent = _compute_note._render_spot_rule(parse({"pools": [gpu]}))
    blocked = _compute_note._render_spot_rule(parse({"pools": [gpu, cpu]}))
    assert "No CPU-only pool is declared" in absent
    assert "No usable CPU-only pool is declared" in blocked
    assert "tolerations" in blocked
    assert "untainted GPU" in blocked
