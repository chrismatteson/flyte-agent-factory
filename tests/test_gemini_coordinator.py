"""A Gemini coordinator (`COORDINATOR_ENGINE=gemini`): the setup `project` does before the session starts.

`project` is driven through its real engine choice, workspace and instruction writing, with the
fixture of tests/test_codex_author.py; the session start itself is where it stops, because starting `agy`
needs the account lease, which tests/test_gemini_worker.py covers.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import flyte.errors
import pytest

from flyte_agent_factory import (
    _engine,
    _gates,
    _policy,
    _seal_session,
    _session_setup,
    _supervise_support,
    _usage,
    agent,
)
from tests.test_codex_author import project as project


class Reached(Exception):
    pass


@pytest.fixture
def gemini(project, monkeypatch):
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_ACCOUNT", "account-a")
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_SECRET", "agents/gemini-login/token")
    monkeypatch.setenv("AGENT_FACTORY_COORDINATOR_ENGINE", "gemini")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "t")

    async def start(*args, **kwargs):
        raise Reached

    monkeypatch.setattr(_engine, "start_author", start)
    return project


async def test_the_instructions_land_where_agy_reads_them_and_the_browser_is_off(gemini, monkeypatch):
    (gemini.workspace / "AGENTS.md").write_text("# The project's own rules\n")
    started = []

    async def browser(timeline):
        started.append(True)
        return True, None

    monkeypatch.setattr(_session_setup, "_start_browser", browser)
    with pytest.raises(Reached):
        await agent.project.func("brief", browser=True)

    assert _usage._author_engine == "gemini"
    assert (gemini.workspace / "AGENTS.md").read_text() == "# The project's own rules\n", "the project's own"
    text = (gemini.workspace / "GEMINI.md").read_text()
    assert "agent-factory" in text
    assert "/GEMINI.md" in _gates.HARNESS_PATHS, "kept out of the project's diff, as CLAUDE.md is"
    assert not (gemini.state_root / "codex" / "AGENTS.md").exists()
    assert not (gemini.workspace / "CLAUDE.md").exists()
    # The gemini note, not the Codex or Claude one.
    assert "You are a Gemini session" in text
    assert "Codex session" not in text and "roles in `.claude/agents/` share" not in text
    assert "Send a `PushNotification`" not in text
    # No browser, and the timeline says why.
    assert started == [] and "as the `browser` MCP server" not in text
    assert any("gemini coordinator: runs without the browser" in row[2] for row in gemini.timeline._rows)


async def test_no_browser_row_when_none_was_asked_for(gemini):
    with pytest.raises(Reached):
        await agent.project.func("brief", browser=False)
    assert not any("without the browser" in row[2] for row in gemini.timeline._rows)


async def test_supervisor_nudges_to_a_gemini_author_name_neither_pushnotification_nor_compact(monkeypatch):
    monkeypatch.setattr(_usage, "_author_engine", "gemini")
    monkeypatch.setattr(_policy, "read", lambda name, default="": "1")
    assert "PushNotification" not in _supervise_support._tell_human_first("what was delivered")
    submitted, rows = [], []

    async def submit(*args, **kwargs):
        submitted.append(args)

    proc = SimpleNamespace(submit=submit)
    timeline = SimpleNamespace(row=lambda icon, text: rows.append(text))
    assert (
        await _supervise_support._compact_between_rounds(
            cast(Any, proc), cast(Any, timeline), asyncio.Event()
        )
        is True
    )
    assert submitted == [] and "a Gemini coordinator cannot be compacted" in rows[0]


def test_claude_keeps_its_pushnotification_and_compact(monkeypatch):
    monkeypatch.setattr(_usage, "_author_engine", "claude")
    assert "PushNotification" in _supervise_support._tell_human_first("x")


def test_sealing_a_gemini_coordinator_fails_clearly(tmp_path):
    with pytest.raises(flyte.errors.NonRecoverableError, match="sealed run cannot use the Gemini"):
        _seal_session.begin("{}", "gemini", tmp_path / "push")
