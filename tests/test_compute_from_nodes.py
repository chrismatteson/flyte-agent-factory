"""`ops/compute_from_nodes.py` drafts a `[compute]` table from a node list."""

from __future__ import annotations

import tomllib
from typing import Any

from flyte_agent_factory import _profile_compute
from ops import compute_from_nodes


def node(
    name: str, labels: dict[str, str], allocatable: dict[str, str], taints: list[dict[str, str]] | None = None
):
    return {
        "metadata": {"name": name, "labels": labels},
        "spec": {"taints": taints or []},
        "status": {"allocatable": allocatable},
    }


def parse(nodes: list[dict[str, Any]]) -> _profile_compute.Compute:
    text = compute_from_nodes.draft({"items": nodes})
    return _profile_compute.parse(tomllib.loads(text)["compute"])


GKE = [
    node(
        "gke-1",
        {
            "cloud.google.com/gke-nodepool": "gpu-l4-spot",
            "cloud.google.com/gke-spot": "true",
            "cloud.google.com/gke-accelerator": "nvidia-l4",
        },
        {"cpu": "3920m", "memory": "15283144Ki", "nvidia.com/gpu": "1"},
        [
            {"key": "nvidia.com/gpu", "value": "present", "effect": "NoSchedule"},
            {"key": "node.kubernetes.io/not-ready", "effect": "NoExecute"},
        ],
    ),
    node(
        "gke-2",
        {"cloud.google.com/gke-nodepool": "gpu-l4-spot", "cloud.google.com/gke-spot": "true"},
        {"cpu": "3920m"},
    ),
    node("gke-3", {"cloud.google.com/gke-nodepool": "cpu-pool"}, {"cpu": "7910m", "memory": "28Gi"}),
]


def test_a_gke_node_list_drafts_its_pools_spot_gpu_and_taints():
    compute = parse(GKE)
    cpu, gpu = compute.pools  # by name
    assert (cpu.name, cpu.spot, cpu.accelerator, cpu.cpu, cpu.memory) == ("cpu-pool", False, "", 7, "28Gi")
    assert (gpu.name, gpu.spot, gpu.accelerator, gpu.gpus, gpu.cpu, gpu.memory) == (
        "gpu-l4-spot",
        True,
        "L4",
        1,
        3,
        "14Gi",
    )
    assert gpu.taints == (
        _profile_compute.Taint("nvidia.com/gpu", "present", "NoSchedule"),
    )  # not the transient one


def test_an_eks_node_list_names_pools_by_nodegroup_and_reads_spot_and_device():
    compute = parse(
        [
            node(
                "ip-1",
                {
                    "eks.amazonaws.com/nodegroup": "ng-gpu",
                    "eks.amazonaws.com/capacityType": "SPOT",
                    "k8s.amazonaws.com/accelerator": "nvidia-tesla-t4",
                },
                {"cpu": "4", "memory": "16Gi", "nvidia.com/gpu": "1"},
            ),
            node(
                "ip-2",
                {
                    "node.kubernetes.io/instance-type": "m5.large",
                    "eks.amazonaws.com/capacityType": "ON_DEMAND",
                },
                {"cpu": "2"},
            ),
        ]
    )
    by_name = {p.name: p for p in compute.pools}
    assert (by_name["ng-gpu"].spot, by_name["ng-gpu"].accelerator, by_name["ng-gpu"].gpus) == (True, "T4", 1)
    assert by_name["m5.large"].spot is False


def test_karpenter_spot_and_the_gpu_product_label_are_read():
    [pool] = parse(
        [
            node(
                "k-1",
                {
                    "karpenter.sh/nodepool": "gpu",
                    "karpenter.sh/capacity-type": "spot",
                    "nvidia.com/gpu.product": "NVIDIA-L40S",
                },
                {"nvidia.com/gpu": "2"},
            )
        ]
    ).pools
    assert (pool.spot, pool.accelerator, pool.gpus) == (True, "L40s", 2)


def test_what_a_node_list_cannot_show_is_a_comment_not_a_guess():
    text = compute_from_nodes.draft({"items": GKE})
    assert "# scale_from_zero" in text and "# startup_s" in text and "scaled to zero" in text
    [pool] = parse(
        [node("n", {"cloud.google.com/gke-accelerator": "mystery-gpu"}, {"nvidia.com/gpu": "1"})]
    ).pools
    assert pool.accelerator == ""  # an unknown device is not invented
    unknown = compute_from_nodes.draft(
        {"items": [node("n", {"cloud.google.com/gke-accelerator": "mystery-gpu"}, {"nvidia.com/gpu": "1"})]}
    )
    assert "device is unknown (mystery-gpu)" in unknown


def test_an_empty_node_list_drafts_an_undeclared_cluster():
    assert not parse([]).is_declared
