import asyncio
import json
import signal
import sys
from contextlib import asynccontextmanager

import pytest

from flyte_agent_factory import (
    _account_safety,
    _gemini,
    _gemini_runtime,
    _gemini_worker,
    _session_setup,
    _state_bucket,
    _subagent_run,
    _unprivileged,
    _usage,
)


class Process:
    def __init__(self, result=None, returncode=0, stderr=b"", *, mode="result"):
        self.result = result or {"status": "SUCCESS", "response": "finished"}
        self.returncode = returncode
        self.stderr = stderr.decode()
        self.mode = mode


@pytest.fixture
def setup(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    roles = tmp_path / "roles"
    roles.mkdir()
    (roles / "build.md").write_text("---\nname: build\n---\nBuild carefully.\n")
    monkeypatch.setattr(_session_setup, "_roles_dir", lambda: roles)
    monkeypatch.setenv("GEMINI_API_KEY", "secret-value")
    monkeypatch.setenv("PATH", str(tmp_path / "hostile"))
    hostile = tmp_path / "hostile"
    hostile.mkdir()
    fake_cli = hostile / "agy"
    fake_cli.write_text(f"#!/bin/sh\ntouch {tmp_path / 'fake-cli-ran'}\n")
    fake_cli.chmod(0o755)
    (hostile / "sitecustomize.py").write_text(f"open({str(tmp_path / 'startup-ran')!r}, 'w').close()\n")
    monkeypatch.setenv("PYTHONPATH", str(hostile))
    monkeypatch.setenv("NODE_OPTIONS", "--require=hostile")
    monkeypatch.setenv("UNKNOWN_SECRET", "secret-value")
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
    calls = []
    state: list[str | tuple[str, str]] = []

    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    homes = []

    def account(factory):
        state.append("acquired")

        def owned_factory(home, report):
            homes.append(home)
            # What a turn leaves behind: agy refreshed the login, so the close writes it back.
            (home / ".gemini/antigravity-cli/antigravity-oauth-token").write_bytes(b"secret-value")
            return factory(home, report)

        session = _gemini_runtime.open_session(
            store,
            "account-a",
            lambda: b"initial-value",
            lambda token: state.append("released"),
            owned_factory,
            lambda process: process.terminated(),
            # The fake CLI below never creates descendants, so reaping it proves containment.
            containment_proof=lambda process: (
                isinstance(process, _gemini.GeminiProcess)
                and (process._proc is None or process._proc.returncode is not None)
            ),
        )
        return session

    config = tmp_path / "cli.json"
    ready = tmp_path / "cli-ready"
    script = tmp_path / "fake_cli.py"
    script.write_text(
        "import json, pathlib, sys, time\n"
        "config = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
        "pathlib.Path(sys.argv[2]).touch()\n"
        "if config['mode'] == 'large':\n"
        "    sys.stdout.write('x' * (4 * 1024 * 1024 + 1)); sys.stdout.flush()\n"
        "elif config['mode'] == 'result':\n"
        "    print(json.dumps({'event': 'result', 'result': config['result']}), flush=True)\n"
        "    sys.stderr.write(config['stderr']); sys.stderr.flush()\n"
        "if config['mode'] != 'result' or config['returncode']:\n"
        "    time.sleep(60 if config['mode'] != 'result' else 0.2)\n"
        "sys.exit(config['returncode'])\n"
    )
    fake = Process()
    signals = []
    send_signal = signal.pidfd_send_signal

    def record_signal(fd, sig, info=None, flags=0):
        if sig:
            signals.append(sig)
            if sig == signal.SIGTERM:
                state.append("killed")
        return send_signal(fd, sig, info, flags)

    monkeypatch.setattr(signal, "pidfd_send_signal", record_signal)

    class WorkerBridge:
        async def alert_owner(self, text, timeout_s):
            state.append(("alert", text))

    @asynccontextmanager
    async def bridge(work, bridge_dir, brief):
        state.append(("bridge", brief))
        try:
            yield WorkerBridge()
        finally:
            state.append("bridge closed")

    async def spawn(*argv, **kwargs):
        calls.append((argv, kwargs))
        config.write_text(json.dumps(vars(fake)))
        command = argv.index(_gemini._CLI)
        return await asyncio.create_subprocess_exec(
            *argv[1:command],
            sys.executable,
            str(script),
            str(config),
            str(ready),
            *argv[command + 1 :],
            **kwargs,
        )

    monkeypatch.setattr(_subagent_run, "_worker_bridge", bridge)
    monkeypatch.setattr(_unprivileged, "spawn", spawn)
    args = dict(
        work=work,
        base=tmp_path,
        bridge_dir=tmp_path / "bridge",
        brief="the brief",
        sealed=None,
        role="build",
        model="model",
        effort="",
        answer_only=True,
        verdict_followup=False,
        max_turns=0,
        partial_base="",
        account=account,
    )
    return args, calls, state, fake, ready, signals, store


async def test_answer_and_role_prompt(setup):
    args, calls, state, _, _, _, _ = setup
    assert await _gemini_worker.run(**args) == "finished"
    assert len(calls) == 1
    argv, options = calls[0]
    assert argv[1] == sys.executable
    assert argv[2] == "-I"
    assert "hostile" not in options["env"]["PATH"]
    assert not (args["base"] / "startup-ran").exists()
    assert not (args["base"] / "fake-cli-ran").exists()
    assert all(name not in options["env"] for name in ("PYTHONPATH", "NODE_OPTIONS", "UNKNOWN_SECRET"))
    assert argv[argv.index(_gemini._CLI)] == "/opt/antigravity/agy"
    prompt = argv[argv.index("-p") + 1]
    assert prompt.startswith("Build carefully.\n\n")
    assert "your entire answer" in prompt
    assert "---" not in prompt
    assert "GEMINI_API_KEY" not in options["env"]
    assert options["env"]["HOME"].startswith("/tmp/gemini-home-")
    assert options["env"]["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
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
        assert name not in options["env"]
    assert state == [("bridge", "the brief"), "acquired", "released", "bridge closed"]
    assert "throwaway copy" in (args["work"] / "AGENTS.md").read_text()


async def test_patch_worker_preparation(setup):
    args, calls, _, _, _, _, _ = setup
    args["answer_only"] = False
    await _gemini_worker.run(**args)
    assert "handed back" in (args["work"] / "AGENTS.md").read_text()
    assert "short report" in calls[0][0][calls[0][0].index("-p") + 1]


@pytest.mark.parametrize(
    "change",
    [
        {"sealed": object()},
        {"account": None},
    ],
)
async def test_unsupported_requests_fail_before_side_effects(setup, change):
    args, calls, state, _, _, _, _ = setup
    args.update(change)
    with pytest.raises((ValueError, RuntimeError)):
        await _gemini_worker.run(**args)
    assert not calls and not state


async def test_unknown_role_fails_before_account(setup):
    args, _, state, _, _, _, _ = setup
    args["role"] = "../secret"
    with pytest.raises(ValueError, match="unknown role"):
        await _gemini_worker.run(**args)
    assert not state


@pytest.mark.parametrize(
    "result,code,stderr",
    [
        ({"status": "ERROR", "error": "403 secret-value"}, 1, b"secret-value"),
        ({"status": "ERROR", "error": "429 secret-value"}, 1, b"secret-value"),
        ({"status": "SUCCESS", "response": "secret-value"}, 1, b"secret-value"),
        ({"status": "SUCCESS", "response": ""}, 0, b"secret-value"),
    ],
)
async def test_failures_are_sanitized_and_cleanup(setup, monkeypatch, result, code, stderr):
    args, _, state, _, _, _, _ = setup

    fake = setup[3]
    fake.result, fake.returncode, fake.stderr = result, code, stderr.decode()
    with pytest.raises(RuntimeError) as exc:
        await _gemini_worker.run(**args)
    assert "secret-value" not in str(exc.value)
    assert state[-2:] == ["released", "bridge closed"]


async def test_a_failed_worker_names_the_model_and_agy_reason_and_ends_in_a_usage_trailer(setup):
    args, calls, _, fake, _, _, _ = setup
    args["model"] = "carbon"
    fake.result = {"status": "ERROR", "error": "model carbon is not available to this account"}
    fake.returncode = 1
    with pytest.raises(RuntimeError, match="Gemini worker failed") as exc:
        await _gemini_worker.run(**args)
    assert len(calls) == 1
    assert "requested: carbon" in str(exc.value)
    assert "model carbon is not available to this account" in str(exc.value)
    # The trailer is last (the parser anchors at the end) and carries the call for the parent's ledger.
    clean, record = _usage._split_usage(str(exc.value))
    assert "factory-usage" not in clean
    assert record["requested_models"] == ["carbon"]
    assert record["status"] == "ERROR"


async def test_effort_is_accepted(setup):
    args, calls, _, _, _, _, _ = setup
    args.update(effort="high")
    assert await _gemini_worker.run(**args) == "finished"
    argv = calls[0][0]
    assert argv[argv.index("--effort") + 1] == "high"
    assert "--max-turns" not in argv


@pytest.mark.parametrize(
    "diagnostic,expected",
    [
        ("403 secret-value", "403"),
        ("PERMISSION_DENIED secret-value", "PERMISSION_DENIED"),
        ("disabled for violation of the terms of service secret-value", "PERMISSION_DENIED"),
        ("429 secret-value", "429"),
        ("other secret-value", "failed"),
    ],
)
async def test_failure_classification_reaches_account(setup, monkeypatch, diagnostic, expected):
    args, _, _, _, _, _, _ = setup
    seen = []
    original = args["account"]

    def account(factory):
        session = original(factory)
        turn = session.turn

        async def record(prompt):
            outcome = await turn(prompt)
            seen.append(outcome)
            return outcome

        session.turn = record
        return session

    setup[3].result = {"status": "ERROR", "error": diagnostic}
    setup[3].returncode = 1
    args["account"] = account
    with pytest.raises(RuntimeError):
        await _gemini_worker.run(**args)
    assert seen[0] == (
        _gemini_runtime.Outcome.DISABLED
        if expected in ("403", "PERMISSION_DENIED")
        else _gemini_runtime.Outcome.RATE_LIMITED
        if expected == "429"
        else _gemini_runtime.Outcome.FAILED
    )
    assert _account_safety.admit(setup[6], "account-a") == (expected not in ("403", "PERMISSION_DENIED"))


async def test_success_text_is_not_a_refusal(setup, monkeypatch):
    args, _, _, _, _, _, _ = setup

    setup[3].result = {"status": "SUCCESS", "response": "403 PERMISSION_DENIED"}
    assert await _gemini_worker.run(**args) == "403 PERMISSION_DENIED"


async def test_large_output_is_rejected_and_process_reaped(setup, monkeypatch):
    args, _, state, _, _, _, _ = setup
    setup[3].mode = "large"
    with pytest.raises(RuntimeError, match="output"):
        await _gemini_worker.run(**args)
    assert signal.SIGKILL in setup[5]
    assert state[-2:] == ["released", "bridge closed"]


async def test_cancellation_reaps_process_before_releasing_account(setup, monkeypatch):
    args, _, state, fake, ready, signals, _ = setup
    fake.mode = "hang"
    task = asyncio.create_task(_gemini_worker.run(**args))
    async with asyncio.timeout(10):
        while not ready.exists():
            await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert signal.SIGTERM in signals
    assert state[-3:] == ["killed", "released", "bridge closed"]


async def test_timeout_result_is_not_success(setup, monkeypatch):
    args, _, _, _, _, _, _ = setup

    setup[3].result = {"status": "SUCCESS", "response": "partial", "finished_reason": "print_timeout"}
    with pytest.raises(RuntimeError):
        await _gemini_worker.run(**args)


async def test_owned_session_receives_prompt_and_closes(setup, monkeypatch):
    from flyte_agent_factory import _gemini_runtime

    args, _, state, _, _, _, _ = setup
    submitted = []

    class OwnedProcess:
        def __init__(self, **kwargs):
            self.options = kwargs
            self.turn_records = []
            self.last_message = "owned result"
            self.returncode = None

    class Session:
        async def turn(self, prompt):
            submitted.append(prompt)
            return _gemini_runtime.Outcome.OK

        async def close(self):
            state.append("closed")

    def authority(factory):
        state.append("acquired")
        process = factory(args["base"] / "home", lambda status, diagnostic: None)
        assert process.options["env"]["HOME"] == str(args["base"] / "home")
        assert process.options["env"]["AGENT_FACTORY_WORKSPACE"] == str(args["work"])
        assert process.options["model"] == "model"
        return Session()

    monkeypatch.setattr(_gemini, "GeminiProcess", OwnedProcess)
    args["account"] = authority
    assert await _gemini_worker.run(**args) == "owned result"
    assert submitted[0].startswith("Build carefully.\n\n")
    assert state == [("bridge", "the brief"), "acquired", "closed", "bridge closed"]


async def test_owned_session_cancellation_waits_for_close(setup, monkeypatch):
    args, _, state, _, _, _, _ = setup
    started = asyncio.Event()
    closing = asyncio.Event()
    finish_close = asyncio.Event()

    class OwnedProcess:
        def __init__(self, **kwargs):
            pass

    class Session:
        async def turn(self, prompt):
            started.set()
            await asyncio.Event().wait()

        async def close(self):
            closing.set()
            await finish_close.wait()
            state.append("closed")

    def authority(factory):
        factory(args["base"] / "home", lambda status, diagnostic: None)
        return Session()

    monkeypatch.setattr(_gemini, "GeminiProcess", OwnedProcess)
    args["account"] = authority
    task = asyncio.create_task(_gemini_worker.run(**args))
    await started.wait()
    task.cancel()
    await closing.wait()
    assert not task.done()
    assert "bridge closed" not in state
    finish_close.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert state[-2:] == ["closed", "bridge closed"]


async def test_adapter_runs_worker_with_owned_account(setup, monkeypatch):
    args, _, _, _, _, _, _ = setup
    account = args.pop("account")
    adapter = _gemini.GeminiAdapter((setup[6], "account-a", lambda: b"secret", lambda token: None))
    monkeypatch.setattr(adapter, "_open_worker_session", account)
    assert await adapter.run_worker(**args) == "finished"


async def test_adapter_without_authority_rejects_before_worker_setup(setup):
    args, calls, state, _, _, _, _ = setup
    args.pop("account")
    with pytest.raises(RuntimeError, match="authority"):
        await _gemini.GeminiAdapter().run_worker(**args)
    assert not calls and not state


async def test_permission_refusal_alerts_before_worker_routes(setup, monkeypatch):
    args, _, state, fake, _, _, _ = setup
    fake.result = {"status": "ERROR", "error": "403 PERMISSION_DENIED"}
    fake.returncode = 1

    class Bridge:
        async def alert_owner(self, text, timeout_s):
            await asyncio.sleep(0)
            state.append(("alert", text))

    @asynccontextmanager
    async def bridge(work, bridge_dir, brief):
        try:
            yield Bridge()
        finally:
            state.append("alert bridge closed")

    monkeypatch.setattr(_subagent_run, "_worker_bridge", bridge)
    with pytest.raises(RuntimeError, match=_usage.USAGE_LIMIT_MARK):
        await _gemini_worker.run(**args)
    assert any(isinstance(item, tuple) and item[0] == "alert" for item in state)
    assert state.index("alert bridge closed") > next(
        i for i, item in enumerate(state) if isinstance(item, tuple) and item[0] == "alert"
    )


async def test_caps_and_partial_base_are_accepted(setup):
    args, calls, _, _, _, _, _ = setup
    args.update(max_turns=80, partial_base="abc", answer_only=False)
    assert await _gemini_worker.run(**args) == "finished"
    assert "--max-turns" not in calls[0][0]


async def test_verdict_followup_uses_owned_conversation(setup, monkeypatch):
    args, _, state, _, _, _, _ = setup
    prompts = []

    class OwnedProcess:
        def __init__(self, **kwargs):
            self.turn_records = []
            self.last_message = ""
            self.returncode = 0
            self.conversation_id = None

    process: OwnedProcess | None = None

    class Session:
        async def turn(self, prompt):
            prompts.append(prompt)
            assert process is not None
            process.last_message = "Findings: none" if len(prompts) == 1 else "VERDICT: PASS"
            process.conversation_id = "conversation-1"
            return _gemini_runtime.Outcome.OK

        async def close(self):
            state.append("closed")

    def authority(factory):
        nonlocal process
        process = factory(args["base"] / "home", lambda status, diagnostic: None)
        return Session()

    monkeypatch.setattr(_gemini, "GeminiProcess", OwnedProcess)
    args.update(account=authority, verdict_followup=True)
    result = await _gemini_worker.run(**args)
    assert "Findings: none" in result
    assert "VERDICT: PASS" in result
    assert len(prompts) == 2
    assert state[-2:] == ["closed", "bridge closed"]


async def test_followup_resumes_cli_conversation_and_preserves_unparseable_answer(setup):
    from flyte_agent_factory import _usage

    args, calls, state, fake, _, _, _ = setup
    fake.result = {"status": "SUCCESS", "response": "Findings: none", "conversation_id": "conv-1"}
    args["verdict_followup"] = True
    result, usage = _usage._split_usage(await _gemini_worker.run(**args))
    assert result == "Findings: none"
    assert usage["verdict_followup"] == "failed: not a single PASS or FAIL"
    assert len(calls) == 2
    argv = calls[1][0]
    assert argv[argv.index("--conversation") + 1] == "conv-1"
    assert state[-2:] == ["released", "bridge closed"]


async def test_followup_without_conversation_is_skipped(setup):
    from flyte_agent_factory import _usage

    args, calls, _, fake, _, _, _ = setup
    fake.result = {"status": "SUCCESS", "response": "Findings: none"}
    args["verdict_followup"] = True
    result, usage = _usage._split_usage(await _gemini_worker.run(**args))
    assert result == "Findings: none"
    assert usage["verdict_followup"] == "skipped: no session id"
    assert len(calls) == 1


@pytest.mark.parametrize("status", [401, 403])
async def test_adapter_alerts_when_account_was_refused_before_worker_start(setup, status):
    args, calls, state, _, _, _, store = setup
    args.pop("account")
    _account_safety.observe(store, "account-a", status=status, credential=b"secret")
    adapter = _gemini.GeminiAdapter((store, "account-a", lambda: b"secret", lambda token: None))
    with pytest.raises(RuntimeError, match=_usage.USAGE_LIMIT_MARK):
        await adapter.run_worker(**args)
    assert not calls
    assert any(isinstance(item, tuple) and item[0] == "alert" for item in state)
    assert state[-1] == "bridge closed"


@pytest.mark.parametrize(
    "outcome", [_gemini_runtime.Outcome.DISABLED, _gemini_runtime.Outcome.BAD_CREDENTIAL]
)
async def test_verdict_followup_refusal_alerts_and_reports_limit(setup, monkeypatch, outcome):
    args, _, state, _, _, _, _ = setup
    prompts = []

    class OwnedProcess:
        def __init__(self, **kwargs):
            self.last_message = "Findings: none"
            self.returncode = 0
            self.conversation_id = "conversation-1"

    class Session:
        async def turn(self, prompt):
            prompts.append(prompt)
            return _gemini_runtime.Outcome.OK if len(prompts) == 1 else outcome

        async def close(self):
            state.append("closed")

    monkeypatch.setattr(_gemini, "GeminiProcess", OwnedProcess)
    args.update(
        account=lambda factory: (factory(args["base"] / "home", lambda *_: None), Session())[1],
        verdict_followup=True,
    )
    with pytest.raises(RuntimeError, match=_usage.USAGE_LIMIT_MARK):
        await _gemini_worker.run(**args)
    assert len(prompts) == 2
    assert any(isinstance(item, tuple) and item[0] == "alert" for item in state)
    assert state[-2:] == ["closed", "bridge closed"]


@pytest.mark.parametrize(("role", "key"), [("delegate", "DELEGATE"), ("craft", "JUDGE")])
async def test_each_role_s_configured_model_reaches_agy_as_model_flag(setup, monkeypatch, role, key):
    """The delegate's and a judge's own keys are resolved as the subagent run does and handed to `agy`."""
    from flyte_agent_factory import _policy

    monkeypatch.setenv(f"AGENT_FACTORY_{key}_GEMINI_MODEL", "slug-for-" + role)
    args, calls, *_ = setup
    args.update(model=_policy.resolve_gemini(role).model)
    assert await _gemini_worker.run(**args) == "finished"
    argv = calls[0][0]
    assert argv[argv.index("--model") + 1] == "slug-for-" + role
