"""Every engine's author process meets what the supervisor reads from it (upstream issue #197).

`_supervise._pump` reads the author process by name and `AuthorSession.__getattr__` forwards every name it
does not define. A missing one is an AttributeError inside the pump, which stops it (the timeline row
"the pump loop stopped") with the run otherwise healthy: no DONE, checks, review or PR. `GeminiProcess` lacked
`login_expired` and a live run died 34 s in.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

import pytest

from flyte_agent_factory import (
    _author,
    _author_session,
    _gemini,
    _pre_review,
    _review,
    _session_config,
    _supervise_support,
    _timeline,
    _usage,
)
from flyte_agent_factory._codex_process import CodexAuthor
from flyte_agent_factory._process import ClaudeProcess
from flyte_agent_factory._stream_process import StreamClaudeProcess
from tests._wait import wait_for
from tests.test_nudge import _pump, _Queue, repo  # noqa: F401 -- the fixture
from tests.test_review_retry import _commit_criteria

# Read with no default, on the process itself or through `AuthorSession`: `_author._assert_logged_in`, the
# limit handling and idle detection in `_supervise._pump`, the compaction wait in `_supervise_support`.
READ_WITHOUT_DEFAULT = (
    "login_expired",
    "returncode",
    "tail",
    "limit_hit_at",
    "limit_text",
    "last_output",
    "submit",
    "stop",
    "wait",
)
# Read with `getattr(proc, name, default)`. A process without them runs, but idle detection and the limit
# episode's "did it answer" check then see nothing; so the engines that can supply them do.
READ_WITH_DEFAULT = ("output_count", "last_submission")


def _processes(tmp_path: Path) -> dict[str, Any]:
    env = dict(os.environ)
    return {
        "gemini": _gemini.GeminiProcess(
            cwd=tmp_path, env=env, command="agy", pending_file=tmp_path / "gemini-pending.json"
        ),
        "claude": ClaudeProcess(["claude"], cwd=tmp_path, env=env, prompt_rules=[]),
        "stream": StreamClaudeProcess(["claude"], cwd=tmp_path, env=env),
        "codex": CodexAuthor(thread_file=tmp_path / "thread", cwd=tmp_path, env=env),
    }


@pytest.mark.parametrize("name", ["gemini", "claude", "stream", "codex"])
def test_every_engine_has_what_the_supervisor_reads(tmp_path, name):
    process = _processes(tmp_path)[name]
    missing = [attr for attr in (*READ_WITHOUT_DEFAULT, *READ_WITH_DEFAULT) if not hasattr(process, attr)]
    assert not missing, f"{type(process).__name__} lacks {missing}, which the supervisor reads"
    assert process.login_expired is False


def test_gemini_keeps_the_defaults_the_supervisor_already_reads_right(tmp_path):
    process = _processes(tmp_path)["gemini"]
    # No screen, so no menu: `getattr(proc, "menu", None)` is None and `proc.type` is never reached.
    assert getattr(process, "menu", None) is None
    # The inbox reads this to tell the author's own turns from a human's in a transcript; agy writes none.
    assert list(getattr(process, "sent_texts", [])) == []
    # Only the router-driven handoff sets these; the supervisor reads them with defaults.
    for name in ("limit_kind", "limit_reset_at", "meter", "deliver_held"):
        assert getattr(process, name, None) is None


AGY = (
    "#!/usr/bin/env python3\n"
    "import json\n"
    "result = {'conversation_id': 'c-1', 'status': 'SUCCESS', 'response': 'finished the turn'}\n"
    "print(json.dumps({'event': 'result', 'result': result}), flush=True)\n"
)


def _real_gemini(tmp_path):
    cli = tmp_path / "agy"
    cli.write_text(AGY)
    cli.chmod(0o755)
    return _gemini.GeminiProcess(
        cwd=tmp_path,
        env=dict(os.environ),
        command=str(cli),
        pending_file=tmp_path / "state" / "gemini-pending.json",
    )


def test_a_gemini_process_that_has_run_nothing_reports_no_activity(tmp_path):
    process = _real_gemini(tmp_path)
    assert (process.last_output, process.output_count, process.last_submission) == (None, 0, None)


@pytest.mark.asyncio
async def test_a_gemini_turn_is_visible_to_idle_detection_and_the_limit_check(tmp_path):
    process: Any = _real_gemini(tmp_path)
    before = time.monotonic()
    assert await process.submit("go")
    assert process.last_output is not None and process.last_output >= before, "a turn in flight is activity"
    assert process.last_submission is not None and process.last_submission[:1] == ("go",)
    assert await process.wait() == 0
    assert process.output_count == len("finished the turn")
    assert process.last_output is not None and process.last_output >= before
    assert process.last_submission[2] == 0, "the count when it was sent, to measure growth against"


@pytest.mark.asyncio
async def test_a_refused_gemini_turn_is_not_growth(tmp_path):
    """A refusal's diagnostics are not an answer: the limit episode ends on growth after a resume."""
    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "print('429 RESOURCE_EXHAUSTED ' * 400, file=sys.stderr)\n"
        "sys.exit(1)\n"
    )
    cli.chmod(0o755)
    process = _gemini.GeminiProcess(
        cwd=tmp_path, env=dict(os.environ), command=str(cli), pending_file=tmp_path / "p.json"
    )
    assert await process.submit("go")
    await process.wait()
    assert process.output_count == 0


@pytest.mark.asyncio
async def test_the_pump_runs_a_gemini_session_to_checks_and_review(
    repo,  # noqa: F811 -- `repo` is the imported pytest fixture
    tmp_path,
    monkeypatch,
):
    """The real pump on a real `GeminiProcess` (only `agy` is faked): a tick, DONE, the checks, QA review."""
    _commit_criteria(repo)
    monkeypatch.setattr(_usage, "_author_engine", "gemini")
    monkeypatch.setattr(_session_config, "POLL_EVERY_S", 0.0)
    monkeypatch.setenv("AGENT_FACTORY_LANE_REQUEST_ID", "gemini-contract-test")
    checked, reviewed, logins = [], [], []

    async def check(work, workspace, timeline, note):
        checked.append(note)

    async def review(workspace, brief, acceptance, round_, timeline):
        reviewed.append(round_)
        return True, "", None, ""

    monkeypatch.setattr(_pre_review, "check", check)
    monkeypatch.setattr(_review, "_review_round", review)
    real_assert = _author._assert_logged_in

    def assert_logged_in(proc):
        logins.append(proc.login_expired)
        real_assert(proc)

    monkeypatch.setattr(_author, "_assert_logged_in", assert_logged_in)

    # What `agent.project` hands the pump: the author session around the engine's process.
    session = _author_session.AuthorSession(
        _real_gemini(tmp_path), tmp_path / "state" / "author-pending.json"
    )
    bridge, timeline, stop = _Queue(), _timeline._Timeline(), asyncio.Event()
    pump = asyncio.create_task(
        _supervise_support._supervised(
            _pump(bridge, session, timeline, stop, workspace=repo, brief="b", kickoff="start"),
            "pump",
            timeline,
            stop,
        )
    )
    try:
        await wait_for(lambda: logins, what="a tick that asserts the login")
        bridge.push("DONE: built it")
        await wait_for(lambda: reviewed or pump.done(), what="the review the DONE leads to")
    finally:
        stop.set()
        await asyncio.wait_for(pump, timeout=30)

    assert "loop stopped" not in timeline.render()
    assert logins and set(logins) == {False}
    assert checked == ["DONE: built it"], "the pre-review checks ran on the DONE"
    assert reviewed == [1], "and the QA review followed"
