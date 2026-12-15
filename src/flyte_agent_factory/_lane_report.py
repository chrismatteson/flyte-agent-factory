"""Shard outcomes and helpers for reporting a lane result."""

from __future__ import annotations

import dataclasses
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from flyte_agent_factory._errors import REMOTE_ERRORS


@dataclasses.dataclass
class ShardEnd:
    """How one shard ended: `problem` is empty when the child reported pytest's `code`."""

    index: int
    code: int = 0
    tail: str = ""
    junit: str = ""
    kind: str = ""
    action: str = ""
    seconds: float = 0.0
    #: "unplaced" (no capacity on spot or on-demand), "unreported" (no result even on its retry), "setup"
    #: (its child ran but could not set up the lane, on its retry too), "ran out" (hit its own max_runtime on
    #: spot), "out of memory" (its child hit its memory limit, the change's doing: the limit is the same
    #: on-demand), "short" (hit the shorter max_runtime its retry had left after the first attempt) or
    #: "no time left" (the budget had too little left to submit its retry after waiting for capacity) or
    #: "no slot" (the wait for a concurrency slot left too little to submit at all, or another shard found
    #: no capacity first and closed the request: nothing was submitted, or its queued child's abort is
    #: confirmed).
    problem: str = ""
    runtime_s: int = 0
    memory: str = ""
    #: For "short": how the first attempt ended ("unplaced", "unreported" or "setup"), which the report names.
    first: str = ""


def _label_problem(problem: str) -> str:
    return "incomplete" if problem in {"observed capacity", "infrastructure", "uncertain"} else "did not run"


def _describe_observed_capacity(ends: Sequence[ShardEnd]) -> list[str]:
    observed = [end for end in ends if end.problem == "observed capacity"]
    if not observed:
        return []
    # Each tail names the bounds its shard waited ("past 120 s spot + 180 s on-demand"); shards that waited
    # the same bounds are said once, and so is the abort, which a reader needs once to trust the line.
    bounds = dict.fromkeys(end.tail.removeprefix("no capacity: ") for end in observed)
    return [
        f"{len(observed)} of {len(ends)} shards observed queued "
        + "; ".join(bounds)
        + "; terminal abort confirmed"
    ]


def _describe_capacity_waits(ends: Sequence[ShardEnd]) -> list[str]:
    """Return the capacity lines for shards whose wait (for a slot, or for placement) left no time."""
    parts = []
    if slot := [end for end in ends if end.problem == "no slot"]:
        parts.append(f"{len(slot)} of {len(ends)} shards {slot[0].tail}")
    if late := sum(end.problem == "no time left" for end in ends):
        parts.append(
            f"{late} of {len(ends)} shards had no budget left for a retry after waiting for capacity"
        )
    return parts


def _name_kind(spot: bool) -> str:
    return "spot" if spot else "on-demand"


def _explain_short(end: ShardEnd) -> str:
    """Say how long a shard's retry had, and after what, for a shard that ran out of it."""
    before = "on-demand" if end.kind == "spot" else "spot"
    after = {
        "unreported": f"its {before} child failed before reporting",
        "setup": f"its {before} child could not set up the lane",
    }.get(end.first, f"no {before} capacity")
    return f"ran out of the {end.runtime_s}s {end.kind} left after {after}"


def _name_files(files: Sequence[str], most: int = 3) -> str:
    """Name a shard's files for a line of output: the first `most`, then how many more."""
    named = " ".join(files[:most])
    return named + (f" and {len(files) - most} more" if len(files) > most else "")


def _find_marker(pytest_args: Sequence[str]) -> str:
    """Return the lane's marker expression: the last `-m`, as pytest takes it, else "slow"."""
    marker = "slow"
    for flag, value in zip(pytest_args, pytest_args[1:], strict=False):
        if flag == "-m":
            marker = value
    return marker


def _combine_lane_codes(codes: list[int]) -> int:
    """Return pytest's code for shards that ended with `codes`: the highest but 5 ("nothing selected")."""
    real = [c for c in codes if c != 5]
    return max(real) if real else 5


def _report_file(values: dict[str, Any], name: str, position: str) -> Any:
    """Return the report File output `name`, also when the server only gives positional names."""
    if name in values:
        return values[name]
    # Older SDK interfaces expose tuple output names (o0, o1, ...) even for a named ContainerTask, and their
    # order is not the declared one everywhere: OSS Flyte sorts them by name. Each report is the file the
    # task wrote under its output name, so the file's own name identifies it.
    named = [
        value
        for key, value in values.items()
        if key[:1] == "o" and key[1:].isdigit() and str(getattr(value, "path", "")).rsplit("/", 1)[-1] == name
    ]
    return named[0] if len(named) == 1 else values[position]


async def read_outputs(values: dict[str, Any]) -> tuple[int, str, str]:
    """Read the named ContainerTask outputs, including its file-backed reports."""
    code = int(values["code"] if "code" in values else values["o0"])
    tail = _report_file(values, "tail", "o1")
    junit = _report_file(values, "junit", "o2")
    with tempfile.TemporaryDirectory(prefix="lane-report-") as directory:
        base = Path(directory)
        try:
            await tail.download(str(base / "tail"))
            await junit.download(str(base / "junit"))
            return code, (base / "tail").read_text(errors="replace"), (base / "junit").read_text()
        except REMOTE_ERRORS as exc:
            # The exit code is authoritative even when the report objects are unavailable.
            print(f"slow lane: could not fetch the report ({exc})", file=sys.stderr)
            return code, "(remote report could not be fetched)\n", ""
