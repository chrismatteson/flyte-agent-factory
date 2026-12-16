"""`agent.project` on a Gemini coordinator, through the real `GeminiAdapter` start.

The account lease is in an in-memory state store and the credential is a function returning bytes; the engine
is an `agy` executable on disk; only the cloud edges of `project` (tests/test_codex_author.py's fixture) are
replaced. Nothing here reaches a network.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import flyte.errors
import pytest

from flyte_agent_factory import (
    _account_lease,
    _account_safety,
    _engine,
    _gemini,
    _gemini_coordinator,
    _gemini_runtime,
    _gemini_turns,
    _session_config,
    _state_bucket,
    _supervise,
    _unprivileged,
    agent,
)
from tests.test_codex_author import project as project
from tests.test_gemini_runtime import lease_held

LeaseError = _account_lease.LeaseError

AGY_OK = (
    "#!/usr/bin/env python3\n"
    "import json, os, sys\n"
    "from pathlib import Path\n"
    "prompt = sys.argv[sys.argv.index('-p') + 1]\n"
    "Path(os.environ['HOME'], 'prompts').open('a').write(prompt + '\\n')\n"
    "result = {'conversation_id': 'c-1', 'status': 'SUCCESS', 'response': 'finished the turn'}\n"
    "print(json.dumps({'event': 'result', 'result': result}), flush=True)\n"
)

# Exits 3 with a diagnostic on stderr and nothing on stdout, as a broken install does.
AGY_FAILS = (
    "#!/usr/bin/env python3\n"
    "import sys\n"
    "print('agy: cannot reach the model backend', file=sys.stderr)\n"
    "sys.exit(3)\n"
)


def QUEUED(text, timeout):
    """Queue the owner alert; the unqueued case is test_startup_refusal_without_queued_alert_fails_closed."""
    return "alert-id"


async def start(adapter):
    return await adapter.start(
        candidates=[], timeline=None, model="", effort="", grant_env={}, stop=asyncio.Event()
    )


@pytest.fixture
def setup_adapter(tmp_path, monkeypatch):
    """The adapter's authority (store, account, read and write login) and a fake `agy` that refreshes it."""
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path / "state")
    cli = tmp_path / "agy"
    cli.write_text(AGY_OK)
    cli.chmod(0o755)
    original = _gemini.GeminiProcess

    def factory(**kwargs):
        kwargs["command"] = str(cli)
        return original(**kwargs)

    monkeypatch.setattr(_gemini, "GeminiProcess", factory)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    authority = (store, _account_safety.account_id("account-a"), lambda: b"login", lambda value: None)
    return store, authority


@pytest.fixture
def gemini(project, setup_adapter, monkeypatch, tmp_path):
    """A Gemini-only slot: `project` pinned to Gemini, the real adapter on a fake lease, and a fake `agy`."""
    store, authority = setup_adapter
    monkeypatch.setitem(
        _engine.ADAPTERS,
        "gemini",
        _gemini.GeminiAdapter(
            authority=authority, containment_proof=lambda process: True, notify_owner=QUEUED
        ),
    )
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_ACCOUNT", "account-a")
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_SECRET", "gemini_login_one")
    monkeypatch.setenv("AGENT_FACTORY_COORDINATOR_ENGINE", "gemini")
    monkeypatch.setenv("AGENT_FACTORY_ENGINE_FALLBACK", "never")
    monkeypatch.chdir(project.workspace)
    cli = tmp_path / "agy"

    def run_with(script: str, pump=None):
        cli.write_text(script)
        if pump is not None:
            monkeypatch.setattr(_supervise, "_pump", pump)

    project.run_with = run_with
    project.store = store
    project.authority = authority
    return project


def after_first_turn(then):
    """Return a `_pump` that waits for the kickoff turn, then runs `then(proc, stop)`."""

    async def pump(bridge, proc, tl, stop, *, kickoff="", **kwargs):
        await asyncio.sleep(0.05)  # the kickoff is submitted just after the pump starts
        await proc.wait()
        # `wait` returns when agy exits; the adapter's own turn bookkeeping (journal, lease) ends after it,
        # and a stop that cancels it half-way is a failed session, not what these tests are about.
        while proc.coordinator_turn_pending:
            await asyncio.sleep(0.01)
        await then(proc, stop)

    return pump


async def test_project_runs_the_first_agy_turn_and_reads_its_stream_json_result(gemini):
    seen: dict[str, Any] = {}

    async def then(proc, stop):
        seen["message"] = proc.last_message
        seen["conversation"] = proc.conversation_id
        seen["tail"] = list(proc.tail)
        stop.set()

    gemini.run_with(AGY_OK, after_first_turn(then))
    result, _ = await agent.project.func("brief", browser=False)

    assert seen["message"] == "finished the turn"
    assert seen["conversation"] == "c-1"
    assert "stopped on request" in result
    # The lease was taken for the turn and given back when the project stopped.
    assert not lease_held(gemini.store, _account_safety.account_id("account-a"))


async def test_an_idle_gemini_session_is_not_a_clean_exit(gemini):
    """With only Gemini the supervisor waits on the process; an idle wait (rc 0) must not end the project."""

    async def then(proc, stop):
        await asyncio.sleep(0.5)  # idle between turns: the old `proc.wait()` returned 0 here
        stop.set()

    gemini.run_with(AGY_OK, after_first_turn(then))
    result, _ = await agent.project.func("brief", browser=False)

    assert "stopped on request" in result
    assert "session ended cleanly" not in result


async def test_a_failing_gemini_turn_raises_the_exit_error_naming_gemini_and_showing_its_stderr(gemini):
    async def then(proc, stop):
        await asyncio.Event().wait()

    gemini.run_with(AGY_FAILS, after_first_turn(then))
    with pytest.raises(RuntimeError, match=r"Gemini exited with status 3; retrying") as raised:
        await agent.project.func("brief", browser=False)

    assert "Claude Code" not in str(raised.value)
    assert "agy: cannot reach the model backend" in str(raised.value)


# Rejects the requested model on stdout, as a result event, after counting its own spawns.
AGY_REJECTS_MODEL = (
    "#!/usr/bin/env python3\n"
    "import json, os, sys\n"
    "from pathlib import Path\n"
    "Path(SPAWNS).open('a').write('x')\n"
    "init = {'cwd': '/w', 'tools': [], 'permission_mode': 'request-review'}\n"
    "result = {'status': 'ERROR', 'error': {'message': 'model carbon is not available to this account'}}\n"
    "print(json.dumps({'event': 'result', 'result': result}), flush=True)\n"
    "sys.exit(3)\n"
)


async def test_a_rejected_model_is_one_spawn_and_its_reason_is_in_the_row_not_the_tail(
    gemini, monkeypatch, tmp_path
):
    monkeypatch.setenv("AGENT_FACTORY_AUTHOR_GEMINI_MODEL", "carbon")
    seen: dict[str, Any] = {}

    async def pump(bridge, proc, tl, stop, *, kickoff="", **kwargs):
        # agy exits at once, and the supervisor's exit error can win any race with a callback here,
        # so keep the process and read what it left after the error.
        seen["proc"] = proc
        await asyncio.Event().wait()

    spawns = tmp_path / "spawns"  # outside agy's home, which is removed when agy ends
    gemini.run_with(AGY_REJECTS_MODEL.replace("SPAWNS", repr(str(spawns))), pump)
    with pytest.raises(RuntimeError, match=r"Gemini exited with status 3"):
        await agent.project.func("brief", browser=False)

    tail = "\n".join(seen["proc"].tail)
    assert spawns.read_text() == "x"
    rows = [text for _, _, text in gemini.timeline._rows if text.startswith("gemini turn:")]
    assert len(rows) == 1
    assert "requested: carbon" in rows[0]
    assert "agy said: " in rows[0] and "model carbon is not available to this account" in rows[0]
    assert "not available" not in tail


async def test_the_timeline_header_says_gemini_when_gemini_is_the_coordinator(gemini):
    async def then(proc, stop):
        stop.set()

    gemini.run_with(AGY_OK, after_first_turn(then))
    await agent.project.func("brief", browser=False)
    assert gemini.timeline._labels["engine"] == "gemini"


async def test_a_gemini_exit_is_not_reported_while_its_turn_is_still_pending(monkeypatch):
    """Both coordinator processes wait for the turn to finish: a stop mid-turn would fail the session."""
    process = _gemini.GeminiProcess(cwd=Path("."), env={}, command="agy")
    process._returncode = 3
    process.coordinator_turn_pending = True
    real_sleep = asyncio.sleep

    async def yield_only(_seconds):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", yield_only)
    waiting = asyncio.ensure_future(process.wait_for_exit())
    for _ in range(20):
        await real_sleep(0)
    assert not waiting.done()
    process.coordinator_turn_pending = False
    assert await asyncio.wait_for(waiting, 5) == 3


async def test_a_process_tail_is_bounded_and_holds_stderr_only(tmp_path):
    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        # No digits in the filler: a `403` in stderr is an account-disabled refusal and would kill agy.
        "for _ in range(600):\n"
        "    print('filler ' + 'x' * 1500, file=sys.stderr)\n"
        "print('the last line', file=sys.stderr)\n"
        "result = {'status': 'ERROR', 'response': 'SECRET-IN-STDOUT'}\n"
        "print(json.dumps({'event': 'result', 'result': result}))\n"
        "sys.exit(3)\n"
    )
    cli.chmod(0o755)
    process = _gemini.GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path)},
        command=str(cli),
        pending_file=tmp_path / "pending",
    )
    await process.submit("go")
    assert await process.wait() == 3
    assert len(process.tail) == _gemini._TAIL_LINES
    assert process.tail[-1] == "the last line"
    assert all(len(line) <= _gemini._TAIL_LINE_CHARS for line in process.tail)
    assert "SECRET-IN-STDOUT" not in "\n".join(process.tail)


def test_exit_error_names_each_engine():
    for engine, name in (("claude", "Claude Code"), ("codex", "Codex"), ("gemini", "Gemini")):
        error = _unprivileged.exit_error(engine, 3, "tail", SimpleNamespace())
        assert str(error).startswith(f"{name} exited with status 3")
        assert not isinstance(error, flyte.errors.NonRecoverableError)


async def test_a_gemini_exit_goes_through_the_coordinator_process(setup_adapter, tmp_path):
    """`CoordinatorProcess` delegates `tail` and `wait_for_exit`, which are what the supervisor reads."""
    _, authority = setup_adapter
    (tmp_path / "agy").write_text(AGY_FAILS)
    adapter = _gemini.GeminiAdapter(
        authority=authority, containment_proof=lambda process: True, notify_owner=QUEUED
    )
    proc = _engine.CoordinatorProcess(await start(adapter), adapter)
    assert await proc.submit("go")
    assert await asyncio.wait_for(proc.wait_for_exit(), 10) == 3
    assert "cannot reach the model backend" in "\n".join(proc.tail)
    await proc.stop()


# --- the account is held by another project: the start is refused, not a crash ------------------------


async def test_a_busy_account_is_a_refusal_the_start_loop_waits_on(setup_adapter):
    _, authority = setup_adapter
    adapter = _gemini.GeminiAdapter(
        authority=authority, containment_proof=lambda process: True, notify_owner=QUEUED
    )
    first = await start(adapter)
    rows: list[tuple[str, str]] = []
    timeline: Any = SimpleNamespace(row=lambda icon, text: rows.append((icon, text)))
    with pytest.raises(_gemini.GeminiAccountBusy, match="in use by another live run") as busy:
        await start(adapter)
    # The refusal names what an operator must confirm to reset the lease.
    authority = adapter._authority
    assert authority is not None
    held = _account_lease.read_gemini(*authority[:2])
    assert held.holder and f"holder {held.holder}, generation {held.generation}, expires " in str(busy.value)
    refusal = _gemini_coordinator.classify_refusal(busy.value, "gemini", timeline)
    assert refusal is not None and refusal.outcome == _gemini_runtime.Outcome.ACCOUNT_BUSY
    assert rows == []  # a busy account is a wait, not a warning
    # Only a Gemini coordinator's start is read this way; anything else is not this refusal.
    assert _gemini_coordinator.classify_refusal(busy.value, "claude", timeline) is None
    await adapter.stop(first)


async def test_a_malformed_lease_is_a_refusal_not_a_crash(setup_adapter):
    store, authority = setup_adapter
    store.write({_account_lease._gemini_key(authority[1]): b"not json"}, "corrupt the lease")
    adapter = _gemini.GeminiAdapter(
        authority=authority, containment_proof=lambda process: True, notify_owner=QUEUED
    )
    with pytest.raises(LeaseError) as bad:
        await start(adapter)
    rows: list[tuple[str, str]] = []
    timeline: Any = SimpleNamespace(row=lambda icon, text: rows.append((icon, text)))
    refusal = _gemini_coordinator.classify_refusal(bad.value, "gemini", timeline)
    assert refusal is not None and refusal.outcome == _gemini_runtime.Outcome.LEASE_LOST
    assert rows


@pytest.mark.parametrize("fallback", [None, "allow"])
async def test_a_busy_account_is_a_wait_not_a_failure_and_the_start_goes_on_once_it_is_free(
    gemini, monkeypatch, fallback
):
    """Another run holds the one account: this pod names it, waits, and starts once it is released."""
    from flyte_agent_factory import _author

    if fallback is None:
        monkeypatch.delenv("AGENT_FACTORY_ENGINE_FALLBACK", raising=False)
    else:
        monkeypatch.setenv("AGENT_FACTORY_ENGINE_FALLBACK", fallback)

    monkeypatch.setattr(_author, "_GEMINI_BUSY_POLL_S", 0.05)
    holder = _gemini.GeminiAdapter(
        authority=gemini.authority, containment_proof=lambda process: True, notify_owner=QUEUED
    )
    first = await start(holder)

    async def then(proc, stop):
        stop.set()

    gemini.run_with(AGY_OK, after_first_turn(then))
    running = asyncio.ensure_future(agent.project.func("brief", browser=False))
    for _ in range(200):
        if any("account-a is in use by another live run" in row[2] for row in gemini.timeline._rows):
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("the busy account was not reported")
    assert not running.done()
    await holder.stop(first)
    result, _ = await asyncio.wait_for(running, 30)
    assert "stopped on request" in result


AGY_ARGV = (
    "#!/usr/bin/env python3\n"
    "import json, os, sys\n"
    "from pathlib import Path\n"
    "Path(os.environ['HOME'], 'argv').write_text(json.dumps(sys.argv[1:]))\n"
    "if '--model' in sys.argv:\n"
    "    init = {'model': sys.argv[sys.argv.index('--model') + 1]}\n"
    "    print(json.dumps({'event': 'init', 'init': init}), flush=True)\n"
    "result = {'conversation_id': 'c-1', 'status': 'SUCCESS', 'response': 'ok', 'num_turns': 3,\n"
    "          'usage': {'input_tokens': 9, 'thinking_tokens': 4}}\n"
    "print(json.dumps({'event': 'result', 'result': result}), flush=True)\n"
)


@pytest.mark.parametrize(
    ("configured", "expected"), [("neon", "neon"), ("", None)], ids=["configured", "none-configured"]
)
async def test_a_claude_launch_model_never_reaches_agy(gemini, monkeypatch, configured, expected):
    """The default launch passes `model="opus"`; agy gets the configured slug, or no `--model` at all."""
    monkeypatch.setenv("AGENT_FACTORY_AUTHOR_GEMINI_MODEL", configured)
    monkeypatch.setattr(_session_config, "_usage", {})
    monkeypatch.setattr(_session_config, "_usage_loaded", True)
    seen: dict[str, Any] = {}

    async def then(proc, stop):
        seen["model"] = proc.model
        seen["argv"] = json.loads((Path(proc.env["HOME"]) / "argv").read_text())
        stop.set()

    gemini.run_with(AGY_ARGV, after_first_turn(then))
    await agent.project.func("brief", browser=False, model="opus", effort="max-claude")

    assert seen["model"] == (expected or "")
    assert ("--model" in seen["argv"]) is (expected is not None)
    if expected:
        assert seen["argv"][seen["argv"].index("--model") + 1] == expected
    assert "opus" not in seen["argv"]
    assert "max-claude" not in seen["argv"]
    # The coordinator's turn is in the usage ledger; the round is not known there, so it is `author@0`.
    row = _session_config._usage["author@0"]
    assert (row["input_tokens"], row["thinking_tokens"], row["turns"]) == (9, 4, 3)
    assert row["engines"] == ["gemini"]
    assert row["requested_models"] == ([expected] if expected else ["agy default"])


# Exits 4 with an ERROR result for its `--model`, and appends each spawn's argv to the file `SPAWNS`
# (its HOME is removed when the session fails).
AGY_ERRORS = (
    "#!/usr/bin/env python3\n"
    "import json, sys\n"
    "open(SPAWNS, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
    "init = {'model': sys.argv[sys.argv.index('--model') + 1]} if '--model' in sys.argv else {}\n"
    "print(json.dumps({'event': 'init', 'init': init}), flush=True)\n"
    "result = {'conversation_id': 'c-1', 'status': 'ERROR', 'response': ''}\n"
    "print(json.dumps({'event': 'result', 'result': result}), flush=True)\n"
    "sys.exit(4)\n"
)


async def test_a_failed_turn_is_one_spawn_and_its_row_names_the_requested_model_and_status(
    gemini, monkeypatch, tmp_path
):
    monkeypatch.setenv("AGENT_FACTORY_AUTHOR_GEMINI_MODEL", "neon")
    rows: list[str] = []
    spawns_file = tmp_path / "spawns"

    async def then(proc, stop):
        await asyncio.Event().wait()

    real_row = _gemini_turns.format_row

    def record_row(rec: dict[str, Any]) -> str:
        rows.append(real_row(rec))
        return rows[-1]

    monkeypatch.setattr(_gemini_turns, "format_row", record_row)
    gemini.run_with(AGY_ERRORS.replace("SPAWNS", repr(str(spawns_file))), after_first_turn(then))
    with pytest.raises(RuntimeError, match=r"Gemini exited with status 4"):
        await agent.project.func("brief", browser=False)

    spawns = [json.loads(line) for line in spawns_file.read_text().splitlines()]
    assert len(spawns) == 1
    assert spawns[0][spawns[0].index("--model") + 1] == "neon"
    assert len(rows) == 1
    assert rows[0].startswith("gemini turn: neon; status ERROR;")
