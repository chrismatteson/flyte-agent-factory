"""Open durable owner alerts for short-lived worker bridges."""

from __future__ import annotations

from typing import Any

from ._bridge_common import ASK_GRACE_S


async def alert_owner(bridge: Any, text: str, timeout_s: float, open_condition: Any, redact: Any) -> None:
    sequence = bridge.next_seq()
    _, used = await open_condition(
        "ask",
        sequence,
        prompt=redact(text),
        prompt_type="markdown",
        data_type=str,
        timeout=timeout_s + ASK_GRACE_S,
    )
    bridge.keep_seq(used)
