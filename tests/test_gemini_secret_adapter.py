import asyncio
import json
import shutil
import threading
from pathlib import Path

import pytest

from flyte_agent_factory import _account_safety, _gemini, _gemini_runtime
from flyte_agent_factory._secret_account_lease import LeaseError
from flyte_agent_factory._secret_operation_journal import Journal, JournalError
from tests.test_secret_account_lease import FakeAPI, lease
from tests.test_secret_operation_journal import op
from tests.test_secret_operation_journal import stores as stores


@pytest.fixture
def setup_adapter(tmp_path, monkeypatch, stores):
    from flyte_agent_factory import _session_config

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path / "state")
    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "p = Path(os.environ['HOME']) / '.gemini/antigravity-cli/antigravity-oauth-token'\n"
        "p.write_bytes(b'refreshed')\n"
        "prompt = sys.argv[sys.argv.index('-p') + 1]\n"
        "result = {'status': 'ERROR', 'error': {'code': 403}} if prompt == 'refuse' else "
        "{'status': 'SUCCESS', 'response': 'done'}\n"
        "print(json.dumps({'event': 'result', 'result': result}), flush=True)\n"
    )
    cli.chmod(0o755)
    original = _gemini.GeminiProcess

    def factory(**kwargs):
        kwargs["command"] = str(cli)
        return original(**kwargs)

    monkeypatch.setattr(_gemini, "GeminiProcess", factory)
    api = FakeAPI()
    machine = lease(api)
    account = op()
    store = stores[0]
    authority = (store, account, Journal(store, cluster="a" * 64), machine)
    return api, machine, authority


def QUEUED(text, timeout):
    """Queue the owner alert; the unqueued case is test_startup_refusal_without_queued_alert_fails_closed."""
    return "alert-id"


async def start(adapter):
    return await adapter.start(
        candidates=[], timeline=None, model="", effort="", grant_env={}, stop=asyncio.Event()
    )


async def test_coordinator_and_worker_use_secret_authority(setup_adapter, tmp_path):
    _, machine, authority = setup_adapter
    adapter = _gemini.GeminiAdapter(secret_authority=authority, containment_proof=lambda process: True)
    process = await start(adapter)
    home = process.env["HOME"]
    assert await adapter.send(process, "hello")
    await adapter._tasks[process]
    assert process.last_message == "done"
    assert json.loads(process._pending_file.read_text()) == []
    await adapter.stop(process)
    assert not Path(home).exists()
    assert machine.read().value == b"refreshed"
    assert machine.read().state == "free"
    session = adapter._open_worker_session(
        lambda home, report: _gemini.GeminiProcess(
            cwd=tmp_path, env={"HOME": str(home)}, pending_file=tmp_path / "worker", report=report
        )
    )
    assert session is not None
    await session.close()
    assert machine.read().state == "free"


async def test_failed_acquisition_does_not_create_process(setup_adapter):
    api, machine, authority = setup_adapter
    api.lose_response = True
    adapter = _gemini.GeminiAdapter(secret_authority=authority)
    with pytest.raises(LeaseError):
        await start(adapter)
    assert not adapter._sessions
    assert machine.read().state == "held"
    assert len(authority[2].pending()) == 1


async def test_missing_containment_keeps_secret_held(setup_adapter):
    _, machine, authority = setup_adapter
    adapter = _gemini.GeminiAdapter(secret_authority=authority)
    process = await start(adapter)
    with pytest.raises(LeaseError):
        await adapter.stop(process)
    assert machine.read().state == "held"
    shutil.rmtree(process.env["HOME"])


async def test_refusal_disables_canonical_account(setup_adapter):
    _, machine, authority = setup_adapter
    adapter = _gemini.GeminiAdapter(
        secret_authority=authority, containment_proof=lambda process: True, notify_owner=QUEUED
    )
    process = await start(adapter)
    assert await adapter.send(process, "refuse")
    await adapter._tasks[process]
    assert not _account_safety.admit(authority[0], authority[1])
    assert not await adapter.send(process, "later")
    await adapter.stop(process)
    assert machine.read().state == "free"
    with pytest.raises(RuntimeError, match="admission denied"):
        await start(adapter)


def test_conflicting_and_invalid_authority_rejected(setup_adapter, stores):
    _, _, authority = setup_adapter
    with pytest.raises(ValueError):
        _gemini.GeminiAdapter((stores[0], "old", lambda: b"x", lambda _: None), secret_authority=authority)
    with pytest.raises((TypeError, ValueError)):
        _gemini.GeminiAdapter(
            secret_authority=(authority[0], authority[1], Journal(stores[1], cluster="a" * 64), authority[3])
        )
    with pytest.raises((TypeError, ValueError)):
        _gemini.GeminiAdapter(secret_authority=(authority[0], "invalid", authority[2], authority[3]))


def test_concurrent_adapter_acquisition(stores):
    machine = lease(FakeAPI())
    account = op()
    acquired = threading.Event()
    observed = threading.Barrier(2)
    original_read = machine.read
    results = []

    def read():
        snapshot = original_read()
        if threading.current_thread().name in ("first", "second"):
            observed.wait()
            if threading.current_thread().name == "second":
                acquired.wait()
        return snapshot

    machine.read = read

    def run(store, first):
        adapter = _gemini.GeminiAdapter(
            secret_authority=(store, account, Journal(store, cluster="a" * 64), machine),
            containment_proof=lambda process: True,
        )
        try:
            session = adapter._open_worker_session(
                lambda home, report: _gemini.GeminiProcess(
                    cwd=home, env={}, pending_file=home / "pending", report=report
                )
            )
            results.append(session)
        except (LeaseError, RuntimeError, JournalError):
            results.append(None)
        finally:
            if first:
                acquired.set()

    threads = [
        threading.Thread(target=run, args=(store, index == 0), name="first" if index == 0 else "second")
        for index, store in enumerate(stores)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [result for result in results if result is not None]
    assert len(winners) == 1
    asyncio.run(winners[0].close())
    assert machine.read().state == "free"


def test_stale_free_observation_does_not_strand_winner(stores):
    machine = lease(FakeAPI())
    snapshot = machine.read()
    account = op()
    first = Journal(stores[0], cluster="a" * 64)
    second = Journal(stores[1], cluster="a" * 64)
    held = first.acquire(account, machine, snapshot, op())
    with pytest.raises(JournalError):
        second.acquire(account, machine, snapshot, op())
    assert not first.pending()
    fenced = first.fence(account, machine, held, op())
    first.finish(
        account,
        machine,
        fenced,
        lambda: True,
        lambda value: value,
        op(),
        op(),
        persist_operation=op(),
        cleanup=lambda: None,
    )
    assert machine.read().state == "free"


@pytest.mark.parametrize("interrupt", ["cancel", "late_report"])
async def test_interrupted_close_retains_secret(setup_adapter, interrupt, monkeypatch):
    from tests.test_gemini_runtime import Process

    _, machine, authority = setup_adapter
    adapter = _gemini.GeminiAdapter(secret_authority=authority, containment_proof=lambda process: True)
    processes = []

    def factory(home, report):
        process = Process(report)
        processes.append(process)
        return process

    session = adapter._open_worker_session(factory)
    assert session is not None
    entered, release = asyncio.Event(), asyncio.Event()

    async def stop():
        entered.set()
        await release.wait()

    monkeypatch.setattr(processes[0], "stop", stop)
    close = asyncio.create_task(session.close())
    await entered.wait()
    if interrupt == "cancel":
        close.cancel()
        with pytest.raises(asyncio.CancelledError):
            await close
    else:
        with pytest.raises(RuntimeError, match="closed"):
            processes[0].report(403, "late")
    release.set()
    with pytest.raises(RuntimeError, match="recovery"):
        if interrupt == "cancel":
            await session.close()
        else:
            await close
    assert machine.read().state == "held"
    assert session._credentials.home.exists()
    shutil.rmtree(session._credentials.home)


async def test_rebootstrap_replaces_bad_credential_but_not_disabled_account(setup_adapter):
    from tests.test_secret_account_lease import enc

    api, _, authority = setup_adapter
    store, account = authority[:2]
    adapter = _gemini.GeminiAdapter(
        secret_authority=authority, containment_proof=lambda process: True, notify_owner=QUEUED
    )
    _account_safety.observe(store, account, status=401, credential=b"initial")
    with pytest.raises(_gemini.GeminiUnavailable):
        await start(adapter)
    assert _account_safety.credential_bad(store, account)
    api.secret["data"]["credential"] = enc("new")
    process = await start(adapter)
    assert not _account_safety.credential_bad(store, account)
    await adapter.stop(process)
    _account_safety.observe(store, account, status=403)
    api.secret["data"]["credential"] = enc("another")
    with pytest.raises(_gemini.GeminiUnavailable):
        await start(adapter)


async def test_start_rate_limit_carries_account_reset(setup_adapter):
    _, _, authority = setup_adapter
    store, account = authority[:2]
    _account_safety.observe(store, account, status=429)
    expected = _account_safety.limited_until(store, account)
    adapter = _gemini.GeminiAdapter(secret_authority=authority)
    with pytest.raises(_gemini.GeminiUnavailable) as refusal:
        await start(adapter)
    assert refusal.value.outcome == _gemini_runtime.Outcome.RATE_LIMITED
    assert refusal.value.retry_at == expected


async def test_refreshed_refused_login_requires_explicit_clear(setup_adapter, tmp_path, capsys, caplog):
    from tests.test_secret_account_lease import enc

    api, machine, authority = setup_adapter
    store, account = authority[:2]
    cli = tmp_path / "agy"
    cli.write_text(cli.read_text().replace("'code': 403", "'code': 401"))
    adapter = _gemini.GeminiAdapter(
        secret_authority=authority, containment_proof=lambda process: True, notify_owner=QUEUED
    )
    process = await start(adapter)
    assert await adapter.send(process, "refuse")
    await adapter._tasks[process]
    assert _account_safety.credential_bad(store, account)
    assert not await adapter.send(process, "later")
    await adapter.stop(process)
    assert machine.read().state == "free"
    assert machine.read().value == b"refreshed"
    with pytest.raises(_gemini.GeminiUnavailable, match="re-bootstrap"):
        await start(adapter)
    api.secret["data"]["credential"] = enc("different")
    with pytest.raises(_gemini.GeminiUnavailable, match="re-bootstrap"):
        await start(adapter)
    assert _account_safety.credential_bad(store, account)
    _account_safety.clear_credential(store, account)
    fresh = await start(adapter)
    await adapter.stop(fresh)
    output = capsys.readouterr()
    for value in ("initial", "refreshed", "different"):
        assert value not in output.out + output.err + caplog.text


async def test_failed_owner_alert_keeps_refused_secret_lease_closed(setup_adapter, monkeypatch):
    _, machine, authority = setup_adapter
    monkeypatch.setenv("AGENT_FACTORY_ENGINE_FALLBACK", "allow")
    calls = []

    def notify(text, timeout):
        raise OSError("private notification detail")

    async def fallback():
        calls.append("fallback")
        return "answer"

    adapter = _gemini.GeminiAdapter(
        secret_authority=authority,
        containment_proof=lambda process: True,
        notify_owner=notify,
        fallbacks={"claude": fallback},
    )
    process = await start(adapter)
    assert await adapter.send(process, "refuse")
    await adapter._tasks[process]
    assert calls == []
    assert process.coordinator_refusal is None
    assert process.failure_reason == "Gemini owner alert failed; operator action required"
    assert machine.read().state == "held"
    assert not _account_safety.admit(*authority[:2])
    await adapter.stop(process)


@pytest.mark.asyncio
async def test_any_notifier_exception_is_an_alert_failure_without_its_message(
    setup_adapter, monkeypatch, capsys
):
    _, machine, authority = setup_adapter
    monkeypatch.setenv("AGENT_FACTORY_ENGINE_FALLBACK", "allow")
    calls = []

    def notify(text, timeout):
        raise RuntimeError("boom secret=xyz")

    async def fallback():
        calls.append("fallback")
        return "answer"

    adapter = _gemini.GeminiAdapter(
        secret_authority=authority,
        containment_proof=lambda process: True,
        notify_owner=notify,
        fallbacks={"claude": fallback},
    )
    process = await start(adapter)
    assert await adapter.send(process, "refuse")
    await adapter._tasks[process]
    assert calls == []
    assert process.failure_reason == "Gemini owner alert failed; operator action required"
    assert not _account_safety.admit(*authority[:2])
    captured = capsys.readouterr()
    assert "xyz" not in captured.out + captured.err
    assert "RuntimeError" in captured.out + captured.err
    await adapter.stop(process)
