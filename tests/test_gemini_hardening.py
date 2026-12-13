"""Regression tests for the Gemini kill switch, rate-limit and bad-credential handling."""

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest

from flyte_agent_factory import _account_safety, _gemini_refusal, _gemini_runtime, _state_bucket
from flyte_agent_factory._gemini import GeminiAdapter, GeminiProcess, GeminiUnavailable

Outcome = _gemini_runtime.Outcome


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    from flyte_agent_factory import _session_config

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path / "state")


def memory_store():
    return _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))


TOS = [
    "disabled due to a violation of the Terms of Service",
    "account disabled: Terms of Service violation",
    "disabled because it violated the Terms of Service",
    "disabled per the Terms of Service",
    "Terms of Service violation. Your account has been disabled",
    "This account has been disabled for violating Google's Terms of Service",
    "Your account was suspended for a Terms of Service violation",
    "Antigravity access terminated: Terms of Service",
    "banned under the terms of service",
]


@pytest.mark.parametrize("diagnostic", TOS)
def test_tos_variants_stop_the_account(diagnostic):
    store = memory_store()
    _account_safety.observe(store, "account-a", diagnostic=diagnostic)
    assert not _account_safety.admit(store, "account-a")


@pytest.mark.parametrize("diagnostic", ["Permission denied", "permission_denied", "permission-denied"])
def test_permission_denied_spellings_stop_the_account(diagnostic):
    store = memory_store()
    _account_safety.observe(store, "account-a", diagnostic=diagnostic)
    assert not _account_safety.admit(store, "account-a")


@pytest.mark.parametrize(
    "diagnostic", ["error at line 429 of parser.py", "listening on port 4290", "count: 429"]
)
def test_bare_429_in_free_text_is_not_a_rate_limit(diagnostic):
    assert not _account_safety.is_rate_limit(None, diagnostic)


@pytest.mark.parametrize(
    "diagnostic", ["RESOURCE_EXHAUSTED", "Rate limit exceeded", "HTTP 429", "429 Too Many Requests"]
)
def test_clear_rate_limit_text_is_recognized(diagnostic):
    assert _account_safety.is_rate_limit(None, diagnostic)


def test_rate_limit_expires():
    store = memory_store()
    _account_safety.observe(store, "account-a", status=429, diagnostic="", now=1000.0)
    assert _account_safety.limited_until(store, "account-a", now=1000.0) == 1000.0 + _account_safety.BACKOFF_S
    assert (
        _account_safety.limited_until(store, "account-a", now=1000.0 + _account_safety.BACKOFF_S + 1) is None
    )
    assert _account_safety.rate_limited(store, "account-a")


def test_rate_limit_uses_stated_retry_after():
    store = memory_store()
    _account_safety.observe(store, "account-a", diagnostic="RESOURCE_EXHAUSTED. Retry-After: 120", now=1000.0)
    assert _account_safety.limited_until(store, "account-a", now=1000.0) == 1120.0


def test_stated_reset_is_bounded():
    assert (
        _account_safety.limit_reset("rate limit, retry-after: 99999999999", 0.0)
        == _account_safety.MAX_LIMIT_S
    )


@pytest.mark.parametrize(
    "diagnostic", ["401 Unauthorized", "UNAUTHENTICATED", "invalid_grant", "token expired"]
)
def test_bad_credential_is_marked_but_does_not_stop_the_account(diagnostic):
    store = memory_store()
    _account_safety.observe(store, "account-a", diagnostic=diagnostic)
    assert _account_safety.admit(store, "account-a")
    assert _account_safety.credential_bad(store, "account-a")
    _account_safety.clear_credential(store, "account-a")
    assert not _account_safety.credential_bad(store, "account-a")
    assert _account_safety.admit(store, "account-a")


def test_stop_wins_over_credential_mark():
    store = memory_store()
    _account_safety.observe(store, "account-a", diagnostic="403 PERMISSION_DENIED: token expired")
    assert not _account_safety.admit(store, "account-a")
    assert not _account_safety.credential_bad(store, "account-a")


def agy(tmp_path: Path, stdout: str = "", stderr: str = "", code: int = 1) -> Path:
    """A fake agy that appends to a spawn log, prints the given streams and exits."""
    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "open(os.environ['SPAWNS'], 'a').write('spawn\\n')\n"
        f"sys.stdout.write({stdout!r}); sys.stderr.write({stderr!r}); sys.exit({code})\n"
    )
    cli.chmod(0o755)
    return cli


def event(result: dict[str, Any]) -> str:
    return json.dumps({"event": "result", "result": result}) + "\n"


# Each is a refusal in a shape that previously never reached observe().
REFUSALS = [
    pytest.param({"stderr": "Your account has been suspended"}, id="account-suspended"),
    pytest.param({"stderr": "Refusal due to Terms of Service"}, id="tos-refusal-reversed"),
    pytest.param(
        {"stdout": event({"status": "ERROR", "error": "Terms of Service refusal"})}, id="tos-refusal"
    ),
    pytest.param({"stderr": "Permission denied"}, id="stderr-permission-denied-space"),
    pytest.param(
        {"stderr": "Error: account disabled due to a violation of the Terms of Service"}, id="tos-due-to"
    ),
    pytest.param({"stderr": "account disabled: Terms of Service violation"}, id="tos-colon"),
    pytest.param({"stderr": "disabled because it violated the Terms of Service"}, id="tos-violated"),
    pytest.param({"stderr": "disabled per the Terms of Service"}, id="tos-per"),
    pytest.param({"stdout": "PERMISSION_DENIED: account\n"}, id="plain-text-stdout"),
    pytest.param(
        {"stdout": json.dumps({"event": "error", "message": "403 PERMISSION_DENIED"}) + "\n"},
        id="error-event",
    ),
    pytest.param(
        {"stdout": event({"status": "ERROR", "response": "403 PERMISSION_DENIED"})}, id="response-only"
    ),
    pytest.param(
        {"stdout": json.dumps({"status": "ERROR", "error": "403 PERMISSION_DENIED"}, indent=2) + "\n"},
        id="single-document",
    ),
    pytest.param(
        {"stdout": json.dumps({"result": {"status": "ERROR", "error": "403"}}, indent=2) + "\n"},
        id="single-document-wrapped",
    ),
    pytest.param(
        {"stdout": event({"status": "SUCCESS", "finished_reason": "ERROR", "error": "403"}), "code": 0},
        id="exit-0-finished-reason",
    ),
]


async def run_session(tmp_path, store, **streams):
    cli = agy(tmp_path, **streams)
    runtime = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        lambda _: None,
        lambda home, report: GeminiProcess(
            cwd=tmp_path,
            env={**os.environ, "SPAWNS": str(tmp_path / "spawns")},
            command=str(cli),
            pending_file=tmp_path / "pending",
            report=report,
        ),
        lambda process: not cast(GeminiProcess, process).running,
        containment_proof=lambda process: True,
    )
    assert runtime is not None
    return runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("streams", REFUSALS)
async def test_every_refusal_shape_stops_the_account(tmp_path, streams):
    store = memory_store()
    runtime = await run_session(tmp_path, store, **streams)
    assert await asyncio.wait_for(runtime.turn("first"), 10) == Outcome.DISABLED
    assert not _account_safety.admit(store, "account-a")
    assert await runtime.turn("later") == Outcome.DISABLED
    assert (tmp_path / "spawns").read_text().splitlines() == ["spawn"]
    await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    ["Your account has been suspended", "Terms of Service refusal", "Refusal due to Terms of Service"],
)
async def test_model_response_does_not_stop_account(tmp_path, response):
    store = memory_store()
    runtime = await run_session(
        tmp_path, store, stdout=event({"status": "SUCCESS", "response": response}), code=0
    )
    assert await asyncio.wait_for(runtime.turn("first"), 10) == Outcome.OK
    assert _account_safety.admit(store, "account-a")
    await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "streams",
    [
        pytest.param({"stderr": "401 Unauthorized"}, id="401"),
        pytest.param(
            {"stdout": event({"status": "ERROR", "error": {"status": "UNAUTHENTICATED"}})}, id="unauth"
        ),
        pytest.param({"stderr": "oauth2: invalid_grant"}, id="invalid_grant"),
        pytest.param({"stdout": event({"status": "ERROR", "error": "token expired"})}, id="token-expired"),
    ],
)
async def test_bad_credential_blocks_the_next_turn_without_disabling(tmp_path, streams):
    store = memory_store()
    runtime = await run_session(tmp_path, store, **streams)
    assert await asyncio.wait_for(runtime.turn("first"), 10) == Outcome.BAD_CREDENTIAL
    assert _account_safety.admit(store, "account-a")
    assert _account_safety.credential_bad(store, "account-a")
    assert await runtime.turn("later") == Outcome.BAD_CREDENTIAL
    assert (tmp_path / "spawns").read_text().splitlines() == ["spawn"]
    await runtime.close()


@pytest.mark.asyncio
async def test_429_in_stderr_line_number_is_an_ordinary_failure(tmp_path):
    store = memory_store()
    runtime = await run_session(tmp_path, store, stderr="Traceback: parser.py line 429, in parse")
    assert await runtime.turn("first") == Outcome.FAILED
    assert not _account_safety.rate_limited(store, "account-a")
    await runtime.close()


@pytest.mark.asyncio
async def test_rate_limit_records_expiry_and_adapter_exposes_it(tmp_path):
    store = memory_store()
    runtime = await run_session(tmp_path, store, stderr="RESOURCE_EXHAUSTED: retry after 120s")
    assert await runtime.turn("first") == Outcome.RATE_LIMITED
    until = _account_safety.limited_until(store, "account-a")
    assert until is not None
    adapter = GeminiAdapter((store, "account-a", lambda: b"secret", lambda _: None))
    assert adapter.limit_until(cast(GeminiProcess, object())) == until
    await runtime.close()


def adapter_for(store, **kwargs):
    return GeminiAdapter(
        (store, "account-a", lambda: b"secret", lambda _: None),
        containment_proof=lambda process: True,
        **kwargs,
    )


class Timeline:
    def __init__(self):
        self.rows = []
        self.bridge = None

    def row(self, icon, text):
        self.rows.append((icon, text))


async def start(adapter, timeline, tmp_path, cli):
    process = await adapter.start(
        candidates=[], timeline=timeline, model="", effort="", grant_env={}, stop=asyncio.Event()
    )
    process.command = str(cli)
    process.env["SPAWNS"] = str(tmp_path / "spawns")
    return process


@pytest.mark.asyncio
@pytest.mark.parametrize("allow", [False, True])
async def test_adapter_alerts_owner_and_falls_back_after_a_refusal(tmp_path, monkeypatch, allow):
    monkeypatch.setenv("AGENT_FACTORY_ENGINE_FALLBACK", "allow" if allow else "wait")
    store = memory_store()
    alerts, calls = [], []

    async def fallback():
        calls.append("claude")
        return "answer"

    def notify_owner(text, timeout):
        alerts.append(text)
        return "id"

    adapter = adapter_for(store, notify_owner=notify_owner, fallbacks={"claude": fallback})
    timeline = Timeline()
    process = await start(adapter, timeline, tmp_path, agy(tmp_path, stderr="403 PERMISSION_DENIED"))
    assert await adapter.send(process, "hello")
    await adapter._tasks[process]
    assert not _account_safety.admit(store, "account-a")
    assert alerts == [_gemini_refusal.DISABLED_ALERT]
    assert calls == (["claude"] if allow else [])
    assert process.returncode == 1
    # Durable: no further turn spawns agy, and a new start is refused before any lease or spawn.
    assert not await adapter.send(process, "again")
    with pytest.raises(GeminiUnavailable) as refusal:
        await start(adapter, timeline, tmp_path, agy(tmp_path))
    assert refusal.value.outcome == _gemini_runtime.Outcome.DISABLED
    assert (tmp_path / "spawns").read_text().splitlines() == ["spawn"]
    await adapter.stop(process)


@pytest.mark.asyncio
async def test_adapter_default_notifier_uses_the_timeline_bridge(tmp_path):
    store = memory_store()
    alerts = []

    class Bridge:
        def notify_owner(self, text, timeout_s):
            alerts.append((text, timeout_s))
            return "id"

    timeline = Timeline()
    timeline.bridge = Bridge()
    adapter = adapter_for(store)
    process = await start(adapter, timeline, tmp_path, agy(tmp_path, stderr="403"))
    assert await adapter.send(process, "hello")
    await adapter._tasks[process]
    assert alerts == [(_gemini_refusal.DISABLED_ALERT, 86400)]
    await adapter.stop(process)


@pytest.mark.asyncio
async def test_bad_credential_is_reported_blocks_start_and_clears_on_rebootstrap(tmp_path):
    store = memory_store()
    alerts = []

    def notify_owner(text, timeout):
        alerts.append(text)
        return "id"

    adapter = adapter_for(store, notify_owner=notify_owner)
    timeline = Timeline()
    process = await start(adapter, timeline, tmp_path, agy(tmp_path, stderr="401 UNAUTHENTICATED"))
    assert await adapter.send(process, "hello")
    await adapter._tasks[process]
    assert _account_safety.credential_bad(store, "account-a")
    assert _account_safety.admit(store, "account-a")
    assert alerts == [_gemini_refusal.CREDENTIAL_ALERT]
    assert any(icon == "🔐" and "login is unusable" in text for icon, text in timeline.rows)
    assert not any(icon == "🛑" for icon, _ in timeline.rows)
    assert not await adapter.send(process, "again")
    with pytest.raises(GeminiUnavailable, match="re-bootstrap") as refusal:
        await start(adapter, timeline, tmp_path, agy(tmp_path))
    assert refusal.value.outcome == _gemini_runtime.Outcome.BAD_CREDENTIAL
    await adapter.stop(process)

    _account_safety.clear_credential(store, "account-a")
    fresh = await start(adapter, timeline, tmp_path, agy(tmp_path, code=0))
    await adapter.stop(fresh)


def test_bad_credential_fingerprint_replacement():
    store = memory_store()
    _account_safety.observe(store, "account-a", status=401, credential=b"old")
    assert _account_safety.credential_bad(store, "account-a")
    assert not _account_safety.credential_changed(store, "account-a", b"old")
    assert _account_safety.credential_bad(store, "account-a")
    assert _account_safety.credential_changed(store, "account-a", b"new")
    assert not _account_safety.credential_bad(store, "account-a")
    _account_safety.observe(store, "account-a", status=403)
    assert not _account_safety.admit(store, "account-a")
    assert _account_safety.credential_changed(store, "account-a", b"another")
    assert not _account_safety.admit(store, "account-a")


def refusal_reader(tmp_path, reports):
    return GeminiProcess(
        cwd=tmp_path,
        env=dict(os.environ),
        command="/bin/false",
        pending_file=tmp_path / "pending",
        report=lambda status, diagnostic: reports.append(diagnostic),
    )


def test_a_refusal_from_an_already_exited_group_is_reported_without_raising(tmp_path):
    # agy may print its refusal and exit before the reader can signal the group.
    reports: list[str] = []
    process = refusal_reader(tmp_path, reports)
    gone = subprocess.Popen(["true"], start_new_session=True)
    gone.wait()
    process._report_error(b'{"status": "ERROR", "error": "403 PERMISSION_DENIED"}', cast(Any, gone))
    assert reports and process._stopping


def test_a_refusal_from_a_live_group_that_cannot_be_signaled_fails_closed(tmp_path):
    reports: list[str] = []
    process = refusal_reader(tmp_path, reports)
    alive = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        with pytest.raises(RuntimeError, match="Cannot safely terminate"):
            process._report_error(b'{"status": "ERROR", "error": "403 PERMISSION_DENIED"}', cast(Any, alive))
        assert reports
    finally:
        alive.kill()
        alive.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "diagnostic,kind", [("403 PERMISSION_DENIED", "disabled"), ("401 UNAUTHENTICATED", "bad_credential")]
)
async def test_live_refusal_publishes_coordinator_event(tmp_path, diagnostic, kind):
    adapter = adapter_for(memory_store(), notify_owner=lambda *_: "id")
    process = await start(adapter, Timeline(), tmp_path, agy(tmp_path, stderr=diagnostic))
    assert await adapter.send(process, "pending work")
    await adapter._tasks[process]
    assert adapter.read_coordinator_event(process).refusal == kind
    assert process._queued == ["pending work"]
    await adapter.stop(process)


@pytest.mark.parametrize("notifier", ["error", "missing", "empty"])
async def test_adapter_alert_failure_stops_without_routing(tmp_path, monkeypatch, capsys, notifier):
    monkeypatch.setenv("AGENT_FACTORY_ENGINE_FALLBACK", "allow")
    store = memory_store()
    calls = []

    async def fallback():
        calls.append("claude")
        return "answer"

    def notify(text, timeout):
        if notifier == "error":
            raise OSError("private-notifier-secret")
        return ""

    adapter = adapter_for(
        store, notify_owner=None if notifier == "missing" else notify, fallbacks={"claude": fallback}
    )
    timeline = Timeline()
    process = await start(adapter, timeline, tmp_path, agy(tmp_path, stderr="403 private-diagnostic"))
    assert await adapter.send(process, "hello")
    await adapter._tasks[process]
    assert calls == []
    assert process.returncode == 1
    assert process.coordinator_refusal is None
    assert process.failure_reason == "Gemini owner alert failed; operator action required"
    assert any("owner alert failed" in row[1] for row in timeline.rows)
    assert "private-notifier-secret" not in capsys.readouterr().err
    assert not _account_safety.admit(store, "account-a")
    assert not await adapter.send(process, "again")
    await adapter.stop(process)


WRAPPED_NOTICES = [
    "Your account has been\ndisabled",
    "Your account has been  disabled",
    "Your  account\nhas  been\r\n disabled",
    "Access suspended. See Terms of Service.",
    "Account disabled.\nTerms of Service violation",
    "Account suspended: abuse detected",
]


@pytest.mark.parametrize("diagnostic", WRAPPED_NOTICES)
def test_whitespace_and_sentence_breaks_do_not_hide_a_disabled_account(diagnostic):
    assert _account_safety.is_disabled(None, diagnostic)
    store = memory_store()
    _account_safety.observe(store, "account-a", diagnostic=diagnostic)
    assert not _account_safety.admit(store, "account-a")


@pytest.mark.asyncio
@pytest.mark.parametrize("diagnostic", WRAPPED_NOTICES[3:])
async def test_sentence_break_notice_writes_the_durable_stop(tmp_path, diagnostic):
    store = memory_store()
    runtime = await run_session(tmp_path, store, stderr=diagnostic)
    assert await asyncio.wait_for(runtime.turn("first"), 10) == Outcome.DISABLED
    assert not _account_safety.admit(store, "account-a")
    await runtime.close()


@pytest.mark.parametrize(
    "error,expected",
    [
        ({"code": 403, "status": "PERMISSION_DENIED", "message": "forbidden"}, Outcome.DISABLED),
        ({"code": 401, "status": "UNAUTHENTICATED", "message": "login"}, Outcome.BAD_CREDENTIAL),
        ({"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "slow"}, Outcome.RATE_LIMITED),
    ],
)
@pytest.mark.asyncio
async def test_top_level_json_array_error_body_is_classified(tmp_path, error, expected):
    store = memory_store()
    runtime = await run_session(tmp_path, store, stdout=json.dumps([{"error": error}]), code=1)
    assert await asyncio.wait_for(runtime.turn("first"), 10) == expected
    assert _account_safety.admit(store, "account-a") == (expected != Outcome.DISABLED)
    await runtime.close()


def test_diagnostics_walks_lists_with_bounded_depth():
    from flyte_agent_factory._gemini import _diagnostics

    nested: Any = {"error": {"code": 403}}
    for _ in range(50):
        nested = [nested]
    assert _diagnostics(nested, exit_failed=True) == []
    assert _diagnostics([[{"error": {"code": 403}}]], exit_failed=True) == [(403, '{"code": 403}')]


@pytest.mark.parametrize(
    "diagnostic,seconds",
    [
        ('{"error": {"code": 429, "details": [{"retryDelay": "34s"}]}}', 34.0),
        ('{"retryDelay": "34s"}', 34.0),
        ("RESOURCE_EXHAUSTED. Please retry in 12.5s.", 12.5),
        ("Please retry in 200ms", 1.0),
        ("RESOURCE_EXHAUSTED: retryDelay 99999999s", _account_safety.MAX_LIMIT_S),
        ("RESOURCE_EXHAUSTED", _account_safety.BACKOFF_S),
    ],
)
def test_429_retry_hints_set_the_expiry(diagnostic, seconds):
    assert _account_safety.limit_reset(diagnostic, 1000.0) == 1000.0 + seconds
