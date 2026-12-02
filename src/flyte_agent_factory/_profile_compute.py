"""The profile's `[compute]` table: what the cluster offers, as its owner declares it.

Nothing here asks the cluster: a pool that is scaled to zero is invisible to it, and what a node pool
tolerates, costs and takes minutes to start is not in the API. The owner writes it down once and every
session is told the same facts (`_compute_note`). Absent or poolless, the cluster is "undeclared".
Nothing from the factory is imported here, as in `_profile_resources`.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ._profile_resources import _MEMORY

if TYPE_CHECKING:
    from ._profile import Profile

EFFECTS = ("NoSchedule", "PreferNoSchedule", "NoExecute")
# Names, devices and taints are written into the snippet sessions are shown (`_compute_note`), so they must be
# plain tokens: a quote or a newline in one would make that Python source invalid or change what it does.
_TOKEN = r"[A-Za-z0-9_./-]+"
_PLAIN = re.compile(_TOKEN)
_TAINT = re.compile(rf"({_TOKEN})(?:=({_TOKEN})?)?:(\w+)")
_COMPUTE_KEYS = ("project_gpu_hours", "pools")
_POOL_KEYS = (
    "name",
    "spot",
    "accelerator",
    "gpus",
    "cpu",
    "memory",
    "taints",
    "scale_from_zero",
    "startup_s",
)


class ComputeError(ValueError):
    """A `[compute]` table the profile cannot have; `_profile.parse` reports it as a `ProfileError`."""


@dataclass(frozen=True)
class Taint:
    key: str
    value: str
    effect: str

    def __str__(self) -> str:
        return f"{self.key}={self.value}:{self.effect}" if self.value else f"{self.key}:{self.effect}"


@dataclass(frozen=True)
class Pool:
    name: str
    spot: bool  # interruptible (spot or preemptible) capacity
    accelerator: str = ""  # a `flyte.GPU` device name; empty: a CPU-only pool
    gpus: int = 0  # GPUs per node; 1 or more exactly when there is an accelerator
    cpu: int = 0  # allocatable vCPU per node; 0: not stated
    memory: str = ""  # allocatable memory per node, a Kubernetes quantity; empty: not stated
    taints: tuple[Taint, ...] = ()
    scale_from_zero: bool = False
    startup_s: int = 0  # seconds from the request to a placed pod when the pool has no node


@dataclass(frozen=True)
class Compute:
    pools: tuple[Pool, ...] = ()  # empty: the cluster is undeclared
    project_gpu_hours: float = 0.0  # GPU-hours a project may use without asking

    @property
    def is_declared(self) -> bool:
        """Whether the profile declares any node pools at all."""
        return bool(self.pools)

    def list_gpu_pools(self, accelerator: str = "") -> tuple[Pool, ...]:
        """Return the pools with a GPU (only those of `accelerator`, when given): spot first, then by name."""
        found = [p for p in self.pools if p.accelerator and accelerator in ("", p.accelerator)]
        return tuple(sorted(found, key=lambda p: (not p.spot, p.name)))


def read_allowance(profile: Profile | None) -> float:
    """Return the GPU-hours a project may use without asking; 0 without a profile."""
    return profile.compute.project_gpu_hours if profile is not None else 0.0


def _check_int(value: object, at: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ComputeError(f"{at} must be a whole number, {minimum} or more")
    return value


def _check_bool(value: object, at: str) -> bool:
    if not isinstance(value, bool):
        raise ComputeError(f"{at} must be true or false")
    return value


def _check_token(value: object, at: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ComputeError(f"{at} must be a non-empty string")
    if not _PLAIN.fullmatch(value):
        raise ComputeError(f"{at} must be letters, digits and . _ / - only, got {value!r}")
    return value


def _parse_taint(value: object, at: str) -> Taint:
    match = _TAINT.fullmatch(value) if isinstance(value, str) else None
    if not match or match[3] not in EFFECTS:
        raise ComputeError(
            f'{at} must be "key[=value]:Effect" of letters, digits and . _ / -, '
            f"with Effect one of {', '.join(EFFECTS)}; got {value!r}"
        )
    return Taint(match[1], match[2] or "", match[3])


def _check_accelerator(value: object, at: str) -> str:
    _check_token(value, at)
    import flyte  # the SDK knows its device names; its error lists them

    try:
        flyte.GPU(device=value, quantity=1)  # type: ignore[arg-type]
    except ValueError as exc:
        raise ComputeError(f"{at}: {exc}") from exc
    return str(value)


def _parse_pool(table: object, index: int) -> Pool:
    if not isinstance(table, Mapping):
        raise ComputeError(f"[compute.pools] entry {index} must be a table")
    name = table.get("name")
    name = _check_token(name, f"[compute.pools] entry {index}: name")
    at = f"[compute.pools] {name}"
    if unknown := sorted(set(table) - set(_POOL_KEYS)):
        raise ComputeError(f"{at}: unknown key {unknown[0]}; one of {', '.join(_POOL_KEYS)}")
    if "spot" not in table:
        raise ComputeError(f"{at}: spot is required (true or false)")
    spot = _check_bool(table["spot"], f"{at}: spot")
    accelerator = (
        _check_accelerator(table["accelerator"], f"{at}: accelerator") if "accelerator" in table else ""
    )
    if accelerator and "gpus" not in table:
        raise ComputeError(f"{at}: gpus is required with accelerator")
    if "gpus" in table and not accelerator:
        raise ComputeError(f"{at}: gpus needs accelerator")
    gpus = _check_int(table["gpus"], f"{at}: gpus", 1) if "gpus" in table else 0
    cpu = _check_int(table["cpu"], f"{at}: cpu", 1) if "cpu" in table else 0
    memory = table.get("memory", "")
    if not isinstance(memory, str) or (memory and not _MEMORY.fullmatch(memory)):
        raise ComputeError(f'{at}: memory must be a Kubernetes quantity string such as "15Gi"')
    taints = table.get("taints", [])
    if not isinstance(taints, list):
        raise ComputeError(f"{at}: taints must be a list of strings")
    scale = (
        _check_bool(table["scale_from_zero"], f"{at}: scale_from_zero")
        if "scale_from_zero" in table
        else False
    )
    startup = _check_int(table["startup_s"], f"{at}: startup_s", 0) if "startup_s" in table else 0
    if startup and not scale:
        raise ComputeError(f"{at}: startup_s needs scale_from_zero = true")
    return Pool(
        name=name,
        spot=spot,
        accelerator=accelerator,
        gpus=gpus,
        cpu=cpu,
        memory=memory,
        taints=tuple(_parse_taint(t, f"{at}: taints") for t in taints),
        scale_from_zero=scale,
        startup_s=startup,
    )


def parse(table: Mapping[str, Any]) -> Compute:
    """Return the `[compute]` table of a profile; an empty one is `Compute()`, an undeclared cluster.

    Raises `ComputeError` for an unknown key, a wrong type or an inconsistent pool.
    """
    if unknown := sorted(set(table) - set(_COMPUTE_KEYS)):
        raise ComputeError(f"[compute] {unknown[0]}: unknown key; one of {', '.join(_COMPUTE_KEYS)}")
    hours = table.get("project_gpu_hours", 0)
    if (
        isinstance(hours, bool)
        or not isinstance(hours, (int, float))
        or not math.isfinite(hours)
        or hours < 0
    ):
        raise ComputeError("[compute] project_gpu_hours must be a finite number of GPU-hours, 0 or more")
    raw = table.get("pools", [])
    if not isinstance(raw, list):
        raise ComputeError("[compute] pools must be an array of tables ([[compute.pools]])")
    pools = tuple(_parse_pool(t, i) for i, t in enumerate(raw, 1))
    names = [p.name for p in pools]
    if len(set(names)) != len(names):
        raise ComputeError(f"[compute.pools] name must be unique, got {names}")
    return Compute(pools=pools, project_gpu_hours=float(hours))
