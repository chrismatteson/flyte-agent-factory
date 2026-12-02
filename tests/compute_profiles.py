"""Synthetic cluster descriptions for the compute tests: one `[compute]` table per cluster shape.

"Union-like" is spot CPU pools with no GPU, an on-demand T4 and a tainted L40s; "GKE-like" is an OSS backend
with a spot L4 pool that scales from zero behind a taint and has no remote image builder. Pool names are
made up: no real cluster's names belong in this repo.
"""

from __future__ import annotations

import dataclasses
import tomllib
from typing import Any

import pytest

from flyte_agent_factory import _profile_compute, _session_config

UNION_LIKE = """
[compute]
project_gpu_hours = 0

[[compute.pools]]
name = "cpu-spot-a"
spot = true
cpu = 4
memory = "7Gi"

[[compute.pools]]
name = "cpu-spot-b"
spot = true
cpu = 8
memory = "15Gi"

[[compute.pools]]
name = "gpu-t4"
spot = false
accelerator = "T4"
gpus = 1
cpu = 4
memory = "15Gi"

[[compute.pools]]
name = "gpu-big"
spot = false
accelerator = "L40s"
gpus = 1
taints = ["example.com/gpu=big:NoSchedule"]
"""

GKE_LIKE = """
[compute]
project_gpu_hours = 4

[[compute.pools]]
name = "gpu-l4-spot"
spot = true
accelerator = "L4"
gpus = 1
cpu = 4
memory = "15Gi"
taints = ["nvidia.com/gpu=present:NoSchedule"]
scale_from_zero = true
startup_s = 600
"""

CPU_ONLY = """
[compute]

[[compute.pools]]
name = "cpu-spot"
spot = true
cpu = 4

[[compute.pools]]
name = "cpu-demand"
spot = false
cpu = 8
"""

# On-demand A100 behind a taint, spot T4 with none, and CPU pools of both kinds: two devices that no single
# "A GPU means interruptible=..." sentence is true of.
MIXED = """
[compute]

[[compute.pools]]
name = "cpu-demand"
spot = false
cpu = 8

[[compute.pools]]
name = "cpu-spot"
spot = true
cpu = 4

[[compute.pools]]
name = "a100-od"
spot = false
accelerator = "A100"
gpus = 8
taints = ["dedicated=gpu:NoSchedule"]

[[compute.pools]]
name = "t4-spot"
spot = true
accelerator = "T4"
gpus = 1
scale_from_zero = true
startup_s = 120
"""

# The only spot pool is tainted CPU: spot-first would queue every CPU child for a pool it cannot use.
TAINTED_SPOT = """
[compute]

[[compute.pools]]
name = "cpu-spot-tainted"
spot = true
cpu = 4
taints = ["example.com/spot=true:NoSchedule"]

[[compute.pools]]
name = "cpu-demand"
spot = false
cpu = 8
"""

TABLES = {
    "union": UNION_LIKE,
    "gke": GKE_LIKE,
    "cpu": CPU_ONLY,
    "mixed": MIXED,
    "tainted_spot": TAINTED_SPOT,
}


def table(name: str) -> dict[str, Any]:
    """Return the `[compute]` table of fixture `name`, as the TOML parser hands it over."""
    return dict(tomllib.loads(TABLES[name])["compute"])


def compute(name: str) -> _profile_compute.Compute:
    return _profile_compute.parse(table(name))


def use(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Make the session render for cluster `name`, a key of `TABLES`; "none" is the undeclared one."""
    profile = _session_config._PROFILE
    assert profile is not None
    declared = _profile_compute.Compute() if name == "none" else compute(name)
    changes: dict[str, Any] = {"compute": declared}
    if name == "gke":
        changes["backend"] = dataclasses.replace(profile.backend, kind="oss", image_builder="")
    monkeypatch.setattr(_session_config, "_PROFILE", dataclasses.replace(profile, **changes))
