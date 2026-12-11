"""Waiting conditions used by the supervisor."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any, cast

from flyte_agent_factory import _inbox

#: The longest wait between capped resume rounds, which double from LIMIT_RETRY_S.
_CAP_BACKOFF_MAX_S = 4 * 3600.0


def _partition_notes(
    records: list[tuple[str | None, str]], is_done: Callable[[str], bool]
) -> tuple[list[str], list[tuple[str | None, str]]]:
    return [note for _, note in records if not is_done(note)], [
        (ident, note) for ident, note in records if is_done(note)
    ]


def _find_unmatched_notes(
    records: list[tuple[str | None, str]], state: Any, active: Any, is_done: Callable[[str], bool]
) -> list[str]:
    ids = {request.id for request in state.queue + state.terminal}
    if state.active:
        ids.add(state.active.id)
    if active:
        ids.add(active.id)
    return [note for ident, note in records if not (is_done(note) and ident in ids)]


def _has_pending_questions(questions: dict[str, Any], park_notice_id: str) -> bool:
    """Whether a live question other than the park notice is awaiting a decision."""
    # Past its deadline nobody is deciding it, even if its close failed.
    return any(
        not q["timed_out"] and q.get("deadline_at", float("inf")) > time.time()
        for q_id, q in questions.items()
        if q_id != park_notice_id
    )


def _reset_passed(proc: Any, capped: bool, since_resume: float) -> bool:
    """Whether a known engine reset has passed since the last resume."""
    # A newly learned reset ends the backoff a minute after that reset.
    resumed_wall = time.time() - since_resume
    known_resets: Callable[[], list[float]] | None = getattr(proc, "known_resets", None) if capped else None
    return known_resets is not None and any(resumed_wall < at <= time.time() - 60 for at in known_resets())


def _read_journal_snapshot(
    journal: Any, records: list[tuple[str | None, str]], is_done: Callable[[str], bool]
) -> tuple[Any, Any]:
    for ident, note in records:
        if ident and is_done(note):
            journal.enqueue(ident, note)
    state = journal.read()
    return state, journal.select()


async def _read_journal_snapshot_locked(
    lock: asyncio.Lock, journal: Any, records: list[tuple[str | None, str]], is_done: Callable[[str], bool]
) -> tuple[Any, Any]:
    async with lock:
        # A stuck store call must not hold the interpreter open after shutdown.
        return cast(
            tuple[Any, Any], await _inbox._in_daemon_thread(_read_journal_snapshot, journal, records, is_done)
        )


async def _apply_journal_transition(lock: asyncio.Lock, call: Callable[..., Any], *args: Any) -> Any:
    # A committed transaction can lose its reply. Repeat the same operation and arguments;
    # the journal makes these transitions idempotent.
    while True:
        async with lock:
            task = _inbox._in_daemon_thread(call, *args)
            await asyncio.gather(task, return_exceptions=True)
            if task.cancelled():
                raise asyncio.CancelledError
            if task.exception() is None:
                return task.result()
        await asyncio.sleep(1)


def _collect_stale_snapshot_records(
    task: asyncio.Task[Any], records: list[tuple[str | None, str]], is_done: Callable[[str], bool]
) -> tuple[list[tuple[str | None, str]], list[str]]:
    if task.cancelled():
        raise asyncio.CancelledError
    if task.exception() is not None:
        return records, []
    state, active = task.result()
    # A transition can make the selection stale, but completed enqueues must not be sent again.
    return [], _find_unmatched_notes(records, state, active, is_done)


async def _report_interrupted_review(proc: Any, timeline: Any, active: Any) -> None:
    timeline.row("🚨", "Review dispatch was interrupted; its outcome is unknown")
    timeline.phase("waiting")
    await proc.submit(
        f"DONE request {active.id} was interrupted during review round "
        f"{active.review_round}. The review outcome is unknown; this is an "
        "infrastructure failure. Ask a human to investigate before retrying.",
        label="Review outcome unknown",
    )


async def _cancel_tasks(*tasks: asyncio.Task[Any] | None) -> None:
    for task in tasks:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
