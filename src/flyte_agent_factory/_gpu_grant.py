"""The session's side of the GPU approval: ask for GPU-hours, and be refused a GPU task until granted.

The protocol (the supervisor's half is `_gpu_budget`):

- No GPU use is pre-approved at the default allowance of 0. The session runs
  `python -m flyte_agent_factory.child gpu-request --hours N --why "<what for>"`, which writes
  `.flyte/gpu-request.json` next to the ledger `.flyte/gpu.json`. The supervisor turns it into an owner
  approval request and, on a yes, adds N to `granted_h` in the ledger and tells the session.
  `gpu-request --status` prints where that stands. An ordinary `ask-human` answer is never a grant.
- `attach()` installs a gate (`child.install_gpu_gate`) on the SDK function both remote controllers
  call, with the full wire `TaskTemplate`, before a child action is created.
  A template that asks for a GPU raises
  `GpuNotApprovedError` unless the ledger says GPU work is authorized. CPU templates never read the ledger.

The gate is in-process enforcement for sessions that use `attach()`. It is not a security boundary against
a session that bypasses `attach()` (submitting from a process that never attached, say): the supervisor's
backstop, which stops recorded GPU children when nothing is approved, is what covers that.
"""

from __future__ import annotations

import fcntl
import json
import math
import time
import uuid
from pathlib import Path
from typing import Any

from flyte_agent_factory._bridge_common import _write_atomic

LEDGER = Path(".flyte") / "gpu.json"
REQUEST = Path(".flyte") / "gpu-request.json"

#: What the session runs; quoted in every message that tells it to ask.
REQUEST_COMMAND = 'python -m flyte_agent_factory.child gpu-request --hours N --why "<what for>"'
STATUS_COMMAND = "python -m flyte_agent_factory.child gpu-request --status"


class GpuNotApprovedError(RuntimeError):
    """A task asked for a GPU while no GPU-hours are approved for this project."""


def sum_used_hours(children: dict[str, dict[str, Any]]) -> float:
    """Return GPU-hours used: GPUs x placed time, summed over the ledger's children."""
    return float(sum(e["gpus"] * e["placed_s"] for e in children.values()) / 3600)


# --- the gate --------------------------------------------------------------------------------------


def explain_refusal(base: str | Path, run: str) -> str:
    """Return why GPU work is not authorized for `run` by the ledger under `base`, or "" when it is.

    Authorized means the ledger exists, is for this run, is not closed, and has hours left to use.
    """
    path = Path(base) / LEDGER
    try:
        ledger = json.loads(path.read_text())
        if not isinstance(ledger, dict):
            raise ValueError("not an object")
        limit = float(ledger.get("allowance_h") or 0) + float(ledger.get("granted_h") or 0)
        used = sum_used_hours(ledger.get("children") or {})
    except FileNotFoundError:
        return "the supervisor has no GPU ledger for this run yet, so no GPU-hours are approved"
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return "the GPU ledger is unreadable, so no GPU-hours can be shown to be approved"
    if str(ledger.get("run") or "") != run:
        return "the GPU ledger is for another run (the supervisor refreshes it each pass)"
    if ledger.get("closed"):
        return "GPU work is closed for this project: its approved GPU-hours were not extended"
    if not math.isfinite(limit) or not limit > used:  # a NaN limit authorizes nothing
        return f"{used:.1f} of {limit:g} approved GPU-hours are used"
    return ""


def render_gate_message(why: str) -> str:
    """Return what a refused GPU submission raises with: why, and the command that asks for GPU-hours."""
    return (
        f"GPU work is not approved: {why}. Run `{REQUEST_COMMAND}` and wait for the approval message "
        f"(or poll `{STATUS_COMMAND}`), then submit again. CPU tasks are unaffected."
    )


# --- the request -----------------------------------------------------------------------------------


def parse_hours(text: str) -> float:
    """Parse `--hours`: a finite number above zero; raises `ValueError` otherwise."""
    try:
        hours = float(text)
    except ValueError:
        hours = math.nan
    if not math.isfinite(hours) or hours <= 0:
        raise ValueError(f"hours must be a finite number above 0, not {text!r}")
    return hours


def read_request(base: str | Path) -> dict[str, Any] | None:
    """Return the request the session last filed, or None when there is none or it is unreadable."""
    try:
        request = json.loads((Path(base) / REQUEST).read_text())
        hours = parse_hours(str(request["hours"]))  # the file is the session's: hold it to the CLI's rule
        return {
            "id": str(request["id"]),
            "hours": hours,
            "why": str(request["why"]),
            "at": float(request["at"]),
            "run": str(request.get("run") or ""),
        }
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _read_ledger(base: str | Path) -> dict[str, Any]:
    try:
        ledger = json.loads((Path(base) / LEDGER).read_text())
    except (OSError, ValueError):
        return {}
    return ledger if isinstance(ledger, dict) else {}


def _read_pending(base: str | Path, run: str) -> dict[str, Any] | None:
    """Return the filed request the supervisor has not answered yet, if it is for this run."""
    request = read_request(base)
    if request is None or request["run"] != run:
        return None
    if request["id"] in (_read_ledger(base).get("handled") or {}):
        return None
    return request


def file_request(base: str | Path, hours: float, why: str, run: str) -> tuple[dict[str, Any], bool]:
    """Write a GPU request for the supervisor; return it and whether it is new.

    A request still waiting for the owner is not replaced: asking twice must not ask the owner twice.
    """
    base = Path(base)
    path = base / REQUEST
    path.parent.mkdir(parents=True, exist_ok=True)
    # Two requests at once must not both be filed: the check and the write happen under one lock.
    with open(path.with_name(path.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _file_request_locked(path, base, hours, why, run)


def _file_request_locked(
    path: Path, base: Path, hours: float, why: str, run: str
) -> tuple[dict[str, Any], bool]:
    if (waiting := _read_pending(base, run)) is not None:
        return waiting, False
    request = {
        "id": f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}",
        "hours": hours,
        "why": why,
        "at": time.time(),
        "run": run,
    }
    _write_atomic(path, request)
    return request, True


def describe_state(base: str | Path, run: str) -> str:
    """Return the `gpu-request --status` text: allowance, grants, use, any pending request, closed or not."""
    ledger = _read_ledger(base)
    if not ledger:
        lines = ["no GPU ledger yet: no GPU-hours are approved"]
    else:
        used = sum_used_hours(ledger.get("children") or {})
        lines = [
            f"allowance {float(ledger.get('allowance_h') or 0):g} GPU-hours, "
            f"granted {float(ledger.get('granted_h') or 0):g}, used {used:.1f}",
            "GPU work is closed" if ledger.get("closed") else "GPU work is not closed",
        ]
    ask = ledger.get("ask") or {}
    request = _read_pending(base, run)
    if request is not None:
        asked = ask.get("kind") == "request" and ask.get("request_id") == request["id"]
        deadline = time.strftime("%H:%M:%S", time.localtime(ask.get("deadline_at", 0)))
        when = (
            f"the owner was asked; the deadline is {deadline}"
            if asked
            else "the supervisor has not asked the owner yet"
        )
        lines.append(
            f"pending request {request['id']}: {request['hours']:g} GPU-hours, {request['why']}; {when}"
        )
    else:
        lines.append("no request is pending")
    return "\n".join(lines)
