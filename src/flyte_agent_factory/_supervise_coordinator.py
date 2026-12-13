"""The supervisor's look at the coordinator each tick, and the Gemini refusals that stop the run there."""

from __future__ import annotations

from typing import Any

from . import _engine, _gemini_refusal, _usage
from ._author_session import AuthorSession


async def observe(proc: Any, declared_done: bool) -> tuple[float | None, str]:
    """Return the coordinator's usage-limit hit time and notice; on a Gemini refusal, checkpoint and raise.

    An author session also learns whether the work was declared done: the handoff's briefing says so. A
    refusal (permission, terms, bad credential) stops the run for the operator, and so does a refusal whose
    owner alert failed: nobody was told, so the work is checkpointed on Gemini rather than moved elsewhere.
    """
    event = _engine.read_coordinator_event(_usage._author_engine, proc)
    if not isinstance(proc, AuthorSession):
        return event.limit.hit_at, event.limit.text
    proc.declared_done = declared_done
    if event.refusal:
        reason = f"Gemini {event.refusal.replace('_', ' ')}"
        stopped = f"{reason}; operator action required"
    elif getattr(getattr(proc, "current", None), "failure_reason", "") == _gemini_refusal.ALERT_FAILED:
        reason = stopped = _gemini_refusal.ALERT_FAILED
    else:
        return event.limit.hit_at, event.limit.text
    proc.pause()
    await proc.on_limit(None, "", reason=reason)
    raise RuntimeError(stopped)
