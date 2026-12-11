"""Supervisor reporting after review and session exit."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from flyte_agent_factory import _inbox, _session_config, _supervise_support, _timeline
from flyte_agent_factory._process import ClaudeProcess


def _record_session_end(
    proc: ClaudeProcess,
    timeline: _timeline._Timeline,
    stop: asyncio.Event,
    workspace: Path | None,
    started_at: float,
    passed_round: int | None,
    qa_round: int,
    qa_task: Any,
) -> None:
    if getattr(proc, "returncode", None) is not None:
        human_exit = proc.returncode == 0 and _inbox._human_exit(
            _session_config.CONFIG_DIR,
            workspace or _session_config.WORKSPACE,
            list(getattr(proc, "sent_texts", [])),
            started_at,
        )
        ended = "session ended by the human" if human_exit else "the session process exited"
        if passed_round is not None:
            ended += f" after passing review in round {passed_round}"
        elif qa_round:
            when = "during" if qa_task is not None else "after"
            ended += f" {when} review round {qa_round}; not passed by review"
        else:
            ended += "; never reviewed"
        if proc.returncode == 0:
            timeline.session_end = ended
            if not stop.is_set():
                timeline.row("🏁", ended)
                timeline.activity(ended)
                timeline.session_end_written = True
        elif not stop.is_set():
            timeline.row(
                "⚠️", f"session process died with code {proc.returncode} during review round {qa_round}"
            )


async def _grant_converging_round(
    proc: ClaudeProcess,
    timeline: _timeline._Timeline,
    workspace: Path,
    review_sha: str,
    qa_round: int,
    findings: str,
) -> None:
    # The ceiling, but the planner says review is converging: grant the round
    # ourselves. A past run escalated at rounds 6 and 7 only for the operator to
    # read the narrowing findings and grant exactly this, twice.
    _session_config._granted_rounds += 1
    await _supervise_support._post_verdict(
        workspace,
        timeline,
        review_sha,
        qa_round,
        _supervise_support.describe_rejection(qa_round, timeline),
    )
    timeline.row(
        "🔁",
        f"round {qa_round} was the ceiling, but the planner says review is converging; "
        f"granted round {_session_config._max_rounds()} automatically",
    )
    timeline.phase("building")
    timeline.activity(f"QA round {qa_round} failed -- back to the session (extra round granted)")
    await proc.submit(
        "Not done yet. Review rejected the work again, but it is converging, so one more "
        f"round has been granted (round {_session_config._max_rounds()} is now the last). "
        f"Work through the "
        "plan below -- root causes first, a test for each fix -- then declare DONE again.\n\n"
        f"{findings}",
        label=f"Review round {qa_round} rejected your work",
    )


async def _reject_review(
    proc: ClaudeProcess,
    timeline: _timeline._Timeline,
    workspace: Path,
    review_sha: str,
    qa_round: int,
    findings: str,
) -> None:
    await _supervise_support._post_verdict(
        workspace,
        timeline,
        review_sha,
        qa_round,
        _supervise_support.describe_rejection(qa_round, timeline),
    )
    timeline.phase("building")
    timeline.activity(f"QA round {qa_round} failed -- back to the session")
    await proc.submit(
        "Not done yet. An independent reviewer went through your work against the "
        f"brief and rejected it (round {qa_round} of at most "
        f"{_session_config._max_rounds()}). Work "
        "through the plan below if there is one -- root causes first, a test for each "
        "fix -- or if you believe a finding is wrong, say why in your next "
        "`flyte-note` rather than ignoring it -- then declare DONE again.\n\n"
        f"{findings}",
        label=f"Review round {qa_round} rejected your work",
    )
