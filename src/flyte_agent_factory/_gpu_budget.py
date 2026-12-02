"""What the supervisor does about GPU children: count their hours, ask the owner at the allowance, stop them.

`_gpu_children` reads what the children hold; this decides. The numbers behind it:

- GPU-hours are GPUs x the time a pod held its node (initializing + running), over every attempt. The
  ledger stores that time as Flyte reports it each read, never a running sum, so a restart cannot count
  an hour twice.
- With a project allowance above 0 the supervisor asks the owner itself, at the allowance.
- With 0 (the default) no GPU use is pre-approved. The session files `gpu-request --hours N --why ...`
  (`_gpu_grant`); the supervisor asks the owner for exactly that amount and, on a yes, adds it to `granted_h`
  and tells the session. Only such a request is a grant: an ordinary `ask-human` answer never is. In a
  process that called `attach()` a GPU task is refused until then (`_gpu_grant`'s gate, which reads this
  ledger: `allowance_h`, `granted_h`, `closed`, `run`, the children). The gate is not a security boundary,
  so the supervisor also stops recorded GPU children found in flight while nothing is approved, and does
  not open an ask of its own for that: the session's request is what asks.
- Nothing is stopped unless the last look at the children was good and recent: a failed listing is not
  evidence that nothing is running, and a restart alone proves nothing either. Nor on old facts: a child
  whose details the latest look could not read (or did not report) is not aborted, and while any is
  unclear no GPU child is aborted at all; the stop waits for a look that reads them.
- A look is a sweep. One call reads a bounded number of children (`_gpu_children.MAX_DETAILS_PER_LOOK`)
  and reports the rest as unreached; the watch continues on the next pass, back to back, skipping what the
  sweep already read, and merges the calls. `_last` is only ever a complete sweep, so a stop never acts on
  part of the children while the others run on stale facts. Until it completes, every unreached child is
  unclear and the stop waits.
- A recorded name missing from the listing is read from its details. If the control plane says the run
  has no such action (`NOT_FOUND`, "absent"), the name is unclear on first sight (it may be created
  inside the window: the hook records a name before the create RPC) and settled, as holding no GPU, when
  a second report comes `GPU_RETRY_S` or more later. It is re-checked every `GPU_RETRY_S`; a name that
  turns up later is a new child. Holding until it is read would hold every stop for ever after a failed
  submission or a relaunch, which restores the old run's names.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

import flyte

from flyte_agent_factory import _gpu_children, _gpu_grant, _inbox, _session_config, child
from flyte_agent_factory._bridge_common import ANSWERS, ASK_GRACE_S, _write_atomic, parse_approval
from flyte_agent_factory._errors import REMOTE_ERRORS
from flyte_agent_factory._gpu_children import GpuChild, Survey

#: Seconds between looks while the session is idle or a GPU child is in flight (the cost accrues then).
GPU_POLL_S = 60
#: Seconds between looks otherwise. The look is cheap when nothing recorded is unclassified.
GPU_SCAN_S = 300
#: How long the owner has to answer the ask at the allowance. GPU children keep running meanwhile.
GPU_ASK_TIMEOUT_S = 1800
#: Seconds before a child whose details could not be read, or whose abort failed, is tried again.
GPU_RETRY_S = 300
#: What `in_flight` means to the pump's own child listing: the phases it counts as work being waited on.
COUNTED_PHASES = ("RUNNING", "QUEUED", "WAITING", "INITIALIZING")
LEDGER = _gpu_grant.LEDGER
#: How many answered request ids the ledger remembers (a request is never answered twice).
MAX_HANDLED = 50


def is_counted(phase: str) -> bool:
    """Whether the pump's child listing counts a child in `phase` as work being waited on.

    Matched as the pump matches them, by substring: WAITING_FOR_RESOURCES counts as WAITING does.
    """
    return any(p in phase for p in COUNTED_PHASES)


def _read_current_run() -> str:
    """Return this run's name, or "" outside a run."""
    return str(getattr(getattr(flyte.ctx(), "action", None), "run_name", "") or "")


class Rows(Protocol):
    """The part of the timeline the watch uses: report rows, and the block the dashboard shows."""

    gpu: dict[str, Any]

    def row(self, icon: str, text: str) -> None:
        """Add a row to the report."""


def _format_minutes(seconds: float) -> str:
    return f"{seconds / 60:.0f}m"


def _describe(name: str, count: int, accelerator: str, spot: bool) -> str:
    return f"{name} ({count} x {accelerator or 'GPU'}, {'spot' if spot else 'on-demand'})"


def _read_verdict(answer: dict[str, Any]) -> bool:
    """Whether an answer file says yes: only an explicit yes does; words, a close or an error do not."""
    decided = answer.get("decided")
    if isinstance(decided, dict) and decided.get("approve") is not None:
        return bool(decided["approve"])
    return parse_approval(answer.get("value")) is True


class Watch:
    """The supervisor's view of this run's GPU children, and the ledger of what they have cost."""

    def __init__(
        self,
        workspace: Path | None,
        allowance_h: float,
        *,
        survey: Callable[[frozenset[str]], Survey] | None = None,
        abort: Callable[[str, str], None] | None = None,
        now: Callable[[], float] | None = None,
        run: str | None = None,
    ) -> None:
        """Restore the ledger from `workspace` if it has one; `survey`, `abort` and `run` are the test seams.

        `run` is this run's name (looked up when None): a ledger another run wrote is kept for its GPU-hours,
        but its children are that run's, so none of them is in flight, stopped or reused by name here.
        """
        self.workspace = workspace
        self.run = _read_current_run() if run is None else run
        self.allowance_h = allowance_h
        self._survey = survey or self._survey_here
        self._abort = abort or self._abort_here
        # Looked up at each call, not bound here, so a test that replaces this module's `time` drives it.
        self._now = now or (lambda: time.time())
        self._children: dict[str, dict[str, Any]] = {}
        self._non_gpu: set[str] = set()
        self.granted_h = 0.0
        # The open owner ask: {"id", "deadline_at"} for the allowance. One filed by `gpu-request` also has
        # "kind": "request", "hours" and "request_id". A ledger without "kind" is the allowance kind.
        self._ask: dict[str, Any] | None = None
        self._handled: dict[str, str] = {}  # request id -> "granted", "denied" or "unanswered"
        self.closed = False
        if workspace is not None:
            try:
                self._restore(json.loads((workspace / LEDGER).read_text()))
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                # Unreadable or hand-edited: start from nothing; the next looks rebuild it.
                self._children, self._non_gpu, self.granted_h, self._ask, self.closed = (
                    {},
                    set(),
                    0.0,
                    None,
                    False,
                )
                self._handled = {}
        # Empty so the first pass writes the ledger: the gate reads `allowance_h` from it, which a ledger
        # written by older code lacks, and there is none at all before the first GPU child is seen.
        self._saved = ""
        # The last good look, and when; None until one lands (a restored ledger is not a look).
        self._last: Survey | None = None
        self._last_at = float("-inf")
        self._error = ""
        self._call: Any = None
        self._call_at = float("-inf")
        self._started_at = float("-inf")
        self._threads: list[Any] = []
        self._blind_noted = False  # the "cannot see" row for this failure streak is out
        self._blind_stop_noted = False
        self._unbounded_noted: set[str] = set()
        # Why the last stop could not finish (so a later pass retries it), and what has gone wrong per child.
        self._stop_why = ""
        # The state a pending stop is for ("park", "release"), or "" when it holds whatever the state.
        self._stop_state = ""
        self._release_held_noted = False
        self._abort_failed: dict[str, float] = {}
        self._unread: dict[str, float] = {}
        # Recorded names no look has classified since a read of their details failed (a look skips an
        # unread name for GPU_RETRY_S, so `_unread` alone forgets them while they are still unclear).
        self._unclear: set[str] = set()
        # Names the control plane reported absent: when first, and the ones settled as holding no GPU. In
        # memory only, like `_sweep`: a restart holds the first stop once more, which is the safe side.
        self._absent_seen: dict[str, float] = {}
        self._absent: set[str] = set()
        # The open sweep (in memory only: a restart starts over, and stops nothing until a complete look),
        # when it began, and the names its calls have classified or failed to read.
        self._sweep: Survey | None = None
        self._sweep_at = float("-inf")
        self._sweep_read: set[str] = set()
        self._deferred_noted = False  # the "stop deferred" row for this episode is out
        self._unread_noted: set[str] = set()
        self._abort_noted: set[str] = set()

    def _restore(self, saved: Any) -> None:
        """Take in a ledger; raises on one that is not the shape `_build_ledger` writes."""
        if not isinstance(saved, dict):
            raise ValueError("ledger is not an object")
        children = {
            str(name): {
                "gpus": int(e["gpus"]),
                "accelerator": str(e["accelerator"]),
                "spot": bool(e["spot"]),
                "placed_s": float(e["placed_s"]),
                "final": bool(e["final"]),
                "max_runtime": bool(e["max_runtime"]),
                "phase": str(e.get("phase", "")),
            }
            for name, e in (saved.get("children") or {}).items()
        }
        ask = saved.get("ask") or None
        if ask is not None:
            restored = {"id": str(ask["id"]), "deadline_at": float(ask["deadline_at"])}
            if ask.get("kind") == "request":
                restored |= {
                    "kind": "request",
                    "hours": _gpu_grant.parse_hours(str(ask["hours"])),  # finite and above 0, or unreadable
                    "request_id": str(ask["request_id"]),
                }
            ask = restored
        saved_run = str(saved.get("run") or "")
        if saved_run and self.run and saved_run != self.run:
            # A relaunch restores the workspace, and with it the last run's ledger. Its children cannot be
            # looked at or stopped from this run, and a new child may be given the same name, so they are
            # kept as finished, under their run's name, for the GPU-hours they used.
            children = {
                f"{saved_run}/{name}": {
                    **e,
                    "final": True,
                    "phase": e["phase"] if e["final"] else "ENDED WITH RUN",
                }
                for name, e in children.items()
            }
            saved = {**saved, "non_gpu": []}
            ask = None
        self._children = children
        self._non_gpu = {str(n) for n in saved.get("non_gpu") or []}
        granted = float(saved.get("granted_h") or 0.0)
        self.granted_h = granted if math.isfinite(granted) and granted > 0 else 0.0  # never a NaN or a debt
        self._ask = ask
        self._handled = {str(k): str(v) for k, v in (saved.get("handled") or {}).items()}
        self.closed = bool(saved.get("closed"))

    # --- reading -------------------------------------------------------------------------------

    def _survey_here(self, skip: frozenset[str]) -> Survey:
        """Look at this action's recorded children from inside the run (blocking; a thread calls it)."""
        action = getattr(flyte.ctx(), "action", None)
        if action is None or self.workspace is None:
            return Survey(looked=False)  # no run to look at: nothing recorded can be a GPU child
        recorded = child.recorded_children(self.workspace, action.name)
        return _gpu_children.survey(action.run_name, action.name, recorded, skip)

    def _abort_here(self, name: str, why: str) -> None:
        # One name per call: `abort_children` refuses the whole batch if any name is not this caller's.
        child.abort_children([name], why, base_dir=self.workspace)

    def _list_skipped(self) -> frozenset[str]:
        """Names not worth another look: no GPU, GPU children already final, or unreadable just now."""
        now = self._now()
        final = {name for name, entry in self._children.items() if entry.get("final")}
        self._unread = {n: at for n, at in self._unread.items() if now - at < GPU_RETRY_S}
        return frozenset(self._non_gpu | final | set(self._unread) | self._sweep_read)

    async def poll(self, *, idle: bool, timeline: Rows) -> None:
        """Take in a finished look, and start the next when it is due."""
        if self.workspace is None:
            return
        now = self._now()
        call = self._call
        if call is not None and call.done():
            self._call = None
            try:
                result = call.result()
            except REMOTE_ERRORS as e:  # a status read: a failure is "cannot see", not a crash
                result = Survey(error=f"{type(e).__name__}: {e}"[:300])
            self._absorb(result, timeline, now)
        elif call is not None and now - self._call_at > _session_config.CHILDREN_LIST_TIMEOUT_S:
            # Abandoned, not killed: the thread may still finish, and `_threads` keeps a hung control
            # plane from stacking one more thread every minute.
            self._call = None
            self._absorb(Survey(error="looking at GPU children timed out"), timeline, now)
        self._threads = [t for t in self._threads if t.thread.is_alive()]
        due = GPU_POLL_S if idle or self.list_in_flight() else GPU_SCAN_S
        if self._sweep is not None:
            due = 0  # an open sweep continues on the next pass: a stop waits for it
        if self._call is None and len(self._threads) < 2 and now - self._started_at >= due:
            self._started_at = self._call_at = now
            self._call = _inbox._in_daemon_thread(self._survey, self._list_skipped())
            self._threads.append(self._call)

    def _absorb(self, result: Survey, timeline: Rows, now: float) -> None:
        if not result.looked:
            self._publish(timeline)  # nothing was asked of the control plane: not a sign it is back
            return
        if result.error:
            self._error = result.error
            self._sweep, self._sweep_read = None, set()  # restart from the first child, not from stale halves
            # Only worth a row when there is something to lose sight of.
            if not self._blind_noted and any(not e.get("final") for e in self._children.values()):
                self._blind_noted = True
                timeline.row(
                    "⚠️", f"cannot see GPU children ({result.error}); none are counted or stopped meanwhile"
                )
            self._publish(timeline)
            return
        if self._blind_noted:
            timeline.row("✅", "GPU children visible again")
        self._error, self._blind_noted = "", False
        self._non_gpu |= result.non_gpu
        self._unclear |= set(result.unread) | set(result.unreached)
        self._unclear -= result.non_gpu | {c.name for c in result.gpu}
        for name in result.unread:
            self._unread[name] = now
            if name not in self._unread_noted:
                self._unread_noted.add(name)
                timeline.row(
                    "⚠️", f"cannot read the details of {name} ({result.unread_error}); will look again later"
                )
        for name in result.non_gpu | {c.name for c in result.gpu}:
            self._absent_seen.pop(name, None)
            self._absent.discard(name)
        for name in result.absent:
            self._unread[name] = now  # reuses the retry backoff: skipped for GPU_RETRY_S, then asked again
            if name not in self._absent_seen:
                self._absent_seen[name] = now
                self._unclear.add(name)
                timeline.row(
                    "⚠️",
                    f"{name} is recorded but this run has no such action (not created yet, or a submission "
                    f"that failed); will look again",
                )
            elif now - self._absent_seen[name] >= GPU_RETRY_S and name not in self._absent:
                self._absent.add(name)
                self._unclear.discard(name)
                timeline.row("ℹ️", f"{name} still has no action in this run; treated as holding no GPU")
        for seen in result.gpu:
            known = self._children.get(seen.name)
            if known is not None and known["final"]:
                # A look that began before this child was stopped (or ended) must not reopen it.
                known["placed_s"] = max(known["placed_s"], seen.placed_s)
                if not seen.in_flight:
                    known["phase"] = seen.phase
                continue
            self._children[seen.name] = {
                "gpus": seen.count,
                "accelerator": seen.accelerator,
                "spot": seen.spot,
                "placed_s": seen.placed_s,
                "final": not seen.in_flight,
                "max_runtime": seen.has_max_runtime,
                "phase": seen.phase,
            }
            if known is None:
                # After the ledger has it, so the row's hours used include this child's own.
                timeline.row("🖥️", self._describe_first_sight(seen))
            if not seen.has_max_runtime and seen.name not in self._unbounded_noted:
                self._unbounded_noted.add(seen.name)
                timeline.row(
                    "⚠️",
                    f"GPU child {seen.name} has no max_runtime: nothing bounds how long it holds the GPU",
                )
        self._sweep_read |= result.non_gpu | {c.name for c in result.gpu} | set(result.unread)
        self._sweep_read |= set(result.absent)
        if self._sweep is None:
            self._sweep_at = now
            merged = result
        else:
            merged = _gpu_children.merge_surveys(self._sweep, result)
        if merged.unreached:
            self._sweep = merged
        else:
            # The sweep's start is the look's age: its oldest reading is the one a stop relies on.
            self._last, self._last_at = merged, self._sweep_at
            self._sweep, self._sweep_read = None, set()
            self._unclear &= set(merged.unread) | set(self._unread)
        self._save()
        self._publish(timeline)

    def _describe_first_sight(self, seen: GpuChild) -> str:
        text = (
            f"GPU child {_describe(seen.name, seen.count, seen.accelerator, seen.spot)}: {seen.phase.lower()}"
        )
        if self.allowance_h <= 0:
            return f"{text}; no GPU-hours are pre-approved for this project"
        return (
            f"{text}; {self.count_used_hours():.1f} of {self.allowance_h + self.granted_h:g} GPU-hours used"
        )

    def _list_reported_in_flight(self) -> tuple[GpuChild, ...]:
        """Return the GPU children the last good look found running, minus any stopped since."""
        if self._last is None:
            return ()
        return tuple(
            c for c in self._last.gpu if c.in_flight and not self._children.get(c.name, {}).get("final")
        )

    def list_in_flight(self) -> tuple[GpuChild, ...]:
        """Return the GPU children that may still hold a GPU, reported by the last look or not.

        That is those the look found running, plus any the ledger has as not final that the look did not
        report (unread, or left out of it). An absent child is not a finished one: it is a recorded name
        with a known GPU request, and it is only final once a look says so or a stop reached it.
        """
        reported = self._list_reported_in_flight()
        if self._last is None:
            return reported
        looked = {c.name for c in self._last.gpu}
        unreported = tuple(
            GpuChild(
                name=name,
                accelerator=e["accelerator"],
                count=e["gpus"],
                spot=e["spot"],
                phase=e["phase"] or "UNKNOWN",
                placed_s=e["placed_s"],
                has_max_runtime=e["max_runtime"],
                in_flight=True,
            )
            for name, e in self._children.items()
            if not e["final"] and name not in looked
        )
        return reported + unreported

    def count_in_flight(self) -> int:
        """How many in-flight GPU children the pump's own child listing also counts.

        Zero unless the look is good now: with it failing, a GPU child may have finished since, and
        subtracting it would hide a CPU child the session is waiting on. A PAUSED one is not counted.
        """
        if not self.is_visible():
            return 0
        # Only what this look reported: the pump's listing cannot be counting a child the look missed.
        return sum(1 for c in self._list_reported_in_flight() if is_counted(c.phase))

    def is_visible(self) -> bool:
        """Whether the last look was good, recent enough, and the one since has not failed."""
        return (
            self._last is not None
            and not self._error
            and self._now() - self._last_at < _session_config.CHILDREN_STALE_S
        )

    def is_stop_pending(self) -> bool:
        """Whether a stop was asked for and could not be finished yet (blind, or an abort failed)."""
        return bool(self._stop_why)

    def _list_unfinished(self) -> list[str]:
        """Return the GPU children a stop still has to reach: every open one when blind, else the running."""
        if not self.is_visible():
            return [name for name, e in self._children.items() if not e["final"]]
        return [c.name for c in self.list_in_flight()]

    def _list_unclear_children(self) -> list[str]:
        """Return the open recorded children the latest look did not read: a stop must not act on them."""
        if self._last is None:
            return []
        looked = {c.name for c in self._last.gpu}
        open_gpu = {name for name, e in self._children.items() if not e["final"]} - looked
        unclassified = {n for n in self._unclear if not self._children.get(n, {}).get("final")}
        return sorted(open_gpu | (unclassified - self._non_gpu))

    def count_used_hours(self) -> float:
        """GPU-hours used so far: GPUs x placed time, summed over every GPU child seen."""
        return _gpu_grant.sum_used_hours(self._children)

    def render_nudge_line(self) -> str:
        """Name the running GPU children for the session's nudge; "" when there are none."""
        running = self.list_in_flight()
        if not running:
            return ""
        named = ", ".join(
            f"{c.name} ({c.count} x {c.accelerator or 'GPU'}, {'spot' if c.spot else 'on-demand'}, "
            f"{_format_minutes(c.placed_s)})"
            for c in running
        )
        stop = " ".join(c.name for c in running)
        return (
            f"GPU children running: {named}. Reply to keep them, or stop them with "
            f"`python -m flyte_agent_factory.child abort {stop}`; if this session parks they are stopped."
        )

    # --- deciding ------------------------------------------------------------------------------

    async def enforce(
        self, bridge: Any, proc: Any, timeline: Rows, *, holding: frozenset[str] | None = None
    ) -> None:
        """Hold the project to what is approved: answer a GPU request, ask at the allowance, stop on a no.

        `holding` is the set of states ("park", "release") that hold now; a pending stop that was for
        another one is dropped before it can run. None means the caller does not track states.
        """
        if holding is not None and self._stop_state and self._stop_state not in holding:
            self.drop_stop()
        if self._stop_why and self.is_visible():
            await self.stop(self._stop_why, timeline)  # a stop that had to wait for a good look
        if self.workspace is not None:
            await self._enforce_approval(bridge, proc, timeline)
            self._save()
        self._publish(timeline)

    def _reopen(self, timeline: Rows) -> None:
        """Let GPU work run again when the hours approved now exceed those used."""
        limit = self.allowance_h + self.granted_h
        if self.closed and self.count_used_hours() < limit:
            self.closed = False  # the allowance was raised, or a request granted, past what was used
            timeline.row("✅", f"GPU allowance is now {limit:g} GPU-hours; GPU children may run again")
            self._save()

    async def _enforce_approval(self, bridge: Any, proc: Any, timeline: Rows) -> None:
        now = self._now()
        self._reopen(timeline)
        if self._ask is not None:
            await self._resolve_ask(bridge, proc, timeline, now)
            return
        if self._ask_for_request(bridge, timeline, now):
            return
        if self.allowance_h > 0:
            await self._enforce_allowance(bridge, proc, timeline, now)
        else:
            await self._enforce_unapproved(proc, timeline)

    async def _resolve_ask(self, bridge: Any, proc: Any, timeline: Rows, now: float) -> None:
        ask = self._ask
        assert ask is not None
        answer = self._read_answer(bridge, ask["id"])
        # The bridge keeps the ask open ASK_GRACE_S past its timeout and records a late yes in it: read
        # until then, or that yes is ignored.
        if answer is None and now < ask["deadline_at"] + ASK_GRACE_S:
            return
        if ask.get("kind") == "request":
            await self._settle_request(ask, answer, proc, timeline)
            return
        if not answer and not self.is_visible() and self._list_unfinished():
            # Without a look the stop would not happen, and the session would be told it did.
            self._note_blind(timeline)
            return
        self._ask = None
        if answer:
            self.granted_h += self.allowance_h
            timeline.row("✅", f"owner approved {self.allowance_h:g} more GPU-hours")
            self._save()
        else:
            await self._close(proc, timeline, "the owner did not approve more")

    def _ask_for_request(self, bridge: Any, timeline: Rows, now: float) -> bool:
        """Turn the session's unanswered `gpu-request`, if any, into an owner ask; True if one is opened."""
        assert self.workspace is not None
        request = _gpu_grant.read_request(self.workspace)
        if request is None or request["id"] in self._handled or request["run"] != self.run:
            return False
        notify = getattr(bridge, "notify_owner", None)  # the test fakes have none
        if notify is None:
            return False
        hours = request["hours"]
        text = (
            f'"{_session_config._project_name}" asks for {hours:g} GPU-hours: {request["why"]}. Answer yes '
            f"to approve {hours:g}; with no yes in {GPU_ASK_TIMEOUT_S // 60} minutes it is not approved "
            f"and its GPU work does not start."
        )
        request_id = notify(text, GPU_ASK_TIMEOUT_S, approve=True)
        self._ask = {
            "id": request_id,
            "deadline_at": now + GPU_ASK_TIMEOUT_S,
            "kind": "request",
            "hours": hours,
            "request_id": request["id"],
        }
        timeline.row(
            "🙋",
            f"session asked for {hours:g} GPU-hours ({request['why']}); asked the owner, "
            f"{GPU_ASK_TIMEOUT_S // 60}m to answer",
        )
        self._save()
        return True

    async def _settle_request(
        self, ask: dict[str, Any], answer: bool | None, proc: Any, timeline: Rows
    ) -> None:
        """Record the owner's answer to a request (None is silence) and tell the session."""
        self._ask = None
        hours = ask["hours"]
        outcome = "granted" if answer else "denied" if answer is False else "unanswered"
        self._handled[ask["request_id"]] = outcome
        while len(self._handled) > MAX_HANDLED:
            del self._handled[next(iter(self._handled))]
        if answer:
            self.granted_h += hours
            timeline.row("✅", f"owner approved {hours:g} GPU-hours")
            self._reopen(timeline)
            self._save()
            text = (
                f"The owner approved {hours:g} GPU-hours for this project. You may start GPU children now; "
                "they are stopped when the hours are used."
            )
        else:
            said = "said no" if answer is False else "did not answer in time"
            timeline.row("⚠️", f"owner {said} to {hours:g} GPU-hours; not approved")
            self._save()
            text = (
                f"The owner did not approve {hours:g} GPU-hours ({said}). Do not start a GPU child; carry on "
                "without one, or ask the owner."
            )
        await proc.submit(text, label="GPU request")

    async def _enforce_allowance(self, bridge: Any, proc: Any, timeline: Rows, now: float) -> None:
        limit = self.allowance_h + self.granted_h
        if self.count_used_hours() >= limit and not self.closed:
            notify = getattr(bridge, "notify_owner", None)  # the test fakes have none
            if notify is None:
                return
            request_id = notify(self._render_ask_text(limit), GPU_ASK_TIMEOUT_S, approve=True)
            self._ask = {"id": request_id, "deadline_at": now + GPU_ASK_TIMEOUT_S}
            timeline.row(
                "🙋",
                f"GPU allowance reached ({self.count_used_hours():.1f} of {limit:g} GPU-hours); "
                f"asked the owner for {self.allowance_h:g} more, {GPU_ASK_TIMEOUT_S // 60}m to answer",
            )
            self._save()
        elif self.closed:
            await self.stop("GPU allowance reached and the owner did not approve more", timeline)

    async def _enforce_unapproved(self, proc: Any, timeline: Rows) -> None:
        """Backstop for a zero allowance: stop recorded GPU children running with nothing approved.

        The submission gate only covers sessions that attach; this covers the rest. It asks nobody: the
        session's own `gpu-request` is what asks the owner.
        """
        limit = self.granted_h
        if self.closed:
            await self.stop("no GPU-hours are approved", timeline)  # a child that appeared since
        elif (limit <= 0 or self.count_used_hours() >= limit) and self.is_visible() and self.list_in_flight():
            self.closed = True
            why = "no GPU-hours were approved" if limit <= 0 else f"the approved {limit:g} GPU-hours are used"
            await self._tell_stopped(proc, timeline, why, f"GPU work is not approved: {why}")

    def _render_ask_text(self, limit: float) -> str:
        return (
            f'"{_session_config._project_name}" has used {self.count_used_hours():.1f} of its '
            f"{limit:g} GPU-hours. Answer yes to allow {self.allowance_h:g} more. Without a yes in "
            f"{GPU_ASK_TIMEOUT_S // 60} minutes its GPU children are stopped."
        )

    def _read_answer(self, bridge: Any, request_id: str) -> bool | None:
        """Return the owner's verdict, or None while there is no readable answer."""
        try:
            answer = json.loads((bridge.root / ANSWERS / f"{request_id}.json").read_text())
        except (OSError, ValueError):
            return None
        return _read_verdict(answer) if isinstance(answer, dict) else None

    async def _close(self, proc: Any, timeline: Rows, why: str) -> None:
        self.closed = True
        await self._tell_stopped(
            proc,
            timeline,
            f"the project used its {self.allowance_h + self.granted_h:g} GPU-hours and {why}",
            f"GPU allowance reached and {why}",
            "Do not start another GPU child; carry on without one, or ask the owner.",
        )

    async def _tell_stopped(
        self,
        proc: Any,
        timeline: Rows,
        reason: str,
        stop_why: str,
        advice: str = f"To use a GPU, run `{_gpu_grant.REQUEST_COMMAND}` and wait for the approval message; "
        "until then a GPU submission raises GpuNotApprovedError.",
    ) -> None:
        """Stop the running GPU children, closed already, and tell the session what happened and why."""
        self._save()
        stopped = await self.stop(stop_why, timeline)
        left = self._list_unfinished()
        still = f"; still trying to stop {', '.join(left)}" if left else ""
        await proc.submit(
            f"The supervisor stopped your GPU children "
            f"({', '.join(stopped) or ('none yet' if left else 'none were running')}{still}): "
            f"{reason}. {advice}",
            label="GPU allowance",
        )

    def _note_blind(self, timeline: Rows) -> None:
        if not self._blind_stop_noted:
            self._blind_stop_noted = True
            timeline.row("⚠️", "GPU children not visible; nothing stopped")

    async def stop_for_release(self, why: str, timeline: Rows, *, state: str = "") -> bool:
        """Stop the running GPU children before the session ends; False while some could not be reached.

        `state` names the park or release the stop is for, so that `enforce` can drop it if that ends.
        """
        await self.stop(why, timeline, state=state)
        if self._stop_why and not self._release_held_noted:
            self._release_held_noted = True
            timeline.row("⏳", "release is held until the GPU children can be seen and stopped")
        return not self._stop_why

    def drop_stop(self) -> None:
        """Forget a stop that was waiting for a look: the session it was for is carrying on."""
        self._stop_why = self._stop_state = ""
        self._release_held_noted = False

    async def stop(self, why: str, timeline: Rows, *, state: str = "") -> list[str]:
        """Abort the running GPU children, but only on a good recent look; return the names stopped.

        A stop that cannot finish (no good look, or an abort failed) stays pending: `enforce` retries it
        on each pass and `is_stop_pending` holds the release, so a later good look still stops them.
        """
        if self.workspace is None:
            return []
        stopped: list[str] = []
        if not self.is_visible():
            if self._list_unfinished():
                self._note_blind(timeline)
                self._stop_why, self._stop_state = why, state
            return stopped
        self._blind_stop_noted = False
        if unclear := self._list_unclear_children():
            # A read that failed is not evidence about the child: abort nothing on old facts, and nothing
            # else either, so that what is stopped is stopped on one consistent look. Retried each pass.
            if not self._deferred_noted:
                self._deferred_noted = True
                timeline.row(
                    "⚠️",
                    f"GPU stop deferred: the details of {', '.join(unclear)} are unread, not read yet, or not"
                    f" in this run's listing; no GPU child is stopped until a look has read them",
                )
            self._stop_why, self._stop_state = why, state
            self._publish(timeline)
            return stopped
        self._deferred_noted = False
        now = self._now()
        for seen in self._list_reported_in_flight():
            if now - self._abort_failed.get(seen.name, float("-inf")) < GPU_RETRY_S:
                continue
            try:
                await asyncio.wait_for(
                    _inbox._in_daemon_thread(self._abort, seen.name, why),
                    timeout=_session_config.CHILDREN_LIST_TIMEOUT_S,
                )
            except REMOTE_ERRORS as e:  # a refusal or failure must not leave the rest running
                self._abort_failed[seen.name] = now
                if seen.name not in self._abort_noted:  # one row per child, not one per pass
                    self._abort_noted.add(seen.name)
                    timeline.row("⚠️", f"could not stop GPU child {seen.name}: {type(e).__name__}: {e}"[:300])
                continue
            self._abort_failed.pop(seen.name, None)
            self._abort_noted.discard(seen.name)
            entry = self._children[seen.name]
            entry["final"] = True
            entry["phase"] = "ABORTED"
            stopped.append(seen.name)
            timeline.row(
                "🛑",
                f"stopped GPU child {_describe(seen.name, seen.count, seen.accelerator, seen.spot)}, "
                f"{seen.count * entry['placed_s'] / 3600:.1f} GPU-hours used: {why}",
            )
        if self._list_unfinished():
            self._stop_why, self._stop_state = why, state
        else:
            self.drop_stop()
        self._save()
        self._publish(timeline)
        return stopped

    # --- showing -------------------------------------------------------------------------------

    def take_snapshot(self) -> dict[str, Any]:
        """Return the block for the report and the status JSON."""
        return {
            "allowance_h": self.allowance_h,
            "granted_h": self.granted_h,
            "used_h": round(self.count_used_hours(), 3),
            "closed": self.closed,
            "ask": self._ask,
            "error": self._error,
            "children": [
                {
                    "name": name,
                    "accelerator": e["accelerator"],
                    "count": e["gpus"],
                    "spot": e["spot"],
                    "phase": e.get("phase", ""),
                    "placed_s": e["placed_s"],
                    "max_runtime": e["max_runtime"],
                }
                for name, e in self._children.items()
            ],
            "unread": sorted(self._unread),
            "absent": sorted(self._absent),
            "unreached": list(self._sweep.unreached) if self._sweep else [],
        }

    def _publish(self, timeline: Rows) -> None:
        timeline.gpu = self.take_snapshot()

    def _build_ledger(self) -> dict[str, Any]:
        return {
            "run": self.run,
            "children": self._children,
            "non_gpu": sorted(self._non_gpu),
            "allowance_h": self.allowance_h,  # for the submission gate, which has no profile
            "granted_h": self.granted_h,
            "handled": self._handled,
            "ask": self._ask,
            "closed": self.closed,
        }

    def _save(self) -> None:
        """Write the ledger beside `children.json` (which the checkpoint carries) when it changed."""
        if self.workspace is None:
            return
        text = json.dumps(self._build_ledger(), sort_keys=True)
        if text == self._saved:
            return
        path = self.workspace / LEDGER
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(path, json.loads(text))
        self._saved = text
