"""Draft a profile's `[compute]` table from `kubectl get nodes -o json`.

    kubectl get nodes -o json | python ops/compute_from_nodes.py

Nodes show a pool's name, spot capacity, GPU, allocatable CPU and memory, and taints. They cannot show
`scale_from_zero` or `startup_s`, and a pool scaled to zero has no node to read: both are for the owner to
add. What cannot be read is written as a comment. Check the draft before it goes in the profile.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

# Run under `uv run`, which does not install this project (`package = false`).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from flyte._internal.runtime.resources_serde import ACCELERATOR_DEVICE_MAP

from flyte_agent_factory import _profile_resources

#: Node labels that name the pool, first match wins; the instance type is the last resort.
_POOL_LABELS = (
    "cloud.google.com/gke-nodepool",
    "eks.amazonaws.com/nodegroup",
    "karpenter.sh/nodepool",
    "node.kubernetes.io/instance-type",
)
#: (label, value that means spot).
_SPOT_LABELS = (
    ("cloud.google.com/gke-spot", "true"),
    ("cloud.google.com/gke-preemptible", "true"),
    ("eks.amazonaws.com/capacityType", "SPOT"),
    ("karpenter.sh/capacity-type", "spot"),
)
_ACCELERATOR_LABELS = (
    "cloud.google.com/gke-accelerator",
    "nvidia.com/gpu.product",
    "k8s.amazonaws.com/accelerator",
)
#: Taints the cluster puts on nodes itself, which come and go: not the pool's.
_TRANSIENT_TAINTS = ("node.kubernetes.io/", "node.cloudprovider.kubernetes.io/")
_GPU_RESOURCE = "nvidia.com/gpu"


def _simplify(value: str) -> str:
    """Return a device name or label value in one comparable spelling: `Tesla-T4` and `T4` both give `t4`."""
    text = re.sub(r"[_\s]+", "-", value.lower())
    return re.sub(r"^(nvidia-)?(tesla-)?", "", text)


#: Every spelling a node label may use for a device, to the SDK's device name.
_DEVICES = {
    spelling: device
    for device, label in ACCELERATOR_DEVICE_MAP.items()
    if " " not in device
    for spelling in (_simplify(device), _simplify(label))
}


def _read_accelerator(labels: Mapping[str, str]) -> tuple[str, str]:
    """Return the SDK device name and, when the label is not one the SDK knows, the label as written."""
    for key in _ACCELERATOR_LABELS:
        if key in labels:
            return _DEVICES.get(_simplify(labels[key]), ""), labels[key]
    return "", ""


def _draft_pool(node: Mapping[str, Any]) -> dict[str, Any]:
    labels = node.get("metadata", {}).get("labels", {})
    allocatable = node.get("status", {}).get("allocatable", {})
    device, written = _read_accelerator(labels)
    memory = _profile_resources.memory_bytes(allocatable["memory"]) if "memory" in allocatable else 0
    return {
        "name": next((labels[k] for k in _POOL_LABELS if k in labels), node["metadata"]["name"]),
        "spot": any(labels.get(key) == value for key, value in _SPOT_LABELS),
        "accelerator": device,
        "unknown_accelerator": written if written and not device else "",
        "gpus": int(allocatable.get(_GPU_RESOURCE, 0)),
        "cpu": int(_profile_resources.cpu_cores(allocatable["cpu"])) if "cpu" in allocatable else 0,
        "memory": f"{int(memory / 2**30)}Gi" if memory >= 2**30 else "",
        "taints": [
            f"{t['key']}={t['value']}:{t['effect']}" if t.get("value") else f"{t['key']}:{t['effect']}"
            for t in node.get("spec", {}).get("taints", [])
            if not t["key"].startswith(_TRANSIENT_TAINTS)
        ],
    }


def _render(pool: Mapping[str, Any]) -> list[str]:
    lines = ["[[compute.pools]]", f"name = {json.dumps(pool['name'])}", f"spot = {str(pool['spot']).lower()}"]
    if pool["accelerator"] and pool["gpus"]:
        lines += [f"accelerator = {json.dumps(pool['accelerator'])}", f"gpus = {pool['gpus']}"]
    elif pool["gpus"]:
        label = pool["unknown_accelerator"] or "no accelerator label"
        lines.append(
            f"# {pool['gpus']} GPU(s) per node, but the device is unknown ({label}): add accelerator and gpus"
        )
    if pool["cpu"]:
        lines.append(f"cpu = {pool['cpu']}")
    if pool["memory"]:
        lines.append(f"memory = {json.dumps(pool['memory'])}")
    if pool["taints"]:
        lines.append(f"taints = {json.dumps(pool['taints'])}")
    lines += [
        "# scale_from_zero = true   # a node list cannot show this",
        "# startup_s = 600         # nor this",
    ]
    return lines


def draft(nodes: Mapping[str, Any]) -> str:
    """Return a `[compute]` table for the node list `kubectl get nodes -o json` printed."""
    pools: dict[str, dict[str, Any]] = {}
    for node in nodes.get("items", []):
        pool = _draft_pool(node)
        pools.setdefault(pool["name"], pool)  # the first node of a pool speaks for it
    lines = [
        "# Drafted from `kubectl get nodes`: check it. A pool scaled to zero has no node, so is missing.",
        "[compute]",
        "project_gpu_hours = 0   # GPU-hours a project may use without asking",
    ]
    for name in sorted(pools):
        lines += ["", *_render(pools[name])]
    return "\n".join(lines) + "\n"


def main() -> None:
    """Print the draft for the node list on standard input."""
    argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    ).parse_args()
    sys.stdout.write(draft(json.load(sys.stdin)))


if __name__ == "__main__":
    main()
