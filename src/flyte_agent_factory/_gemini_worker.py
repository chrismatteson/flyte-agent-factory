"""Run a delegated Gemini worker with an explicitly owned account."""

from __future__ import annotations

import asyncio
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import (
    _gemini,
    _gemini_credentials,
    _gemini_refusal,
    _gemini_runtime,
    _gemini_turns,
    _roles,
    _session_config,
    _session_setup,
    _subagent_run,
    _usage,
    _verdict_recovery,
)


def _role_prompt(role: str) -> str:
    if not role:
        return ""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", role):
        raise ValueError("unknown role")
    directory = _session_setup._roles_dir()
    path = directory / f"{_roles.canonical_role(role)}.md"
    if not path.is_file():
        path = directory / f"{role}.md"
    if not path.is_file():
        raise ValueError("unknown role")
    text = path.read_text(errors="replace")
    if text.startswith("---"):
        end = text.find("\n---", 3)
        text = text[end + 4 :] if end != -1 else text
    return text.strip() + "\n\n"


async def run(
    *,
    work: Path,
    base: Path,
    bridge_dir: Path,
    brief: str,
    sealed: Any,
    role: str,
    model: str,
    effort: str,
    answer_only: bool,
    verdict_followup: bool,
    max_turns: int,
    partial_base: str,
    account: Callable[
        [Callable[[Path, Callable[[int | None, str], None]], _gemini.GeminiProcess]],
        _gemini_runtime.Session | None,
    ]
    | None = None,
) -> str:
    if sealed:
        raise ValueError("Gemini worker does not support sealing")
    # Like Codex, Gemini has no hard turn cap and cannot hand back on that cap.
    if account is None:
        raise RuntimeError("Gemini worker requires an owned account lifecycle")
    role_text = _role_prompt(role)
    prompt = role_text + (
        f"Read {_session_config._BRIEF_FILE} and carry it out. Your final message is your entire answer: "
        "nothing you write to files is kept, so put everything the brief asks for in it."
        if answer_only
        else f"Read {_session_config._BRIEF_FILE} and carry it out. "
        "Finish with a short report of what you did."
    )
    _session_setup._write_managed_block(work / "AGENTS.md", _subagent_run._subagent_memory(answer_only))
    process: _gemini.GeminiProcess | None = None

    def make_process(home: Path, report: Callable[[int | None, str], None]) -> _gemini.GeminiProcess:
        nonlocal process
        env = {
            **_session_setup._session_env(_session_setup._export_runtime_env()),
            "HOME": str(home),
            "AGENT_FACTORY_WORKSPACE": str(work),
            "AGENT_FACTORY_BRIDGE_DIR": str(bridge_dir),
        }
        # Each worker needs a fresh journal: a prior worker's pending turn must never replay.
        process = _gemini.GeminiProcess(
            cwd=work,
            env=_gemini_credentials.process_env(env, home),
            model=model,
            effort=effort,
            pending_file=home / "gemini-worker-pending.json",
            report=report,
        )
        return process

    async with _subagent_run._worker_bridge(work, bridge_dir, brief) as bridge:
        try:
            session = account(make_process)
        except _gemini.GeminiUnavailable as exc:
            await bridge.alert_owner(str(exc), 86400)
            raise RuntimeError(f"{_usage.USAGE_LIMIT_MARK} Gemini worker failed: {exc}") from exc
        if session is None:
            raise RuntimeError("Gemini worker account unavailable")
        try:
            outcome = await session.turn(prompt)
            if outcome in (_gemini_runtime.Outcome.DISABLED, _gemini_runtime.Outcome.BAD_CREDENTIAL):
                message = (
                    _gemini_refusal.DISABLED_ALERT
                    if outcome == _gemini_runtime.Outcome.DISABLED
                    else _gemini_refusal.CREDENTIAL_ALERT
                )
                await bridge.alert_owner(message, 86400)
                raise RuntimeError(f"{_usage.USAGE_LIMIT_MARK} Gemini worker failed: {message}")
            if outcome == _gemini_runtime.Outcome.RATE_LIMITED:
                # The mark is what makes the caller wait or re-route, as for Codex's usage limit.
                raise RuntimeError(f"{_usage.USAGE_LIMIT_MARK} Gemini worker failed: 429")
            if outcome != _gemini_runtime.Outcome.OK or (process is not None and process.returncode):
                if process is not None and process.failure_reason == "output limit exceeded":
                    raise RuntimeError("Gemini worker failed: output limit exceeded")
                if process is None or not process.turn_records:
                    raise RuntimeError("Gemini worker failed")
                # The trailer stays last: `_usage._USAGE_TRAILER` anchors at the end of the text.
                raise RuntimeError(
                    "Gemini worker failed: "
                    + _gemini_turns.format_row(process.turn_records[-1])
                    + _gemini_turns.format_trailer(process.turn_records)
                )
            if (
                process is None
                or not isinstance(process.last_message, str)
                or not process.last_message.strip()
            ):
                raise RuntimeError("Gemini worker returned no result")
            answer = process.last_message

            def format_trailer() -> str:
                return _gemini_turns.format_trailer(process.turn_records)

            if verdict_followup:
                followup_outcome = _gemini_runtime.Outcome.OK

                async def followup_turn(session_id: str, followup_prompt: str) -> dict[str, Any]:
                    nonlocal followup_outcome
                    followup_outcome = await asyncio.wait_for(
                        session.turn(followup_prompt + " Reply as VERDICT: PASS or VERDICT: FAIL."),
                        timeout=_verdict_recovery.FOLLOWUP_TIMEOUT_S,
                    )
                    if followup_outcome != _gemini_runtime.Outcome.OK or process.returncode:
                        raise RuntimeError("Gemini verdict follow-up failed")
                    return {"result": process.last_message}

                followup = await _verdict_recovery.recover(
                    answer, {"session_id": process.conversation_id}, followup_turn
                )
                # recover() handles ordinary follow-up errors, but an account refusal must reach the
                # router after alerting the owner, just as it does on the first turn.
                if followup_outcome in (
                    _gemini_runtime.Outcome.DISABLED,
                    _gemini_runtime.Outcome.BAD_CREDENTIAL,
                ):
                    message = (
                        _gemini_refusal.DISABLED_ALERT
                        if followup_outcome == _gemini_runtime.Outcome.DISABLED
                        else _gemini_refusal.CREDENTIAL_ALERT
                    )
                    await bridge.alert_owner(message, 86400)
                    raise RuntimeError(f"{_usage.USAGE_LIMIT_MARK} Gemini worker failed: {message}")
                if followup_outcome == _gemini_runtime.Outcome.RATE_LIMITED:
                    raise RuntimeError(f"{_usage.USAGE_LIMIT_MARK} Gemini worker failed: 429")
                return followup.text + _verdict_recovery.with_followup(format_trailer(), followup)
            return answer + format_trailer()
        finally:
            cancelled = isinstance(sys.exception(), asyncio.CancelledError)
            closing = asyncio.create_task(session.close())
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                await closing
                raise
            except RuntimeError:
                # A cancelled session retains its lease for operator recovery.
                if not cancelled:
                    raise
