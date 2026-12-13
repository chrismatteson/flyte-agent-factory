import asyncio
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from flyte_agent_factory import _account_lease, _account_safety, _gemini_runtime, _state_bucket


@pytest.fixture
def store():
    return _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))


class Process:
    def __init__(self, report, diagnostic=None):
        self.report = report
        self.diagnostic = diagnostic
        self.running = False
        self.stops = 0
        self.submissions = 0

    async def submit(self, text, *, label=""):
        self.running = True
        self.submissions += 1
        return True

    async def start_accepted(self):
        self.running = True
        self.submissions += 1
        return True

    async def wait(self):
        if self.diagnostic:
            self.report(*self.diagnostic)
        self.running = False
        return 0

    async def stop(self):
        self.stops += 1
        self.running = False

    def terminated(self):
        return not self.running

    def reports_quiescent(self):
        return True


def open_runtime(
    store, diagnostic=None, write=lambda secret: None, stopped=lambda process: not process.running
):
    processes = []

    def factory(home, report):
        process = Process(report, diagnostic)
        processes.append(process)
        return process

    runtime = _gemini_runtime.open_session(
        store, "account-a", lambda: b"secret", write, factory, stopped, containment_proof=lambda process: True
    )
    return runtime, processes


async def test_exclusive_session_and_close(store):
    runtime, processes = open_runtime(store)
    assert runtime is not None
    assert open_runtime(store)[0] is None
    assert await runtime.turn("hello") == _gemini_runtime.Outcome.OK
    await runtime.close()
    assert processes[0].stops == 1
    assert _account_lease.acquire(store, "account-a") is not None


async def test_refusal_stops_and_blocks_later_turn(store):
    runtime, processes = open_runtime(store, (403, "private diagnostic"))
    assert await runtime.turn("hello") == _gemini_runtime.Outcome.DISABLED
    assert processes[0].stops == 1
    assert await runtime.turn("again") == _gemini_runtime.Outcome.DISABLED
    assert processes[0].submissions == 1
    assert not _account_safety.admit(store, "account-a")
    await runtime.close()
    assert open_runtime(store)[0] is None


async def test_rate_limit_is_distinct(store):
    runtime, _ = open_runtime(store, (429, "private diagnostic"))
    assert await runtime.turn("hello") == _gemini_runtime.Outcome.RATE_LIMITED
    assert _account_safety.admit(store, "account-a")
    await runtime.close()


async def test_failed_write_keeps_lease_and_blocks_use(store):
    def fail(secret):
        raise OSError("write failed")

    runtime, _ = open_runtime(store, write=fail)
    with pytest.raises(OSError):
        await runtime.close()
    with pytest.raises(RuntimeError):
        await runtime.turn("again")
    assert _account_lease.acquire(store, "account-a") is None


async def test_unconfirmed_stop_keeps_lease(store):
    runtime, _ = open_runtime(store, stopped=lambda process: False)
    with pytest.raises(RuntimeError):
        await runtime.close()
    assert _account_lease.acquire(store, "account-a") is None


async def test_serializes_turns_and_rechecks_stop(store):
    runtime, processes = open_runtime(store)
    _account_safety.observe(store, "account-a", status=403)
    assert tuple(await asyncio.gather(runtime.turn("one"), runtime.turn("two"))) == (
        _gemini_runtime.Outcome.DISABLED,
        _gemini_runtime.Outcome.DISABLED,
    )
    assert processes[0].submissions == 0
    await runtime.close()


def test_racing_admission(store):
    with ThreadPoolExecutor(max_workers=2) as pool:
        sessions = list(pool.map(lambda _: open_runtime(store)[0], range(2)))
    assert sum(session is not None for session in sessions) == 1
    asyncio.run(next(session for session in sessions if session is not None).close())


@pytest.mark.parametrize(
    "diagnostic", ["PERMISSION_DENIED", "disabled for violation of the terms of service"]
)
async def test_confirmed_diagnostics_disable(store, diagnostic):
    runtime, _ = open_runtime(store, (None, diagnostic))
    assert await runtime.turn("hello") == _gemini_runtime.Outcome.DISABLED
    await runtime.close()


async def test_observation_failure_retains_lease(store, monkeypatch):
    # A 403 whose durable write fails is handled as a refusal instead (test_gemini_refusal_integration.py);
    # any other unrecordable observation still fails the session for operator recovery.
    runtime, processes = open_runtime(store, (429, "private diagnostic"))

    def fail(*args, **kwargs):
        raise OSError("store failed")

    monkeypatch.setattr(_account_safety, "observe", fail)
    with pytest.raises(OSError):
        await runtime.turn("hello")
    with pytest.raises(RuntimeError):
        await runtime.close()
    assert processes[0].stops == 1
    assert _account_lease.acquire(store, "account-a") is None


async def test_cancelled_turn_stops_process_and_releases_lease(store):
    runtime, processes = open_runtime(store)
    entered = asyncio.Event()

    async def wait():
        entered.set()
        await asyncio.Event().wait()

    processes[0].wait = wait
    turn = asyncio.create_task(runtime.turn("hello"))
    await entered.wait()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    assert processes[0].stops == 1
    await runtime.close()
    assert _account_lease.acquire(store, "account-a") is not None


async def test_refusal_interrupts_hung_wait(store):
    runtime, processes = open_runtime(store)

    async def wait():
        processes[0].report(403, "refused")
        await asyncio.Event().wait()

    processes[0].wait = wait
    assert await asyncio.wait_for(runtime.turn("hello"), 1) == _gemini_runtime.Outcome.DISABLED
    await runtime.close()


async def test_close_interrupts_hung_turn(store):
    runtime, processes = open_runtime(store)
    entered = asyncio.Event()

    async def wait():
        entered.set()
        await asyncio.Event().wait()

    processes[0].wait = wait
    turn = asyncio.create_task(runtime.turn("hello"))
    await entered.wait()
    await asyncio.wait_for(runtime.close(), 1)
    with pytest.raises(asyncio.CancelledError):
        await turn
    assert _account_lease.acquire(store, "account-a") is not None


def test_factory_failure_exposes_recovery_handle(store):
    def factory(home, report):
        raise ValueError("factory failed")

    with pytest.raises(_gemini_runtime.FactoryError) as error:
        _gemini_runtime.open_session(
            store,
            "account-a",
            lambda: b"secret",
            lambda secret: None,
            factory,
            lambda p: True,
            containment_proof=lambda process: True,
        )
    assert isinstance(error.value.__context__, ValueError)
    assert error.value.credentials.home.exists()
    assert _account_lease.acquire(store, "account-a") is None
    error.value.credentials.close(lambda: True, lambda secret: None)


@pytest.mark.parametrize("method", ["submit", "wait"])
async def test_operation_failure_stops_process(store, method):
    runtime, processes = open_runtime(store)

    async def fail(*args, **kwargs):
        raise OSError("process error")

    setattr(processes[0], method, fail)
    with pytest.raises(OSError, match="process error"):
        await runtime.turn("hello")
    assert processes[0].stops == 1
    with pytest.raises(RuntimeError):
        await runtime.close()
    assert _account_lease.acquire(store, "account-a") is None


async def test_cancelled_close_does_not_cancel_stop(store):
    runtime, processes = open_runtime(store)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def stop():
        entered.set()
        await release.wait()
        processes[0].running = False

    processes[0].stop = stop
    close = asyncio.create_task(runtime.close())
    await entered.wait()
    close.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close
    assert _account_lease.acquire(store, "account-a") is None
    release.set()
    await runtime.close()
    assert _account_lease.acquire(store, "account-a") is not None


async def test_process_group_must_be_gone_before_persistence(store):
    writes: list[bytes] = []
    runtime, processes = open_runtime(store, write=writes.append)
    processes[0].terminated = lambda: False
    with pytest.raises(RuntimeError, match="termination"):
        await runtime.close()
    assert writes == []
    assert _account_lease.acquire(store, "account-a") is None


async def test_cancelled_spawn_waits_for_operation_before_close(store):
    writes: list[bytes] = []
    runtime, processes = open_runtime(store, write=writes.append)
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def submit(text, *, label=""):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await finish.wait()
        return True

    processes[0].submit = submit
    turn = asyncio.create_task(runtime.turn("hello"))
    await entered.wait()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    close = asyncio.create_task(runtime.close())
    await asyncio.sleep(0)
    assert not close.done()
    assert writes == []
    assert _account_lease.acquire(store, "account-a") is None
    finish.set()
    await close
    assert writes == [b"secret"]
    assert _account_lease.acquire(store, "account-a") is not None


async def test_repeated_cancelled_close_finishes_cleanup(store):
    writes: list[bytes] = []
    runtime, processes = open_runtime(store, write=writes.append)
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def stop():
        entered.set()
        await finish.wait()
        processes[0].running = False

    processes[0].stop = stop
    for _ in range(2):
        close = asyncio.create_task(runtime.close())
        await entered.wait()
        close.cancel()
        with pytest.raises(asyncio.CancelledError):
            await close
        assert _account_lease.acquire(store, "account-a") is None
    finish.set()
    await runtime.close()
    await runtime.close()
    assert writes == [b"secret"]
    assert _account_lease.acquire(store, "account-a") is not None


def test_definite_pre_spawn_factory_failure_releases_lease(store):
    homes = []
    writes: list[bytes] = []

    def factory(home, report):
        homes.append(home)
        raise _gemini_runtime.PreSpawnError("construction failed")

    with pytest.raises(_gemini_runtime.PreSpawnError):
        _gemini_runtime.open_session(
            store,
            "account-a",
            lambda: b"secret",
            writes.append,
            factory,
            lambda p: True,
            containment_proof=lambda process: True,
        )
    assert not homes[0].exists()
    assert writes == [b"secret"]
    assert _account_lease.acquire(store, "account-a") is not None


async def test_cancelled_turn_unconfirmed_termination_keeps_lease(store):
    writes: list[bytes] = []
    runtime, processes = open_runtime(store, write=writes.append, stopped=lambda process: False)
    entered = asyncio.Event()

    async def wait():
        entered.set()
        await asyncio.Event().wait()

    processes[0].wait = wait
    turn = asyncio.create_task(runtime.turn("hello"))
    await entered.wait()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    with pytest.raises(RuntimeError, match="termination"):
        await runtime.close()
    assert writes == []
    assert _account_lease.acquire(store, "account-a") is None


def test_pre_spawn_cleanup_failure_exposes_recovery_handle(store):
    def factory(home, report):
        raise _gemini_runtime.PreSpawnError("private detail")

    def fail(secret):
        raise OSError("private detail")

    with pytest.raises(_gemini_runtime.FactoryError) as error:
        _gemini_runtime.open_session(
            store,
            "account-a",
            lambda: b"secret",
            fail,
            factory,
            lambda p: True,
            containment_proof=lambda process: True,
        )
    assert error.value.credentials.home.exists()
    assert _account_lease.acquire(store, "account-a") is None


async def test_late_spawn_after_stop_does_not_release_lease(store):
    writes: list[bytes] = []
    runtime, processes = open_runtime(store, write=writes.append)
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def submit(text, *, label=""):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await finish.wait()
        processes[0].running = True
        return True

    processes[0].submit = submit
    turn = asyncio.create_task(runtime.turn("hello"))
    await entered.wait()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    close = asyncio.create_task(runtime.close())
    finish.set()
    with pytest.raises(RuntimeError, match="termination"):
        await close
    assert writes == []
    assert _account_lease.acquire(store, "account-a") is None


async def test_failed_containment_proof_keeps_lease(store):
    writes: list[bytes] = []
    runtime = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        writes.append,
        lambda home, report: Process(report),
        lambda process: True,
        containment_proof=lambda process: False,
    )
    assert runtime is not None
    with pytest.raises(RuntimeError, match="termination"):
        await runtime.close()
    assert writes == []
    assert _account_lease.acquire(store, "account-a") is None


async def test_late_report_during_stop_retains_lease(store):
    writes: list[bytes] = []
    runtime, processes = open_runtime(store, write=writes.append)
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def stop():
        entered.set()
        await finish.wait()

    processes[0].stop = stop
    close = asyncio.create_task(runtime.close())
    await entered.wait()
    with pytest.raises(RuntimeError, match="closed"):
        processes[0].report(403, "late")
    finish.set()
    with pytest.raises(RuntimeError, match="recovery"):
        await close
    assert writes == []
    assert _account_lease.acquire(store, "account-a") is None


async def test_close_waits_for_admitted_queue_write(store):
    runtime, _ = open_runtime(store)
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def write():
        async with runtime.admit_action():
            entered.set()
            await finish.wait()

    action = asyncio.create_task(write())
    await entered.wait()
    close = asyncio.create_task(runtime.close())
    await asyncio.sleep(0)
    assert not close.done()
    with pytest.raises(RuntimeError, match="unavailable"):
        async with runtime.admit_action():
            pass
    finish.set()
    await action
    await close


async def test_close_drains_callback_started_before_close(store, monkeypatch):
    import threading

    writes: list[bytes] = []
    runtime, processes = open_runtime(store, write=writes.append)
    entered = threading.Event()
    finish = threading.Event()
    observe = _account_safety.observe

    def paused(*args, **kwargs):
        entered.set()
        finish.wait()
        observe(*args, **kwargs)

    monkeypatch.setattr(_account_safety, "observe", paused)
    report = asyncio.create_task(asyncio.to_thread(processes[0].report, 429, "limited"))
    await asyncio.to_thread(entered.wait)
    close = asyncio.create_task(runtime.close())
    await asyncio.sleep(0)
    assert not close.done()
    assert writes == []
    finish.set()
    await report
    await close
    assert writes == [b"secret"]


async def test_unknown_report_producer_retains_lease(store):
    writes: list[bytes] = []
    runtime, processes = open_runtime(store, write=writes.append)
    processes[0].reports_quiescent = None
    with pytest.raises(RuntimeError, match="report producer"):
        await runtime.close()
    assert writes == []
    assert _account_lease.acquire(store, "account-a") is None
    with pytest.raises(RuntimeError, match="closed"):
        processes[0].report(403, "late")


async def test_close_waits_for_cancellation_resistant_action(store):
    writes: list[bytes] = []
    runtime, _ = open_runtime(store, write=writes.append)
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()

    async def action():
        async with runtime.admit_action():
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()

    task = asyncio.create_task(action())
    await entered.wait()
    task.cancel()
    await cancelled.wait()
    close = asyncio.create_task(runtime.close())
    await asyncio.sleep(0)
    assert not close.done()
    assert writes == []
    assert _account_lease.acquire(store, "account-a") is None
    release.set()
    await task
    await close
    assert writes == [b"secret"]


async def test_close_waits_for_outer_nested_admission(store):
    runtime, processes = open_runtime(store)
    stopped = asyncio.Event()

    async def stop():
        stopped.set()

    processes[0].stop = stop
    entered = asyncio.Event()
    release = asyncio.Event()

    async def action():
        async with runtime.admit_action():
            async with runtime.admit_action():
                pass
            entered.set()
            await release.wait()

    task = asyncio.create_task(action())
    await entered.wait()
    assert task in runtime._actions
    close = asyncio.create_task(runtime.close())
    await stopped.wait()
    await asyncio.sleep(0)
    assert not close.done()
    release.set()
    await task
    await close


async def test_report_during_stop_is_observed_before_producer_quiesces(store):
    runtime, processes = open_runtime(store)
    process = processes[0]
    process.running = True

    async def stop():
        process.report(403, "refusal during stop")
        process.running = False

    process.stop = stop
    process.reports_quiescent = lambda: not process.running
    await runtime.close()
    assert not _account_safety.admit(store, "account-a")


async def test_shared_rate_limit_blocks_an_open_session_until_expiry(store, monkeypatch):
    runtime, processes = open_runtime(store)
    now = 1000.0
    monkeypatch.setattr(time, "time", lambda: now)
    _account_safety.observe(store, "account-a", status=429, now=now)
    assert await runtime.turn("blocked") == _gemini_runtime.Outcome.RATE_LIMITED
    assert processes[0].submissions == 0
    now += _account_safety.BACKOFF_S + 1
    assert await runtime.turn("after reset") == _gemini_runtime.Outcome.OK
    assert processes[0].submissions == 1
    await runtime.close()
