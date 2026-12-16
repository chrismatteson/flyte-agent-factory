"""Where a Gemini coordinator differs from the Claude and Codex ones, outside the session itself."""

from __future__ import annotations

from pathlib import Path

from flyte_agent_factory import (
    _account_lease,
    _gemini,
    _gemini_runtime,
    _session_config,
    _timeline,
)


def choose_memory_file(engine: str) -> Path:
    """Return the file the coordinator of `engine` reads as its standing instructions.

    `agy` reads GEMINI.md and AGENTS.md from its working directory (both checked live, see
    docs/gemini-live-evidence.md), so the managed block goes in the workspace's GEMINI.md, which
    `_gates.HARNESS_PATHS` keeps out of the project's diff the way it keeps CLAUDE.md out; the
    project's own AGENTS.md is left alone. Codex reads `$CODEX_HOME/AGENTS.md`.
    """
    if engine == "claude":
        return _session_config.WORKSPACE / "CLAUDE.md"
    if engine == "gemini":
        return _session_config.WORKSPACE / "GEMINI.md"
    return _session_config.CODEX_HOME_DIR / "AGENTS.md"


def turn_browser_off(browser: bool, timeline: _timeline._Timeline) -> bool:
    """Return False, saying so when a browser was asked for: no `agy` MCP config is written yet."""
    if browser:
        timeline.row("ℹ️", "gemini coordinator: runs without the browser (no MCP config is written for agy)")
    return False


def classify_refusal(
    caught: Exception, engine: str, timeline: _timeline._Timeline
) -> _gemini.GeminiUnavailable | None:
    """Return the admission refusal a failed Gemini coordinator start amounts to, or None if it is not one.

    `GeminiUnavailable` is one already, `GeminiAccountBusy` (another live run holds the account) among them:
    the start loop waits and retries, whatever `ENGINE_FALLBACK` says. A `LeaseError` is an unusable
    (malformed) lease, the same refusal, so the start loop falls back or hands off as `ENGINE_FALLBACK`
    allows instead of crashing the pod.
    """
    if engine != "gemini":
        return None
    if isinstance(caught, _gemini.GeminiUnavailable):
        return caught
    if isinstance(caught, _account_lease.LeaseError):
        timeline.row("⚠️", f"the Gemini account cannot be leased ({caught}); not starting Gemini")
        return _gemini.GeminiUnavailable(
            f"Gemini account lease unavailable: {caught}", _gemini_runtime.Outcome.LEASE_LOST
        )
    return None
