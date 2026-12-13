import contextlib
import os
from pathlib import Path
from typing import Any, cast

import pytest

from flyte_agent_factory._gemini import GeminiAdapter, GeminiProcess


async def _admitted():
    yield


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    from flyte_agent_factory import _session_config

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path / "state")


@pytest.fixture
def fake_agy(tmp_path: Path) -> Path:
    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "Path(os.environ['ARGV_FILE']).write_text(json.dumps(sys.argv[1:]))\n"
        "prompt = sys.argv[sys.argv.index('-p') + 1]\n"
        "if os.environ.get('PROMPTS'):\n"
        "    with open(os.environ['PROMPTS'], 'a') as f: f.write(prompt + '\\n')\n"
        "result = {'conversation_id': 'test-id', 'status': 'SUCCESS'}\n"
        "result['response'] = os.environ.get('RESPONSE', 'done')\n"
        "print(json.dumps({'event': 'result', 'result': result}), flush=True)\n"
        "if os.environ.get('HANG'): time.sleep(60)\n"
        "sys.exit(int(os.environ.get('EXIT_CODE', '0')))\n"
    )
    cli.chmod(0o755)
    return cli


@pytest.mark.asyncio
async def test_turn_uses_headless_arguments_and_preserves_prompt(fake_agy, tmp_path):
    import json

    argv_file = tmp_path / "argv.json"
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "ARGV_FILE": str(argv_file), "PROMPTS": str(tmp_path / "prompts")},
        command=str(fake_agy),
    )
    prompt = "-hello; $(touch bad)\n--model injected 'quoted'"
    assert await process.submit(prompt)
    assert await process.wait() == 0
    assert json.loads(argv_file.read_text()) == [
        "--print-timeout",
        "900s",
        "-p",
        prompt,
        "--output-format",
        "stream-json",
    ]
    assert (tmp_path / "prompts").read_text() == prompt + "\n"
    assert process.last_message.strip() == "done"
    assert not (tmp_path / "bad").exists()
    assert process.returncode is None


@pytest.mark.asyncio
@pytest.mark.parametrize("response", ["403 forbidden", "PERMISSION_DENIED", "Terms of Service refusal"])
async def test_permission_refusal_is_not_a_usage_limit(fake_agy, tmp_path, response):
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "ARGV_FILE": str(tmp_path / "argv"), "RESPONSE": response, "EXIT_CODE": "1"},
        command=str(fake_agy),
    )
    await process.submit("test")
    await process.wait()
    assert process.auth_failure
    assert process.limit_hit_at is None
    assert process.returncode == 1


@pytest.mark.asyncio
async def test_rate_limit_event_has_no_secret_output(fake_agy, tmp_path):
    process = GeminiProcess(
        cwd=tmp_path,
        env={
            **os.environ,
            "ARGV_FILE": str(tmp_path / "argv"),
            "RESPONSE": "429 secret-value",
            "EXIT_CODE": "1",
        },
        command=str(fake_agy),
    )
    await process.submit("test")
    await process.wait()
    event = GeminiAdapter().read_coordinator_event(process)
    assert event.limit.hit_at is not None
    assert "429" in event.limit.text
    assert "secret-value" not in event.limit.text
    assert process.returncode is None


@pytest.mark.asyncio
async def test_stop_cleans_up_running_process(fake_agy, tmp_path):
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "ARGV_FILE": str(tmp_path / "argv"), "HANG": "1"},
        command=str(fake_agy),
    )
    await process.submit("test")
    await process.stop(grace=1)
    assert not process.running
    assert process._proc is not None
    assert process._proc.returncode is not None


@pytest.mark.asyncio
async def test_resume_uses_reported_conversation_id(fake_agy, tmp_path, monkeypatch):
    import asyncio
    import json

    from flyte_agent_factory import _gemini, _state_bucket

    argv_file = tmp_path / "argv.json"
    original = GeminiProcess

    def factory(**kwargs):
        kwargs.update(command=str(fake_agy), pending_file=tmp_path / "pending")
        kwargs["env"]["ARGV_FILE"] = str(argv_file)
        return original(**kwargs)

    monkeypatch.setattr(_gemini, "GeminiProcess", factory)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    adapter = GeminiAdapter(
        (store, "account-a", lambda: b"secret", lambda _: None), containment_proof=lambda process: True
    )
    process = await adapter.start(
        candidates=[], timeline=None, model="", effort="", grant_env={}, stop=asyncio.Event()
    )
    await adapter.send(process, "first")
    await adapter._tasks[process]
    await adapter.resume(process, "second")
    await adapter._tasks[process]
    assert json.loads(argv_file.read_text())[-2:] == ["--conversation", "test-id"]
    await adapter.stop(process)


@pytest.mark.asyncio
async def test_successful_response_mentioning_429_is_not_a_refusal(fake_agy, tmp_path):
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "ARGV_FILE": str(tmp_path / "argv"), "RESPONSE": "HTTP 429 is a rate limit."},
        command=str(fake_agy),
    )
    await process.submit("explain HTTP errors")
    await process.wait()
    assert process.limit_hit_at is None
    assert process.returncode is None


@pytest.mark.asyncio
async def test_adapter_filters_ambient_credentials(monkeypatch, tmp_path, fake_agy):
    import asyncio

    monkeypatch.setenv("GEMINI_API_KEY", "ambient")
    monkeypatch.setenv("PATH", str(tmp_path / "hostile"))
    monkeypatch.setenv("UNKNOWN_SECRET", "ambient")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "ambient")
    monkeypatch.setenv("AGY_ADC_AUTH", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient")
    for name in (
        "SSH_AUTH_SOCK",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR",
        "CLOUDSDK_CONFIG",
        "GNOME_KEYRING_CONTROL",
    ):
        monkeypatch.setenv(name, "outside-home")
    monkeypatch.setenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", "0")
    from flyte_agent_factory import _state_bucket

    monkeypatch.chdir(tmp_path)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    adapter = GeminiAdapter(
        (store, "account-a", lambda: b"secret", lambda _: None), containment_proof=lambda process: True
    )
    process = await adapter.start(
        candidates=[],
        timeline=None,
        model="",
        effort="",
        grant_env={"GEMINI_API_KEY": "grant"},
        stop=asyncio.Event(),
    )
    assert process.command == "/opt/antigravity/agy"
    assert "hostile" not in process.env["PATH"]
    assert "UNKNOWN_SECRET" not in process.env
    assert "GEMINI_API_KEY" not in process.env
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in process.env
    assert "AGY_ADC_AUTH" not in process.env
    assert "ANTHROPIC_API_KEY" not in process.env
    assert process.env["HOME"] != str(tmp_path)
    assert process.env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    for name in (
        "SSH_AUTH_SOCK",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR",
        "CLOUDSDK_CONFIG",
        "GNOME_KEYRING_CONTROL",
    ):
        assert name not in process.env
    process.command = str(fake_agy)
    process.env["ARGV_FILE"] = str(tmp_path / "argv")
    assert await adapter.send(process, "test")
    await adapter._tasks[process]
    assert process.last_message.strip() == "done"
    await adapter.stop(process)


@pytest.mark.asyncio
async def test_json_error_is_semantic_failure(tmp_path):
    cli = tmp_path / "agy"
    cli.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' \'{"event":"result","result":{"status":"ERROR","error":{"message":"bad request"},'
        '"response":"429 discussion"}}\'\n'
    )
    cli.chmod(0o755)
    process = GeminiProcess(cwd=tmp_path, env=dict(os.environ), command=str(cli))
    await process.submit("test")
    assert await process.wait() == 1
    assert process.limit_hit_at is None


@pytest.mark.asyncio
async def test_cancelled_wait_does_not_cancel_reader(fake_agy, tmp_path):
    import asyncio

    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "ARGV_FILE": str(tmp_path / "argv"), "HANG": "1"},
        command=str(fake_agy),
    )
    await process.submit("test")
    waiter = asyncio.create_task(process.wait())
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await process.stop(grace=1)
    assert process._proc is not None
    assert process._proc.returncode is not None


@pytest.mark.asyncio
async def test_stop_waits_for_spawn(fake_agy, tmp_path, monkeypatch):
    import asyncio

    from flyte_agent_factory import _unprivileged

    started = asyncio.Event()
    release = asyncio.Event()
    spawn = _unprivileged.spawn

    async def delayed_spawn(*args, **kwargs):
        started.set()
        await release.wait()
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(_unprivileged, "spawn", delayed_spawn)
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "ARGV_FILE": str(tmp_path / "argv"), "HANG": "1"},
        command=str(fake_agy),
    )
    submit = asyncio.create_task(process.submit("test"))
    await started.wait()
    stop = asyncio.create_task(process.stop(grace=1))
    release.set()
    await submit
    await stop
    assert process._proc is not None
    assert process._proc.returncode is not None
    assert not process.running


@pytest.mark.asyncio
async def test_limit_clears_after_success(tmp_path):
    cli = tmp_path / "agy"
    cli.write_text('#!/bin/sh\ncat "$RESULT_FILE"\n')
    cli.chmod(0o755)
    result = tmp_path / "result"
    result.write_text(
        '{"event":"result","result":{"status":"ERROR","error":{"code":429,"message":"resource exhausted"}}}'
    )
    process = GeminiProcess(cwd=tmp_path, env={**os.environ, "RESULT_FILE": str(result)}, command=str(cli))
    await process.submit("first")
    await process.wait()
    first_limit = process.limit_hit_at
    assert first_limit is not None
    result.write_text('{"event":"result","result":{"status":"SUCCESS","response":"done"}}')
    await process.submit("second")
    await process.wait()
    assert process.limit_hit_at is None
    assert process.limit_text == ""


@pytest.mark.asyncio
async def test_queue_is_durable_and_delivers_in_order(fake_agy, tmp_path):
    import asyncio
    import json

    journal = tmp_path / "pending.json"
    log = tmp_path / "prompts"
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "ARGV_FILE": str(tmp_path / "argv"), "PROMPTS": str(log)},
        command=str(fake_agy),
        pending_file=journal,
    )
    await asyncio.gather(*(process.submit(text) for text in ("first", "second", "third")))
    await process.wait()
    assert log.read_text().splitlines() == ["first", "second", "third"]
    assert json.loads(journal.read_text()) == []


@pytest.mark.asyncio
async def test_interrupted_queue_restores_and_transfers(fake_agy, tmp_path):
    import json
    from types import SimpleNamespace

    journal = tmp_path / "pending.json"
    env = {**os.environ, "ARGV_FILE": str(tmp_path / "argv"), "HANG": "1"}
    process = GeminiProcess(cwd=tmp_path, env=env, command=str(fake_agy), pending_file=journal)
    await process.submit("first")
    await process.submit("second")
    await process.stop(grace=0.1)
    assert json.loads(journal.read_text()) == ["first", "second"]
    saved = []
    session = SimpleNamespace(current=process, pending=[])
    session._save = lambda: saved.append(list(session.pending))
    await GeminiAdapter().preserve_interrupted(session, "first")
    assert saved == [["first", "second"]]
    assert json.loads(journal.read_text()) == []
    restored = GeminiProcess(cwd=tmp_path, env=env, command=str(fake_agy), pending_file=journal)
    assert restored._queued == []


@pytest.mark.asyncio
async def test_failed_turn_stays_journaled_and_is_not_replayed_on_restart(fake_agy, tmp_path):
    """A failed turn may have run tools: restart keeps it for the operator and never replays it."""
    import asyncio
    import json

    journal = tmp_path / "queue.json"
    argv = tmp_path / "argv"
    log = tmp_path / "prompts"
    env = {**os.environ, "ARGV_FILE": str(argv), "PROMPTS": str(log), "EXIT_CODE": "1"}
    process = GeminiProcess(cwd=tmp_path, env=env, command=str(fake_agy), pending_file=journal)
    await process.submit("recover me")
    assert await process.wait() == 1
    assert json.loads(journal.read_text()) == ["recover me"]
    env["EXIT_CODE"] = "0"
    restored = GeminiProcess(cwd=tmp_path, env=env, command=str(fake_agy), pending_file=journal)
    await asyncio.sleep(0.2)
    assert restored._flush is None and not restored.running
    assert not await restored.submit("new work")
    assert not await restored.start_accepted()
    assert log.read_text().splitlines() == ["recover me"]
    assert json.loads(journal.read_text()) == ["recover me"]


@pytest.mark.asyncio
async def test_cancelled_submit_during_spawn_preserves_queue(fake_agy, tmp_path, monkeypatch):
    import asyncio
    import json

    from flyte_agent_factory import _unprivileged

    started = asyncio.Event()
    release = asyncio.Event()
    spawn = _unprivileged.spawn

    async def delayed_spawn(*args, **kwargs):
        started.set()
        await release.wait()
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(_unprivileged, "spawn", delayed_spawn)
    journal = tmp_path / "queue.json"
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "ARGV_FILE": str(tmp_path / "argv"), "HANG": "1"},
        command=str(fake_agy),
        pending_file=journal,
    )
    task = asyncio.create_task(process.submit("preserve"))
    await started.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert process._proc is not None
    assert process._proc.returncode is not None
    assert json.loads(journal.read_text()) == ["preserve"]


def test_adapter_returns_shared_coordinator_event():
    from flyte_agent_factory import _coordinator_events

    process = GeminiProcess(cwd=Path.cwd(), env={})
    process.limit_hit_at = 12.0
    process.limit_seen_wall = 42.0
    process.limit_text = "limited"
    process.usage = {"input_tokens": 3.0}
    event = GeminiAdapter().read_coordinator_event(process)
    assert isinstance(event, _coordinator_events.CoordinatorEvent)
    assert isinstance(event.limit, _coordinator_events.UsageLimitSnapshot)
    assert event.limit.usage == {"input_tokens": 3.0}
    process.usage["input_tokens"] = 9.0
    assert event.limit.usage == {"input_tokens": 3.0}


@pytest.mark.asyncio
async def test_author_session_preserves_interrupted_queue(fake_agy, tmp_path):
    from flyte_agent_factory._author_session import AuthorSession
    from flyte_agent_factory._engine import ClaudeAdapter

    journal = tmp_path / "gemini.json"
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "ARGV_FILE": str(tmp_path / "argv"), "HANG": "1"},
        command=str(fake_agy),
        pending_file=journal,
    )
    adapter = GeminiAdapter()
    session = AuthorSession(process, tmp_path / "author.json", adapter=ClaudeAdapter())
    await session.submit("first")
    await session.submit("second")
    await session.stop(grace=0.1)
    session.pending.append("later")
    await adapter.preserve_interrupted(session, "first")
    restored = AuthorSession(process, tmp_path / "author.json", adapter=adapter)
    assert restored.pending == ["first", "second", "later"]
    assert process._queued == []


@pytest.mark.asyncio
async def test_runtime_refusal_stops_immediately_and_retains_queue(tmp_path):
    import asyncio
    import json

    from flyte_agent_factory import _account_safety, _gemini_runtime, _state_bucket

    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, time\n"
        "from pathlib import Path\n"
        "with open(os.environ['PROMPTS'], 'a') as f: f.write('spawn\\n')\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'ERROR', "
        "'error': {'code': 403, 'message': 'private diagnostic'}}}), flush=True)\n"
        "time.sleep(60)\n"
    )
    cli.chmod(0o755)
    journal = tmp_path / "pending.json"
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    processes = []

    def factory(home, report):
        process = GeminiProcess(
            cwd=tmp_path,
            env={**os.environ, "PROMPTS": str(tmp_path / "spawns")},
            command=str(cli),
            pending_file=journal,
            report=report,
        )
        processes.append(process)
        return process

    runtime = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        lambda _: None,
        factory,
        lambda process: not cast(GeminiProcess, process).running,
        containment_proof=lambda process: True,
    )
    assert runtime is not None
    turn = asyncio.create_task(runtime.turn("first"))
    while not processes[0].running:
        await asyncio.sleep(0)
    await processes[0].submit("pending")
    assert await asyncio.wait_for(turn, 5) == _gemini_runtime.Outcome.DISABLED
    assert await runtime.turn("later") == _gemini_runtime.Outcome.DISABLED
    assert (tmp_path / "spawns").read_text().splitlines() == ["spawn"]
    assert json.loads(journal.read_text()) == ["first", "pending"]
    assert not _account_safety.admit(store, "account-a")
    await runtime.close()
    assert (
        _gemini_runtime.open_session(
            store,
            "account-a",
            lambda: b"secret",
            lambda _: None,
            factory,
            lambda process: not cast(GeminiProcess, process).running,
            containment_proof=lambda process: True,
        )
        is None
    )
    assert len(processes) == 1


@pytest.mark.asyncio
async def test_report_mode_does_not_replay_restored_queue(fake_agy, tmp_path):
    import asyncio
    import json

    journal = tmp_path / "pending.json"
    journal.write_text(json.dumps(["interrupted"]))
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "ARGV_FILE": str(tmp_path / "argv")},
        command=str(fake_agy),
        pending_file=journal,
        report=lambda *_: None,
    )
    await asyncio.sleep(0.05)
    assert not await process.submit("new")
    assert not (tmp_path / "argv").exists()
    assert json.loads(journal.read_text()) == ["interrupted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("response", ["403 forbidden", "429 rate limit", "PERMISSION_DENIED"])
async def test_report_mode_ignores_success_text(fake_agy, tmp_path, response):
    reports = []
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "ARGV_FILE": str(tmp_path / "argv"), "RESPONSE": response},
        command=str(fake_agy),
        report=lambda *args: reports.append(args),
    )
    await process.submit("explain")
    assert await process.wait() == 0
    assert reports == []


@pytest.mark.asyncio
async def test_runtime_cancellation_stops_process_and_preserves_queue(fake_agy, tmp_path):
    import asyncio
    import json

    from flyte_agent_factory import _account_lease, _gemini_runtime, _state_bucket

    journal = tmp_path / "pending.json"
    processes = []

    def factory(home, report):
        process = GeminiProcess(
            cwd=tmp_path,
            env={**os.environ, "ARGV_FILE": str(tmp_path / "argv"), "HANG": "1"},
            command=str(fake_agy),
            pending_file=journal,
            report=report,
        )
        processes.append(process)
        return process

    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    runtime = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        lambda _: None,
        factory,
        lambda process: not cast(GeminiProcess, process).running,
        containment_proof=lambda process: True,
    )
    assert runtime is not None
    turn = asyncio.create_task(runtime.turn("interrupted"))
    while not processes[0].running:
        await asyncio.sleep(0)
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    await runtime.close()
    assert not bool(processes[0].running)
    assert json.loads(journal.read_text()) == ["interrupted"]
    assert _account_lease.acquire(store, "account-a") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ['{"code":429,"message":"private"}', '{"status":"RESOURCE_EXHAUSTED"}'])
async def test_runtime_reports_structured_rate_limit(tmp_path, error):
    from flyte_agent_factory import _account_safety, _gemini_runtime, _state_bucket

    cli = tmp_path / "agy"
    cli.write_text(
        '#!/bin/sh\nprintf \'%s\\n\' \'{"event":"result","result":{"status":"ERROR",'
        f'"error":{error}}}}}\'\n'
    )
    cli.chmod(0o755)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    runtime = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        lambda _: None,
        lambda home, report: GeminiProcess(
            cwd=tmp_path,
            env=dict(os.environ),
            command=str(cli),
            pending_file=tmp_path / "pending",
            report=report,
        ),
        lambda process: not cast(GeminiProcess, process).running,
        containment_proof=lambda process: True,
    )
    assert runtime is not None
    assert await runtime.turn("first") == _gemini_runtime.Outcome.RATE_LIMITED
    assert _account_safety.admit(store, "account-a")
    assert _account_safety.rate_limited(store, "account-a")
    await runtime.close()


@pytest.mark.asyncio
async def test_report_failure_stops_and_reaps_process(tmp_path):
    import asyncio
    import json

    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import time\n"
        'print(\'{"event":"result","result":{"status":"ERROR",\'\n'
        '      \'"error":{"code":403,"message":"private"}}}\', flush=True)\n'
        "time.sleep(60)\n"
    )
    cli.chmod(0o755)
    journal = tmp_path / "pending"

    def report(status, diagnostic):
        raise OSError("store unavailable")

    process = GeminiProcess(
        cwd=tmp_path, env=dict(os.environ), command=str(cli), pending_file=journal, report=report
    )
    await process.submit("first")
    with pytest.raises(OSError, match="store unavailable"):
        await asyncio.wait_for(process.wait(), 5)
    assert process._proc is not None
    assert process._proc.returncode is not None
    assert json.loads(journal.read_text()) == ["first"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        "PERMISSION_DENIED",
        "Account disabled for violation of\nTerms of Service: private diagnostic",
        {"code": 403, "message": "private diagnostic"},
    ],
)
async def test_runtime_refusal_formats_stop_before_queued_work(tmp_path, error):
    import asyncio
    import json

    from flyte_agent_factory import _account_safety, _gemini_runtime, _state_bucket

    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import os, time\n"
        "from pathlib import Path\n"
        "Path(os.environ['STARTED']).write_text('started')\n"
        "while not Path(os.environ['RELEASE']).exists(): time.sleep(0.01)\n"
        "print(os.environ['EVENT'], flush=True)\n"
        "time.sleep(60)\n"
    )
    cli.chmod(0o755)
    journal = tmp_path / "pending"
    processes = []
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))

    def factory(home, report):
        process = GeminiProcess(
            cwd=tmp_path,
            env={
                **os.environ,
                "STARTED": str(tmp_path / "started"),
                "RELEASE": str(tmp_path / "release"),
                "EVENT": json.dumps({"event": "result", "result": {"status": "ERROR", "error": error}}),
            },
            command=str(cli),
            pending_file=journal,
            report=report,
        )
        processes.append(process)
        return process

    runtime = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        lambda _: None,
        factory,
        lambda process: not cast(GeminiProcess, process).running,
        containment_proof=lambda process: True,
    )
    assert runtime is not None
    turn = asyncio.create_task(runtime.turn("first"))
    while not (tmp_path / "started").exists():
        await asyncio.sleep(0.01)
    assert await processes[0].submit("queued")
    (tmp_path / "release").touch()
    assert await asyncio.wait_for(turn, 5) == _gemini_runtime.Outcome.DISABLED
    assert not _account_safety.admit(store, "account-a")
    assert processes[0]._proc is not None
    assert processes[0]._proc.returncode is not None
    assert json.loads(journal.read_text()) == ["first", "queued"]
    await runtime.close()


@pytest.mark.asyncio
async def test_value_error_from_report_propagates_and_reaps(tmp_path):
    import asyncio

    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\nimport time\n"
        'print(\'{"event":"result","result":{"status":"ERROR","error":"403 private"}}\', flush=True)\n'
        "time.sleep(60)\n"
    )
    cli.chmod(0o755)

    def report(status, diagnostic):
        raise ValueError("storage failure")

    process = GeminiProcess(cwd=tmp_path, env=dict(os.environ), command=str(cli), report=report)
    await process.submit("first")
    with pytest.raises(ValueError, match="storage failure"):
        await asyncio.wait_for(process.wait(), 5)
    assert process._proc is not None
    assert process._proc.returncode is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["not json private diagnostic", '{"event":"result","result":null}'])
async def test_malformed_response_fails_without_reporting_or_logging(tmp_path, caplog, output):
    cli = tmp_path / "agy"
    cli.write_text("#!/bin/sh\nprintf '%s\\n' \"$OUTPUT\"\n")
    cli.chmod(0o755)
    reports = []
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "OUTPUT": output},
        command=str(cli),
        report=lambda *args: reports.append(args),
    )
    await process.submit("first")
    assert await process.wait() == 1
    assert process._proc is not None
    assert process._proc.returncode is not None
    assert reports == []
    assert "private diagnostic" not in caplog.text


def test_process_termination_checks_process_group(monkeypatch, tmp_path):
    from unittest.mock import Mock

    process = GeminiProcess(cwd=tmp_path, env={}, report=lambda *_: None)
    process._proc = Mock(pid=12345, returncode=0)
    process._process_groups.add(12345)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: None)
    assert not process.terminated()

    def missing(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", missing)
    assert process.terminated()


@pytest.mark.asyncio
async def test_adapter_routes_turns_through_owned_session(fake_agy, tmp_path, monkeypatch):
    import asyncio

    from flyte_agent_factory import _gemini, _state_bucket

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("flyte_agent_factory._session_config.STATE_ROOT", tmp_path)
    original = _gemini.GeminiProcess
    log = tmp_path / "prompts"

    def factory(**kwargs):
        kwargs["command"] = str(fake_agy)
        kwargs["env"].update(ARGV_FILE=str(tmp_path / "argv"), PROMPTS=str(log))
        return original(**kwargs)

    monkeypatch.setattr(_gemini, "GeminiProcess", factory)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    adapter = GeminiAdapter(
        (store, "account-a", lambda: b"secret", lambda _: None), containment_proof=lambda process: True
    )
    process = await adapter.start(
        candidates=[], timeline=None, model="", effort="", grant_env={}, stop=asyncio.Event()
    )
    assert await adapter.send(process, "first", label="one")
    assert await adapter.resume(process, "second", label="two")
    await adapter._tasks[process]
    assert log.read_text().splitlines() == ["first", "second"]
    await adapter.stop(process)


@pytest.mark.asyncio
async def test_adapter_requires_authority_before_start(monkeypatch):
    import asyncio

    def unexpected(*args, **kwargs):
        raise AssertionError("must not create a process")

    monkeypatch.setattr("flyte_agent_factory._gemini.GeminiProcess", unexpected)
    with pytest.raises(RuntimeError, match="authority"):
        await GeminiAdapter().start(
            candidates=[], timeline=None, model="", effort="", grant_env={}, stop=asyncio.Event()
        )


@pytest.mark.asyncio
async def test_adapter_admission_refusal_and_close(tmp_path, monkeypatch):
    import asyncio

    from flyte_agent_factory import _account_safety, _state_bucket

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("flyte_agent_factory._session_config.STATE_ROOT", tmp_path)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    reads: list[bool] = []
    writes: list[bytes] = []

    def read_secret():
        reads.append(True)
        return b"secret"

    # A queued owner alert; the unqueued case is test_startup_refusal_without_queued_alert_fails_closed.
    adapter = GeminiAdapter(
        (store, "account-a", read_secret, writes.append),
        containment_proof=lambda process: True,
        notify_owner=lambda text, timeout: "alert-id",
    )

    stop = asyncio.Event()

    async def start():
        return await adapter.start(candidates=[], timeline=None, model="", effort="", grant_env={}, stop=stop)

    process = await start()
    assert reads == [True]
    with pytest.raises(RuntimeError, match="admission"):
        await start()
    assert reads == [True]
    _account_safety.observe(store, "account-a", status=403, diagnostic="refused")
    assert not await adapter.send(process, "blocked")
    assert not await adapter.resume(process, "blocked")
    assert process._proc is None
    await adapter.stop(process)
    assert writes == [b"secret"]
    with pytest.raises(RuntimeError, match="admission"):
        await start()
    assert reads == [True]


@pytest.mark.asyncio
async def test_adapter_filters_granted_alternate_credentials(tmp_path, monkeypatch):
    import asyncio

    from flyte_agent_factory import _state_bucket

    monkeypatch.chdir(tmp_path)
    names = (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "AGY_ADC_AUTH",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
        "GOOGLE_GHA_CREDS_PATH",
    )
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    adapter = GeminiAdapter(
        (store, "account-a", lambda: b"secret", lambda _: None), containment_proof=lambda process: True
    )
    process = await adapter.start(
        candidates=[],
        timeline=None,
        model="",
        effort="",
        grant_env={**dict.fromkeys(names, "alternate"), "ANTHROPIC_API_KEY": "alternate", "KEEP": "yes"},
        stop=asyncio.Event(),
    )
    assert all(name not in process.env for name in names)
    assert "ANTHROPIC_API_KEY" not in process.env
    assert process.env["KEEP"] == "yes"
    await adapter.stop(process)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["stderr", "legacy"])
@pytest.mark.parametrize(
    "diagnostic,limited",
    [
        ("403 private diagnostic", False),
        ("PERMISSION_DENIED private diagnostic", False),
        ("Account disabled for violation of Terms of Service private diagnostic", False),
        ("429 private diagnostic", True),
    ],
)
async def test_runtime_reports_final_diagnostics(tmp_path, caplog, source, diagnostic, limited):
    import json

    from flyte_agent_factory import _account_safety, _gemini_runtime, _state_bucket

    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\nimport json, os, sys\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', "
        "'response': os.environ.get('RESPONSE', 'ok')}}))\n"
        "print(os.environ.get('DIAGNOSTIC', ''), file=sys.stderr)\nsys.exit(1)\n"
    )
    cli.chmod(0o755)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    runtime = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        lambda _: None,
        lambda home, report: GeminiProcess(
            cwd=tmp_path,
            env={
                **os.environ,
                "RESPONSE": diagnostic if source == "legacy" else "ok",
                "DIAGNOSTIC": diagnostic if source == "stderr" else "",
            },
            command=str(cli),
            pending_file=tmp_path / "pending",
            report=report,
        ),
        lambda process: not cast(GeminiProcess, process).running,
        containment_proof=lambda process: True,
    )
    assert runtime is not None
    assert await runtime.turn("first") == (
        _gemini_runtime.Outcome.RATE_LIMITED if limited else _gemini_runtime.Outcome.DISABLED
    )
    assert _account_safety.rate_limited(store, "account-a") == limited
    assert _account_safety.admit(store, "account-a") == limited
    assert "private diagnostic" not in caplog.text
    assert json.loads((tmp_path / "pending").read_text()) == ["first"]
    await runtime.close()


@pytest.mark.asyncio
async def test_stop_cleans_group_after_reader_finished(tmp_path, monkeypatch):
    import asyncio
    import signal
    from unittest.mock import Mock

    process = GeminiProcess(cwd=tmp_path, env={})
    process._proc = Mock(pid=12345, returncode=0)
    process._process_groups.add(12345)
    handle, other = os.pipe()
    os.close(other)
    process._group_handles[12345] = handle
    process._turn = asyncio.create_task(asyncio.sleep(0))
    await process._turn
    signals = []

    def killpg(pid, sig):
        signals.append((pid, sig))
        if sig == 0:
            raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda fd, sig, info, flags: signals.append((fd, sig)))
    await process.stop(grace=0.01)
    assert (handle, signal.SIGTERM) in signals


@pytest.mark.asyncio
@pytest.mark.parametrize("diagnostic", ["429 rate limit"])
async def test_success_stderr_does_not_mark_refusal(tmp_path, diagnostic):
    cli = tmp_path / "agy"
    cli.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' \'{"event":"result","result":{"status":"SUCCESS"}}\'\n'
        "printf '%s\\n' \"$DIAGNOSTIC\" >&2\n"
    )
    cli.chmod(0o755)
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "DIAGNOSTIC": diagnostic},
        command=str(cli),
        pending_file=tmp_path / "pending",
    )
    await process.submit("first")
    assert await process.wait() == 0
    assert process.auth_failure == ""
    assert process.limit_hit_at is None
    assert process.returncode is None


@pytest.mark.asyncio
async def test_stop_never_signals_stale_process_group(monkeypatch, tmp_path):
    from unittest.mock import Mock

    process = GeminiProcess(cwd=tmp_path, env={})
    process._proc = Mock(pid=12345, returncode=0)
    process._process_groups.add(12345)
    signals = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    await process.stop(grace=0)
    assert all(sig == 0 for _, sig in signals)
    assert not process.terminated()


@pytest.mark.asyncio
async def test_stop_signals_live_descendant(tmp_path):
    import asyncio

    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import os, signal, time\n"
        "from pathlib import Path\n"
        "if os.fork() == 0:\n"
        "    def stop(*args):\n"
        "        Path(os.environ['STOPPED']).touch()\n"
        "        os._exit(0)\n"
        "    signal.signal(signal.SIGTERM, stop)\n"
        "    Path(os.environ['READY']).touch()\n"
        "    while True: time.sleep(1)\n"
        "while True: time.sleep(1)\n"
    )
    cli.chmod(0o755)
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "READY": str(tmp_path / "ready"), "STOPPED": str(tmp_path / "stopped")},
        command=str(cli),
        pending_file=tmp_path / "pending",
    )
    await process.submit("first")
    async with asyncio.timeout(5):
        while not (tmp_path / "ready").exists():
            await asyncio.sleep(0.01)
    await process.stop(grace=0.2)
    assert (tmp_path / "stopped").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("diagnostic", ["429 rate limit"])
async def test_runtime_success_stderr_keeps_account_available(tmp_path, diagnostic):
    from flyte_agent_factory import _account_safety, _gemini_runtime, _state_bucket

    cli = tmp_path / "agy"
    cli.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' \'{"event":"result","result":{"status":"SUCCESS"}}\'\n'
        "printf '%s\\n' \"$DIAGNOSTIC\" >&2\n"
    )
    cli.chmod(0o755)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    runtime = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        lambda _: None,
        lambda home, report: GeminiProcess(
            cwd=tmp_path,
            env={**os.environ, "DIAGNOSTIC": diagnostic},
            command=str(cli),
            pending_file=tmp_path / "pending",
            report=report,
        ),
        lambda process: cast(GeminiProcess, process).terminated(),
        containment_proof=lambda process: True,
    )
    assert runtime is not None
    assert await runtime.turn("first") == _gemini_runtime.Outcome.OK
    assert _account_safety.admit(store, "account-a")
    assert not _account_safety.rate_limited(store, "account-a")
    await runtime.close()


@pytest.mark.asyncio
async def test_unsupported_group_signal_leaves_termination_unconfirmed(fake_agy, tmp_path, monkeypatch):
    import signal

    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "ARGV_FILE": str(tmp_path / "argv"), "HANG": "1"},
        command=str(fake_agy),
        pending_file=tmp_path / "pending",
    )
    await process.submit("first")
    original = signal.pidfd_send_signal

    def unsupported(*args):
        raise OSError("unsupported")

    monkeypatch.setattr(signal, "pidfd_send_signal", unsupported)
    await process.stop(grace=0)
    assert not process.terminated()
    assert process._proc is not None and process._proc.returncode is None
    monkeypatch.setattr(signal, "pidfd_send_signal", original)
    await process.stop(grace=0.1)


@pytest.mark.asyncio
async def test_unidentified_group_retains_account_lease(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from flyte_agent_factory import _account_lease, _gemini_runtime, _state_bucket

    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    process = GeminiProcess(cwd=tmp_path, env={}, report=lambda *_: None)
    process._proc = Mock(pid=12345, returncode=0)
    process._process_groups.add(12345)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: None)
    runtime = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        lambda _: None,
        lambda home, report: process,
        lambda process: True,
        containment_proof=lambda process: True,
    )
    assert runtime is not None

    async def stop():
        await GeminiProcess.stop(process, grace=0)

    monkeypatch.setattr(process, "stop", stop)
    with pytest.raises(RuntimeError):
        await runtime.close()
    assert _account_lease.acquire(store, "account-a") is None


@pytest.mark.asyncio
async def test_detached_descendant_without_containment_proof_keeps_lease(tmp_path):
    import signal

    from flyte_agent_factory import _account_lease, _gemini_runtime, _state_bucket

    cli = tmp_path / "agy"
    pid_file = tmp_path / "child.pid"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "start_new_session=True, stdin=subprocess.DEVNULL, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "open(os.environ['CHILD_PID'], 'w').write(str(child.pid))\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS'}}), flush=True)\n"
    )
    cli.chmod(0o755)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    writes: list[bytes] = []
    processes = []

    def factory(home, report):
        process = GeminiProcess(
            cwd=tmp_path,
            env={**os.environ, "CHILD_PID": str(pid_file)},
            command=str(cli),
            pending_file=tmp_path / "pending",
            report=report,
        )
        processes.append(process)
        return process

    runtime = _gemini_runtime.open_session(
        store, "account-a", lambda: b"secret", writes.append, factory, lambda process: True
    )
    assert runtime is not None
    try:
        assert await runtime.turn("hello") == _gemini_runtime.Outcome.OK
        assert processes[0].terminated()
        child_pid = int(pid_file.read_text())
        # The subreaper shim killed the escaped descendant, but nobody asked for its proof.
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)
        with pytest.raises(RuntimeError, match="termination"):
            await runtime.close()
        assert writes == []
        assert _account_lease.acquire(store, "account-a") is None
    finally:
        if pid_file.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unsupported", "pidfd"])
async def test_handshake_fails_closed_before_cli(tmp_path, monkeypatch, failure):
    import signal

    cli = tmp_path / "agy"
    cli.write_text(f"#!/bin/sh\ntouch {tmp_path / 'started'}\n")
    cli.chmod(0o755)
    if failure == "unsupported":

        def unsupported(*args):
            raise OSError("unsupported")

        monkeypatch.setattr(signal, "pidfd_send_signal", unsupported)
    else:

        def unavailable(*args):
            raise OSError("unavailable")

        from flyte_agent_factory import _unprivileged

        spawn = _unprivileged.spawn

        async def spawn_then_disable_pidfd(*args, **kwargs):
            proc = await spawn(*args, **kwargs)
            monkeypatch.setattr(os, "pidfd_open", unavailable)
            return proc

        monkeypatch.setattr(_unprivileged, "spawn", spawn_then_disable_pidfd)
    process = GeminiProcess(
        cwd=tmp_path, env=dict(os.environ), command=str(cli), pending_file=tmp_path / "pending"
    )
    with pytest.raises(RuntimeError, match="pidfd"):
        await process.submit("first")
    assert not (tmp_path / "started").exists()
    assert process._proc is not None and process._proc.returncode is not None
    assert not process._group_handles


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_stalled_handshake_is_cleaned_up(tmp_path, monkeypatch, cancel):
    import asyncio

    from flyte_agent_factory import _gemini, _unprivileged

    original = _unprivileged.spawn
    pidfd_open = os.pidfd_open
    handles = []

    def track_pidfd(pid):
        handle = pidfd_open(pid)
        handles.append(handle)
        return handle

    async def stalled(*args, **kwargs):
        command = list(args)
        command[command.index("-c") + 1] = "import time; time.sleep(60)"
        proc = await original(*command, **kwargs)
        monkeypatch.setattr(os, "pidfd_open", track_pidfd)
        return proc

    monkeypatch.setattr(_unprivileged, "spawn", stalled)
    monkeypatch.setattr(_gemini, "_HANDSHAKE_TIMEOUT", 0.1, raising=False)
    process = GeminiProcess(cwd=tmp_path, env=dict(os.environ), pending_file=tmp_path / "pending")
    task = asyncio.create_task(process.submit("first"))
    async with asyncio.timeout(5):
        while process._proc is None:
            await asyncio.sleep(0.001)
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
            await task
    assert process._proc.returncode is not None
    assert not process._group_handles
    assert len(handles) == 1
    with pytest.raises(OSError):
        os.fstat(handles[0])
    assert not process._queue_lock.locked()


@pytest.mark.asyncio
async def test_refusal_signals_child_before_safety_write(tmp_path, monkeypatch):
    import asyncio

    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\nimport time\n"
        'print(\'{"event":"result","result":{"status":"ERROR","error":{"code":403}}}\', flush=True)\n'
        "time.sleep(60)\n"
    )
    cli.chmod(0o755)
    calls = []
    process = GeminiProcess(
        cwd=tmp_path,
        env=dict(os.environ),
        command=str(cli),
        pending_file=tmp_path / "pending",
        report=lambda *_: calls.append("report"),
    )
    signal_group = process._signal_group

    def signal_first(pid, sig):
        calls.append("signal")
        return signal_group(pid, sig)

    monkeypatch.setattr(process, "_signal_group", signal_first)
    await process.submit("first")
    await asyncio.wait_for(process.wait(), 5)
    assert calls[:2] == ["signal", "report"]


@pytest.mark.asyncio
async def test_adapter_accepts_durably_and_serializes_turns(tmp_path):
    import asyncio
    import json

    from flyte_agent_factory import _gemini_runtime

    process = GeminiProcess(cwd=tmp_path, env={}, pending_file=tmp_path / "pending", report=lambda *_: None)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    class Session:
        admit_action = staticmethod(contextlib.asynccontextmanager(_admitted))
        lease_unconfirmed = staticmethod(lambda: False)

        def __init__(self):
            pass

        async def turn_accepted(self):
            calls.append(process._queued[0])
            started.set()
            await release.wait()
            async with process._queue_lock:
                process._queued.pop(0)
                process._save_pending()
            return _gemini_runtime.Outcome.OK

        async def close(self):
            release.set()

    adapter = GeminiAdapter()
    adapter._sessions[process] = cast(Any, Session())
    assert await asyncio.wait_for(adapter.send(process, "first"), 1)
    await started.wait()
    assert await asyncio.wait_for(adapter.resume(process, "second"), 1)
    assert json.loads((tmp_path / "pending").read_text()) == ["first", "second"]
    assert calls == ["first"]
    release.set()
    await adapter._tasks[process]
    assert calls == ["first", "second"]
    await adapter.stop(process)


@pytest.mark.asyncio
async def test_adapter_background_failure_is_visible_and_queue_retained(tmp_path):
    import asyncio

    process = GeminiProcess(cwd=tmp_path, env={}, pending_file=tmp_path / "pending", report=lambda *_: None)

    class Session:
        admit_action = staticmethod(contextlib.asynccontextmanager(_admitted))
        lease_unconfirmed = staticmethod(lambda: False)

        def __init__(self):
            pass

        async def turn_accepted(self):
            raise RuntimeError("failure")

        async def close(self):
            pass

    adapter = GeminiAdapter()
    adapter._sessions[process] = cast(Any, Session())
    assert await adapter.send(process, "first")
    with pytest.raises(RuntimeError, match="failure"):
        await asyncio.wait_for(adapter._tasks[process], 1)
    assert process.returncode == 1
    assert process._queued == ["first"]
    assert not await adapter.send(process, "later")
    with pytest.raises(RuntimeError, match="failure"):
        await adapter.stop(process)


@pytest.mark.asyncio
async def test_adapter_stop_joins_cancelled_turn_and_retains_journal(tmp_path):
    import asyncio

    from flyte_agent_factory import _gemini_runtime

    process = GeminiProcess(cwd=tmp_path, env={}, pending_file=tmp_path / "pending", report=lambda *_: None)
    started = asyncio.Event()
    stopped = asyncio.Event()

    class Session:
        admit_action = staticmethod(contextlib.asynccontextmanager(_admitted))
        lease_unconfirmed = staticmethod(lambda: False)

        def __init__(self):
            pass

        async def turn_accepted(self):
            started.set()
            await stopped.wait()
            return _gemini_runtime.Outcome.FAILED

        async def close(self):
            stopped.set()

    adapter = GeminiAdapter()
    adapter._sessions[process] = cast(Any, Session())
    await adapter.send(process, "first")
    await started.wait()
    await adapter.stop(process)
    assert adapter._tasks[process].done()
    assert process._queued == ["first"]
    assert not await adapter.send(process, "later")


@pytest.mark.asyncio
async def test_cancelled_adapter_stop_waits_for_session_cleanup(tmp_path):
    import asyncio

    from flyte_agent_factory import _gemini_runtime

    process = GeminiProcess(cwd=tmp_path, env={}, pending_file=tmp_path / "pending", report=lambda *_: None)
    started = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()

    class Session:
        admit_action = staticmethod(contextlib.asynccontextmanager(_admitted))
        lease_unconfirmed = staticmethod(lambda: False)

        def __init__(self):
            pass

        async def turn_accepted(self):
            started.set()
            await release.wait()
            return _gemini_runtime.Outcome.FAILED

        async def close(self):
            closing.set()
            await release.wait()

    adapter = GeminiAdapter()
    adapter._sessions[process] = cast(Any, Session())
    await adapter.send(process, "first")
    await started.wait()
    stop = asyncio.create_task(adapter.stop(process))
    await closing.wait()
    stop.cancel()
    await asyncio.sleep(0)
    assert not stop.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await stop
    assert adapter._tasks[process].done()
    assert process._queued == ["first"]


@pytest.mark.asyncio
async def test_accepted_start_serializes_stop(tmp_path, monkeypatch):
    import asyncio

    process = GeminiProcess(cwd=tmp_path, env={}, pending_file=tmp_path / "pending", report=lambda *_: None)
    process._queued.append("first")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def start():
        entered.set()
        await release.wait()

    monkeypatch.setattr(process, "_start_pending", start)
    starting = asyncio.create_task(process.start_accepted())
    await entered.wait()
    stopping = asyncio.create_task(process.stop(grace=0))
    await asyncio.sleep(0)
    assert not stopping.done()
    release.set()
    assert await starting
    await stopping
    assert process._stopping


@pytest.mark.asyncio
async def test_adapter_close_waits_for_runner_before_releasing_session(tmp_path):
    import asyncio
    from typing import Any, cast

    process = GeminiProcess(cwd=tmp_path, env={}, pending_file=tmp_path / "pending", report=lambda *_: None)
    entered = asyncio.Event()
    settled = asyncio.Event()
    release = asyncio.Event()

    class Session:
        admit_action = staticmethod(contextlib.asynccontextmanager(_admitted))
        lease_unconfirmed = staticmethod(lambda: False)

        async def turn_accepted(self):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                await release.wait()
                settled.set()

        async def close(self):
            assert settled.is_set()

    adapter = GeminiAdapter()
    adapter._sessions[process] = cast(Any, Session())
    assert await adapter.send(process, "first")
    await entered.wait()
    stopping = asyncio.create_task(adapter.stop(process))
    await asyncio.sleep(0)
    assert not stopping.done()
    release.set()
    await stopping


@pytest.mark.asyncio
async def test_adapter_journal_write_failure_blocks_further_sends(tmp_path, monkeypatch):
    process = GeminiProcess(cwd=tmp_path, env={}, pending_file=tmp_path / "pending", report=lambda *_: None)
    adapter = GeminiAdapter()

    class Session:
        admit_action = staticmethod(contextlib.asynccontextmanager(_admitted))
        lease_unconfirmed = staticmethod(lambda: False)

    adapter._sessions[process] = cast(Any, Session())

    def fail_after_write():
        (tmp_path / "pending").write_text('["first"]')
        raise OSError("journal sync failed")

    monkeypatch.setattr(process, "_save_pending", fail_after_write)
    with pytest.raises(OSError, match="journal sync failed"):
        await adapter.send(process, "first")
    assert not await adapter.send(process, "second")
    assert process._queued == ["first"]


@pytest.mark.asyncio
async def test_adapter_resume_retries_rate_limited_journal(tmp_path):
    from typing import Any, cast

    from flyte_agent_factory import _gemini_runtime

    process = GeminiProcess(cwd=tmp_path, env={}, pending_file=tmp_path / "pending", report=lambda *_: None)
    calls = []

    class Session:
        admit_action = staticmethod(contextlib.asynccontextmanager(_admitted))
        lease_unconfirmed = staticmethod(lambda: False)

        async def turn_accepted(self):
            calls.append(process._queued[0])
            if len(calls) == 1:
                return _gemini_runtime.Outcome.RATE_LIMITED
            async with process._queue_lock:
                process._queued.pop(0)
                process._save_pending()
            return _gemini_runtime.Outcome.OK

        async def close(self):
            pass

    adapter = GeminiAdapter()
    adapter._sessions[process] = cast(Any, Session())
    assert await adapter.send(process, "first")
    await adapter._tasks[process]
    assert not await adapter.send(process, "premature")
    assert await adapter.resume(process, "continue", label="resumed")
    await adapter._tasks[process]
    assert calls == ["first", "first", "continue"]
    await adapter.stop(process)


@pytest.mark.asyncio
async def test_handshake_ignores_python_startup_hooks(tmp_path, monkeypatch):
    hook = tmp_path / "sitecustomize.py"
    marker = tmp_path / "hook-ran"
    hook.write_text(f"open({str(marker)!r}, 'w').close()\n")
    monkeypatch.chdir(tmp_path)
    cli = tmp_path / "cli"
    cli.write_text(
        '#!/bin/sh\nprintf \'%s\\n\' \'{"event":"result","result":{"status":"SUCCESS","response":"done"}}\'\n'
    )
    cli.chmod(0o755)
    process = GeminiProcess(
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        command=str(cli),
        pending_file=tmp_path / "pending",
    )
    await process.submit("test")
    await process.wait()
    assert not marker.exists()


def test_gemini_environment_excludes_unknown_ambient_and_injection(tmp_path):
    from flyte_agent_factory import _gemini_credentials

    env = _gemini_credentials.process_env(
        {"PATH": "/untrusted", "PYTHONPATH": "/untrusted", "LD_PRELOAD": "evil", "MYSTERY_SECRET": "x"},
        tmp_path,
    )
    assert "MYSTERY_SECRET" not in env
    assert "PYTHONPATH" not in env
    assert "LD_PRELOAD" not in env
    assert "/untrusted" not in env["PATH"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status, message", [(403, "account disabled"), (401, "login was refused")])
async def test_startup_refusal_alerts_owner_without_starting(tmp_path, monkeypatch, status, message):
    import asyncio

    from flyte_agent_factory import _account_safety, _state_bucket

    monkeypatch.chdir(tmp_path)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    _account_safety.observe(store, "account-a", status=status, credential=b"secret")
    alerts = []

    def notify(text: str, timeout: float) -> str:
        alerts.append((text, timeout))
        return "alert-id"

    adapter = GeminiAdapter(
        (store, "account-a", lambda: b"secret", lambda value: None),
        containment_proof=lambda process: True,
        notify_owner=notify,
    )
    with pytest.raises(RuntimeError, match="admission"):
        await adapter.start(
            candidates=[], timeline=None, model="", effort="", grant_env={}, stop=asyncio.Event()
        )
    assert len(alerts) == 1
    assert message in alerts[0][0]
    assert alerts[0][1] == 86400


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("hang", [False, True])
@pytest.mark.parametrize(
    "diagnostic", ["403 forbidden", "Your account has been suspended", "Terms of Service refusal"]
)
async def test_runtime_stops_on_live_plain_403_after_success(tmp_path, stream, hang, diagnostic):
    import asyncio

    from flyte_agent_factory import _account_safety, _gemini_runtime, _state_bucket

    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys, time\n"
        'print(\'{"event":"result","result":{"status":"SUCCESS"}}\', flush=True)\n'
        f"os.write({1 if stream == 'stdout' else 2}, {diagnostic.encode()!r})\n"
        + ("time.sleep(30)\n" if hang else "")
    )
    cli.chmod(0o755)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    runtime = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        lambda _: None,
        lambda home, report: GeminiProcess(
            cwd=tmp_path,
            env=os.environ.copy(),
            command=str(cli),
            pending_file=tmp_path / "pending",
            report=report,
        ),
        lambda process: cast(GeminiProcess, process).terminated(),
        containment_proof=lambda process: True,
    )
    assert runtime is not None
    assert await asyncio.wait_for(runtime.turn("first"), 5) == _gemini_runtime.Outcome.DISABLED
    assert not _account_safety.admit(store, "account-a")
    assert not _account_safety.rate_limited(store, "account-a")
    await runtime.close()


def test_plain_refusal_signals_before_reporting(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import Mock

    events = []
    process = GeminiProcess(cwd=tmp_path, env={}, report=lambda status, text: events.append("report"))

    def signal_group(pid, sig):
        events.append("signal")
        return True

    monkeypatch.setattr(process, "_signal_group", signal_group)
    child = cast(asyncio.subprocess.Process, Mock(pid=123))
    process._report_plain_refusal(b"403 forbidden", child)
    assert events == ["signal", "report"]
    assert process.auth_failure


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [False, True])
async def test_live_pretty_json_distinguishes_refusal_from_model_content(tmp_path, success):
    import asyncio
    import json

    from flyte_agent_factory import _account_safety, _gemini_runtime, _state_bucket

    result = (
        {"status": "SUCCESS", "response": "403 PERMISSION_DENIED: account suspended"}
        if success
        else {"status": "ERROR", "error": {"code": 403, "message": "permission denied"}}
    )
    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import sys, time\n"
        f"sys.stdout.write({json.dumps(result, indent=2)!r}); sys.stdout.flush()\n"
        + ("" if success else "time.sleep(30)\n")
    )
    cli.chmod(0o755)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    runtime = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        lambda _: None,
        lambda home, report: GeminiProcess(
            cwd=tmp_path,
            env=os.environ.copy(),
            command=str(cli),
            pending_file=tmp_path / "pending",
            report=report,
        ),
        lambda process: cast(GeminiProcess, process).terminated(),
        containment_proof=lambda process: True,
    )
    assert runtime is not None
    try:
        outcome = await asyncio.wait_for(runtime.turn("first"), 5)
        assert outcome == (_gemini_runtime.Outcome.OK if success else _gemini_runtime.Outcome.DISABLED)
        assert _account_safety.admit(store, "account-a") is success
    finally:
        await runtime.close()


def test_stdout_parser_keeps_multiline_document_after_compact_event():
    from flyte_agent_factory._gemini import _parse_stdout, _result_of

    docs, stray = _parse_stdout(
        b'{"event":"init"}\n{\n  "status": "SUCCESS",\n  "response": "403 forbidden"\n}\n'
    )
    assert not stray
    result = _result_of(docs[-1])
    assert result is not None
    assert result["response"] == "403 forbidden"


def test_stdout_parser_does_not_treat_truncated_json_as_plain_text():
    from flyte_agent_factory._gemini import _parse_stdout

    docs, stray = _parse_stdout(b'{\n "status": "SUCCESS",\n "response": "403 forbidden')
    assert docs == []
    assert stray == []


@pytest.mark.asyncio
async def test_live_truncated_json_error_stops_before_exit(tmp_path):
    import asyncio

    from flyte_agent_factory import _account_safety, _gemini_runtime, _state_bucket

    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\nimport sys, time\n"
        'sys.stdout.write(\'{"event":"error","error":{"code":403,\'); sys.stdout.flush()\n'
        "time.sleep(30)\n"
    )
    cli.chmod(0o755)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    runtime = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        lambda _: None,
        lambda home, report: GeminiProcess(
            cwd=tmp_path,
            env=os.environ.copy(),
            command=str(cli),
            pending_file=tmp_path / "pending",
            report=report,
        ),
        lambda process: cast(GeminiProcess, process).terminated(),
        containment_proof=lambda process: True,
    )
    assert runtime is not None
    try:
        assert await asyncio.wait_for(runtime.turn("first"), 5) == _gemini_runtime.Outcome.DISABLED
        assert not _account_safety.admit(store, "account-a")
    finally:
        await runtime.close()


@pytest.mark.parametrize(
    "document, expected",
    [
        (b'{"event":"error","error":"403 forbidden', 403),
        (b'{"status":"ERROR","error":{"message":"403 forbidden', 403),
        (b'{"status":"ERROR","error":{"message":"denied","code":403,', 403),
        (b'{"status":"SUCCESS","response":"403 forbidden', None),
        (b'{"status":"SUCCESS","error":{"code":403,', None),
    ],
)
def test_partial_json_only_reports_explicit_errors(document, expected):
    from flyte_agent_factory._gemini import _partial_error

    diagnostic = _partial_error(document)
    assert (diagnostic[0] if diagnostic else None) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("owner, expected", [("claude", None), ("gemini", "old-id")])
async def test_restored_owner_controls_cli_conversation(fake_agy, tmp_path, monkeypatch, owner, expected):
    import json
    import shutil
    from types import SimpleNamespace

    from flyte_agent_factory import _author, _session_config, _timeline

    source = tmp_path / "checkpoint"
    source.mkdir()
    (source / "author-conversation.json").write_text(json.dumps({"engine": owner}))
    (source / "gemini-pending.json-conversation").write_text(json.dumps("old-id"))
    restored = _session_config.STATE_ROOT
    shutil.copytree(source, restored)
    if owner == "claude":
        timeline = cast(_timeline._Timeline, SimpleNamespace(row=lambda *args: None))
        _author._record_author_choice("gemini", True, timeline)
    resume = _author._resume_gemini_conversation(True)
    _author._prepare_gemini_conversation(resume)
    argv_file = tmp_path / "argv"
    process = GeminiProcess(
        cwd=tmp_path, env={**os.environ, "ARGV_FILE": str(argv_file)}, command=str(fake_agy)
    )
    await process.submit("continue work" if resume else "kickoff")
    await process.wait()
    argv = json.loads(argv_file.read_text())
    assert (argv[argv.index("--conversation") + 1] if "--conversation" in argv else None) == expected
    assert argv[argv.index("-p") + 1] == ("continue work" if resume else "kickoff")


def test_partial_json_at_every_chunk_boundary():
    from flyte_agent_factory._gemini import _partial_error

    failure = b'{"event":"result","result":{"error":{"code":403},"status":"ERROR",'
    success = b'{"event":"result","result":{"status":"SUCCESS","error":{"code":403},'
    diagnostic = _partial_error(failure)
    assert diagnostic is not None and diagnostic[0] == 403
    for end in range(len(failure) + 1):
        diagnostic = _partial_error(failure[:end])
        assert (diagnostic[0] if diagnostic else None) == (403 if end >= len(failure) - 1 else None)
    for end in range(len(success) + 1):
        assert _partial_error(success[:end]) is None


@pytest.mark.asyncio
async def test_live_error_before_status_stops_before_recording(tmp_path):
    import asyncio

    from flyte_agent_factory import _account_safety, _gemini_runtime, _state_bucket

    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\nimport sys, time\n"
        'sys.stdout.write(\'{"error":{"code":403},"status":"ERROR",\'); sys.stdout.flush()\n'
        "time.sleep(30)\n"
    )
    cli.chmod(0o755)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    processes: list[GeminiProcess] = []

    def make_process(home, report):
        def record(status, diagnostic):
            assert processes[0]._stopping
            report(status, diagnostic)

        process = GeminiProcess(
            cwd=tmp_path,
            env=os.environ.copy(),
            command=str(cli),
            pending_file=tmp_path / "pending",
            report=record,
        )
        processes.append(process)
        return process

    runtime = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        lambda _: None,
        make_process,
        lambda process: cast(GeminiProcess, process).terminated(),
        containment_proof=lambda process: True,
    )
    assert runtime is not None
    try:
        assert await asyncio.wait_for(runtime.turn("first"), 5) == _gemini_runtime.Outcome.DISABLED
        assert not _account_safety.admit(store, "account-a")
    finally:
        await runtime.close()


@pytest.mark.parametrize(
    "document, expected",
    [
        (b'{"error":{"code":403},"status":"ERROR",', 403),
        (b'{"error":"403 forbidden","event":"error",', 403),
        (b'{"event":"result","result":{"error":{"code":403},"status":"ERROR",', 403),
        (b'{"result":{"error":{"code":403},"status":"ERROR"},"event":"result",', 403),
        (b'{"result":{"error":{"code":403},"status":"ERROR"},"event":"message",', None),
        (b'{"event":"result","result":{"status":"SUCCESS","error":{"code":403},', None),
        (b'{"event":"message","content":{"status":"ERROR","error":{"code":403}},', None),
        (b'{"result":{"status":"ERROR","error":{"code":403}},', None),
        (b'{"status":"ERROR","response":{"error":{"code":403}},', None),
        (b'{"event":"error","error":{"code":4030,', 4030),
        (b'{"event":"error","error":{"code":403', None),
        (b'{"status":"ERROR" garbage "error":{"code":403},', None),
        (b'{"status":"ERROR","error":{"code":403},garbage', None),
    ],
)
def test_partial_json_respects_order_and_structure(document, expected):
    from flyte_agent_factory._gemini import _partial_error

    diagnostic = _partial_error(document)
    assert (diagnostic[0] if diagnostic else None) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 401])
@pytest.mark.parametrize("failure", ["no-bridge", "empty", "oserror"])
async def test_startup_refusal_without_queued_alert_fails_closed(
    tmp_path, monkeypatch, caplog, status, failure
):
    """No GeminiUnavailable (the router's cue to fall back) unless the owner alert was queued."""
    import asyncio

    from flyte_agent_factory import _account_safety, _gemini, _gemini_refusal, _state_bucket

    monkeypatch.chdir(tmp_path)
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    _account_safety.observe(store, "account-a", status=status, credential=b"secret")

    def empty(text: str, timeout: float) -> str:
        return ""

    def broken(text: str, timeout: float) -> str:
        raise OSError("cannot write /tmp/bridge/ya29.leaked-token-value")

    notify = {"no-bridge": None, "empty": empty, "oserror": broken}[failure]
    adapter = GeminiAdapter(
        (store, "account-a", lambda: b"secret", lambda value: None),
        containment_proof=lambda process: True,
        notify_owner=notify,
    )
    with pytest.raises(_gemini_refusal.OwnerAlertError) as error:
        await adapter.start(
            candidates=[], timeline=None, model="", effort="", grant_env={}, stop=asyncio.Event()
        )
    assert not isinstance(error.value, _gemini.GeminiUnavailable)
    assert error.value.__cause__ is None
    assert error.value.__context__ is None or error.value.__suppress_context__
    assert "leaked-token-value" not in str(error.value)
    assert "leaked-token-value" not in caplog.text
    assert not adapter._sessions
