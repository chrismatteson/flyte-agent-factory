import pytest

from flyte_agent_factory import _account_safety, _gemini_runtime, _secret_credentials
from flyte_agent_factory._secret_operation_journal import Journal
from tests.test_gemini_runtime import Process
from tests.test_secret_account_lease import FakeAPI, lease
from tests.test_secret_operation_journal import op
from tests.test_secret_operation_journal import stores as stores


async def test_secret_runtime_lifecycle(stores):
    store = stores[0]
    machine = lease(FakeAPI())
    processes = []

    def factory(home, report):
        process = Process(report)
        processes.append(process)
        (home / ".gemini/antigravity-cli/antigravity-oauth-token").write_bytes(b"refreshed")
        return process

    session = _gemini_runtime.open_secret_session(
        store,
        op(),
        Journal(store, cluster="a" * 64),
        machine,
        factory,
        lambda process: process.terminated(),
        containment_proof=lambda process: True,
    )
    assert session is not None
    assert await session.turn("hello") == _gemini_runtime.Outcome.OK
    await session.close()
    assert machine.read().state == "free"
    assert machine.read().value == b"refreshed"


async def test_secret_runtime_missing_containment_retains_ownership(stores):
    store = stores[0]
    machine = lease(FakeAPI())
    session = _gemini_runtime.open_secret_session(
        store,
        op(),
        Journal(store, cluster="a" * 64),
        machine,
        lambda home, report: Process(report),
        lambda process: True,
    )
    assert session is not None
    with pytest.raises(RuntimeError):
        await session.close()
    assert machine.read().state == "held"


def test_secret_runtime_gate_denies_before_acquisition(stores):
    store = stores[0]
    account = op()
    _account_safety.observe(store, account, status=403)
    machine = lease(FakeAPI())
    assert (
        _gemini_runtime.open_secret_session(
            store,
            account,
            Journal(store, cluster="a" * 64),
            machine,
            lambda home, report: Process(report),
            lambda process: True,
        )
        is None
    )
    assert machine.read().state == "free"


async def test_late_report_retains_ownership(stores):
    store = stores[0]
    machine = lease(FakeAPI())
    holder = []

    class LateProcess(Process):
        async def stop(self):
            with pytest.raises(RuntimeError):
                self.report(403, "refusal")

    def factory(home, report):
        holder.append(LateProcess(report))
        return holder[-1]

    session = _gemini_runtime.open_secret_session(
        store,
        op(),
        Journal(store, cluster="a" * 64),
        machine,
        factory,
        lambda process: True,
        containment_proof=lambda process: True,
    )
    assert session is not None
    with pytest.raises(RuntimeError):
        await session.close()
    assert machine.read().state == "held"


def test_uncertain_factory_retains_ownership(stores):
    store = stores[0]
    machine = lease(FakeAPI())

    def factory(home, report):
        raise RuntimeError("unknown spawn")

    with pytest.raises(_gemini_runtime.FactoryError):
        _gemini_runtime.open_secret_session(
            store,
            op(),
            Journal(store, cluster="a" * 64),
            machine,
            factory,
            lambda process: True,
        )
    assert machine.read().state == "held"


def test_secret_runtime_rejects_different_safety_store(stores):
    machine = lease(FakeAPI())
    with pytest.raises(ValueError, match="store"):
        _gemini_runtime.open_secret_session(
            stores[0],
            op(),
            Journal(stores[1], cluster="a" * 64),
            machine,
            lambda home, report: Process(report),
            lambda process: True,
        )
    assert machine.read().state == "free"


def test_prespawn_factory_with_report_retains_ownership(stores):
    store = stores[0]
    machine = lease(FakeAPI())

    def factory(home, report):
        report(403, "refusal")
        raise _gemini_runtime.PreSpawnError()

    with pytest.raises(_gemini_runtime.FactoryError):
        _gemini_runtime.open_secret_session(
            store,
            op(),
            Journal(store, cluster="a" * 64),
            machine,
            factory,
            lambda process: True,
        )
    assert machine.read().state == "held"


async def test_late_refusal_still_disables_account(stores):
    store = stores[0]
    account = op()
    machine = lease(FakeAPI())
    processes = []

    def factory(home, report):
        processes.append(Process(report))
        return processes[-1]

    session = _gemini_runtime.open_secret_session(
        store,
        account,
        Journal(store, cluster="a" * 64),
        machine,
        factory,
        lambda process: True,
        containment_proof=lambda process: True,
    )
    assert session is not None
    await session.close()
    with pytest.raises(RuntimeError, match="closed"):
        processes[0].report(403, "refusal")
    assert not _account_safety.admit(store, account)


async def test_concurrent_turns_recheck_account_safety(stores):
    import asyncio

    store = stores[0]
    machine = lease(FakeAPI())
    entered = asyncio.Event()
    proceed = asyncio.Event()
    processes = []

    class RefusingProcess(Process):
        async def wait(self):
            entered.set()
            await proceed.wait()
            self.report(403, "refusal")
            return 0

    def factory(home, report):
        processes.append(RefusingProcess(report))
        return processes[-1]

    session = _gemini_runtime.open_secret_session(
        store,
        op(),
        Journal(store, cluster="a" * 64),
        machine,
        factory,
        lambda process: True,
        containment_proof=lambda process: True,
    )
    assert session is not None
    first = asyncio.create_task(session.turn("first"))
    await entered.wait()
    second = asyncio.create_task(session.turn("second"))
    proceed.set()
    assert await first == _gemini_runtime.Outcome.DISABLED
    assert await second == _gemini_runtime.Outcome.DISABLED
    assert processes[0].submissions == 1
    await session.close()
    assert machine.read().state == "free"


async def test_cancelled_secret_turn_retains_lease(stores):
    import asyncio

    store = stores[0]
    machine = lease(FakeAPI())
    entered = asyncio.Event()

    class WaitingProcess(Process):
        async def wait(self):
            entered.set()
            await asyncio.Event().wait()
            return 0

    session = _gemini_runtime.open_secret_session(
        store,
        op(),
        Journal(store, cluster="a" * 64),
        machine,
        lambda home, report: WaitingProcess(report),
        lambda process: True,
        containment_proof=lambda process: True,
    )
    assert session is not None
    turn = asyncio.create_task(session.turn("first"))
    await entered.wait()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    with pytest.raises(RuntimeError, match="recovery"):
        await session.close()
    assert machine.read().state == "held"


async def test_secret_runtime_with_fake_cli(stores, tmp_path):
    import os

    from flyte_agent_factory._gemini import GeminiProcess

    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import os\n"
        "from pathlib import Path\n"
        "token = Path(os.environ['HOME']) / '.gemini/antigravity-cli/antigravity-oauth-token'\n"
        "token.write_bytes(b'fake-refreshed-token')\n"
        'print(\'{"event":"result","result":{"status":"SUCCESS","response":"done"}}\')\n'
    )
    cli.chmod(0o755)
    store = stores[0]
    machine = lease(FakeAPI())
    homes = []

    def factory(home, report):
        homes.append(home)
        return GeminiProcess(
            cwd=tmp_path,
            env={**os.environ, "HOME": str(home)},
            command=str(cli),
            pending_file=tmp_path / "pending.json",
            report=report,
        )

    session = _gemini_runtime.open_secret_session(
        store,
        op(),
        Journal(store, cluster="a" * 64),
        machine,
        factory,
        lambda process: process.terminated(),
        containment_proof=lambda process: True,
    )
    assert session is not None
    assert await session.turn("hello") == _gemini_runtime.Outcome.OK
    await session.close()
    assert machine.read().state == "free"
    assert machine.read().value == b"fake-refreshed-token"
    assert not homes[0].exists()


def test_prespawn_failure_without_callback_proof_retains_ownership(stores):
    store = stores[0]
    machine = lease(FakeAPI())

    def factory(home, report):
        raise _gemini_runtime.PreSpawnError()

    with pytest.raises(_gemini_runtime.FactoryError):
        _gemini_runtime.open_secret_session(
            store,
            op(),
            Journal(store, cluster="a" * 64),
            machine,
            factory,
            lambda process: True,
        )
    assert machine.read().state == "held"


async def test_cancelled_close_before_stop_retains_ownership(stores):
    import asyncio

    store = stores[0]
    machine = lease(FakeAPI())
    entered = asyncio.Event()
    proceed = asyncio.Event()

    class WaitingStop(Process):
        async def stop(self):
            entered.set()
            await proceed.wait()

    session = _gemini_runtime.open_secret_session(
        store,
        op(),
        Journal(store, cluster="a" * 64),
        machine,
        lambda home, report: WaitingStop(report),
        lambda process: True,
        containment_proof=lambda process: True,
    )
    assert session is not None
    close = asyncio.create_task(session.close())
    await entered.wait()
    close.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close
    proceed.set()
    with pytest.raises(RuntimeError, match="recovery"):
        await session.close()
    assert machine.read().state == "held"


def test_concurrent_secret_session_admission(stores):
    import asyncio
    import threading

    machine = lease(FakeAPI())
    account = op()
    barrier = threading.Barrier(2)
    outcomes = []

    def open_one(store):
        barrier.wait()
        try:
            outcomes.append(
                _gemini_runtime.open_secret_session(
                    store,
                    account,
                    Journal(store, cluster="a" * 64),
                    machine,
                    lambda home, report: Process(report),
                    lambda process: True,
                    containment_proof=lambda process: True,
                )
            )
        except RuntimeError:
            outcomes.append(None)

    threads = [threading.Thread(target=open_one, args=(store,)) for store in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    sessions = [session for session in outcomes if session is not None]
    assert len(sessions) == 1
    asyncio.run(sessions[0].close())
    assert machine.read().state == "free"


async def test_lease_loss_stops_running_turn_and_refuses_another(stores):
    import asyncio

    store = stores[0]
    machine = lease(FakeAPI())
    started = asyncio.Event()

    class Running(Process):
        async def wait(self):
            started.set()
            await asyncio.Event().wait()

    session = _gemini_runtime.open_secret_session(
        store,
        op(),
        Journal(store, cluster="a" * 64),
        machine,
        lambda home, report: Running(report),
        lambda process: process.terminated(),
        containment_proof=lambda process: True,
    )
    assert session is not None
    assert isinstance(session._credentials, _secret_credentials.Credentials)
    assert isinstance(session._process, Running)
    task = asyncio.create_task(session.turn("first"))
    await started.wait()
    session._credentials.lease_lost.set()
    assert await asyncio.wait_for(task, 2) == _gemini_runtime.Outcome.LEASE_LOST
    assert session._process.stops == 1
    assert await session.turn("again") == _gemini_runtime.Outcome.LEASE_LOST
    assert session._process.submissions == 1
    assert _account_safety.admit(store, op())
    await session.close()


async def test_missed_renewal_stops_before_expiry(stores):
    import asyncio

    from flyte_agent_factory._secret_account_lease import LEASE_TTL_SECONDS

    store = stores[0]
    session = _gemini_runtime.open_secret_session(
        store,
        op(),
        Journal(store, cluster="a" * 64),
        lease(FakeAPI()),
        lambda home, report: Process(report),
        lambda process: process.terminated(),
        containment_proof=lambda process: True,
    )
    assert session is not None
    credentials = session._credentials
    assert isinstance(credentials, _secret_credentials.Credentials)
    # The renewal is missed: stop the real heartbeat so a slow run cannot renew at the advanced clock.
    credentials._beat_stop.set()
    assert credentials._beat_thread is not None
    credentials._beat_thread.join()
    # An exact clock: a real monotonic reading plus 240 can subtract back to 239.999..., missing the boundary.
    now = 1_000_000.0
    credentials._last_renewal = now
    credentials._clock = lambda: now
    session.start_watchdog()
    await asyncio.sleep(0)
    assert not session.lease_unconfirmed()
    now += LEASE_TTL_SECONDS - 60
    assert session.lease_unconfirmed()
    assert await session.turn("late") == _gemini_runtime.Outcome.LEASE_LOST
    assert isinstance(session._process, Process)
    assert session._process.submissions == 0
    await session.close()


async def test_recent_renewal_keeps_session_available(stores):
    from flyte_agent_factory._secret_account_lease import HEARTBEAT_SECONDS, LEASE_TTL_SECONDS

    store = stores[0]
    session = _gemini_runtime.open_secret_session(
        store,
        op(),
        Journal(store, cluster="a" * 64),
        lease(FakeAPI()),
        lambda home, report: Process(report),
        lambda process: process.terminated(),
        containment_proof=lambda process: True,
    )
    assert session is not None
    credentials = session._credentials
    assert isinstance(credentials, _secret_credentials.Credentials)
    now = credentials._last_renewal + LEASE_TTL_SECONDS - HEARTBEAT_SECONDS - 1
    credentials._clock = lambda: now
    assert not session.lease_unconfirmed()
    credentials._last_renewal = now
    now += HEARTBEAT_SECONDS
    assert await session.turn("healthy") == _gemini_runtime.Outcome.OK
    await session.close()
