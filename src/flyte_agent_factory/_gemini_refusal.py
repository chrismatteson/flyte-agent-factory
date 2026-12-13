"""Offline refusal handoff for an explicitly owned Gemini session."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Awaitable, Callable, Mapping

from . import _gemini_runtime, _pins, _router

DISABLED_ALERT = "Gemini account disabled after a permission or terms refusal; operator action required."
CREDENTIAL_ALERT = (
    "Gemini login was refused as invalid or expired; store a fresh login and re-bootstrap the account. "
    "The account itself is not disabled."
)


#: A refusal whose owner alert was not queued: nobody knows, so nothing may fall back (`handoff`). The
#: author checkpoints its work on Gemini and stops for the operator rather than switching silently.
ALERT_FAILED = "Gemini owner alert failed; operator action required"


class OwnerAlertError(OSError):
    """The owner alert could not be confirmed."""


def alert(message: str, notify_owner: Callable[[str, float], str]) -> str:
    """Queue the owner alert, or raise a sanitized OwnerAlertError: callers must not fall back without it.

    A returned id proves the alert was queued with the bridge, not that the owner has read it.
    """
    try:
        notification = notify_owner(message, 86400)
    except (OSError, RuntimeError, ValueError, TypeError, LookupError, subprocess.SubprocessError) as error:
        # Every failure a notifier plausibly raises counts, not only OSError. `from None` and the type name
        # alone: the original message may quote a path or secret that must not reach the logs.
        raise OwnerAlertError(f"Gemini owner alert failed ({type(error).__name__})") from None
    if not notification:
        raise OwnerAlertError("Gemini owner alert was not queued")
    return notification


async def handoff(
    message: str,
    notify_owner: Callable[[str, float], str],
    fallbacks: Mapping[str, Callable[[], Awaitable[str]]],
) -> str | None:
    """Alert the owner, then route to a fallback engine only if ENGINE_FALLBACK permits it.

    A notification failure propagates before any fallback is called.
    """
    alert(message, notify_owner)
    decision = _router.route(
        "delegate",
        {},
        available=("gemini", *fallbacks),
        now=time.time(),
        preferred="gemini",
        pin="gemini",
        hard_pin=not _pins.fallback_allowed(),
        exclude=("gemini",),
    )
    if decision.engine is None:
        return None
    return await fallbacks[decision.engine]()


async def turn(
    session: _gemini_runtime.Session,
    text: str,
    notify_owner: Callable[[str, float], str],
    fallbacks: Mapping[str, Callable[[], Awaitable[str]]],
) -> str | _gemini_runtime.Outcome | None:
    """Stop on a refusal, alert the owner, then route only if policy permits it.

    This handoff is deliberately offline: the caller owns the session, notifier and
    fallback engines. A notification failure propagates before any fallback is called.
    """
    outcome = await session.turn(text)
    if outcome == _gemini_runtime.Outcome.DISABLED:
        return await handoff(DISABLED_ALERT, notify_owner, fallbacks)
    if outcome == _gemini_runtime.Outcome.BAD_CREDENTIAL:
        return await handoff(CREDENTIAL_ALERT, notify_owner, fallbacks)
    return outcome
