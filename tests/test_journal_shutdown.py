"""A blocked journal call must not keep the supervisor process alive."""

import subprocess
import sys
import textwrap

import pytest


@pytest.mark.parametrize("operation", ["snapshot", "transition"])
def test_cancelled_blocked_journal_does_not_hold_process_open(operation):
    script = textwrap.dedent(
        """
        import asyncio
        import threading
        from flyte_agent_factory import _supervise_wait

        entered = threading.Event()
        blocked = threading.Event()

        def wait_forever(*args):
            entered.set()
            blocked.wait()

        async def main():
            lock = asyncio.Lock()
            if OPERATION == "snapshot":
                class Journal:
                    read = staticmethod(wait_forever)
                call = _supervise_wait._read_journal_snapshot_locked(lock, Journal(), [], lambda note: False)
            else:
                call = _supervise_wait._apply_journal_transition(lock, wait_forever)
            task = asyncio.create_task(call)
            while not entered.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        asyncio.run(main())
        """
    ).replace("OPERATION", repr(operation))
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("old_commits_first", [False, True])
async def test_cancelled_transition_can_commit_late_without_repeating_finish(tmp_path, old_commits_first):
    import asyncio
    import threading

    from flyte_agent_factory import _done_journal, _supervise_wait
    from tests.state_git import make_store

    journal = _done_journal.Journal(make_store(tmp_path), "done/late")
    journal.enqueue("first", "DONE first")
    journal.enqueue("second", "DONE second")
    journal.select()
    entered, release, committed = threading.Event(), threading.Event(), threading.Event()
    results = []

    def delayed_finish():
        entered.set()
        release.wait(5)
        try:
            results.append(journal.finish("first", "done"))
        finally:
            committed.set()

    task = asyncio.create_task(_supervise_wait._apply_journal_transition(asyncio.Lock(), delayed_finish))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        # Exercise both orderings of the old call and the restarted supervisor.
        if not old_commits_first:
            following = journal.finish("first", "done")
            assert following is not None and following.id == "second"
        release.set()
        assert await asyncio.to_thread(committed.wait, 5)
        assert len(results) == 1 and results[0] is not None and results[0].id == "second"
        if old_commits_first:
            following = journal.finish("first", "done")
            assert following is not None and following.id == "second"
        state = journal.read()
        assert state.active is not None and state.active.id == "second"
        assert [(r.id, r.outcome) for r in state.terminal] == [("first", "done")]
    finally:
        release.set()


@pytest.mark.asyncio
async def test_cancelled_snapshot_can_enqueue_after_shutdown(tmp_path, monkeypatch):
    import asyncio
    import threading

    from flyte_agent_factory import _done_journal, _supervise_wait
    from tests.state_git import make_store

    journal = _done_journal.Journal(make_store(tmp_path), "done/late-snapshot")
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    enqueue = journal.enqueue

    def delayed_enqueue(ident, note):
        entered.set()
        release.wait(5)
        try:
            return enqueue(ident, note)
        finally:
            completed.set()

    monkeypatch.setattr(journal, "enqueue", delayed_enqueue)
    task = asyncio.create_task(
        _supervise_wait._read_journal_snapshot_locked(
            asyncio.Lock(), journal, [("one", "DONE one")], lambda note: True
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        release.set()
        assert await asyncio.to_thread(completed.wait, 5)
        enqueue("one", "DONE one")
        state = journal.read()
        requests = state.queue + ([state.active] if state.active else []) + state.terminal
        assert [r.id for r in requests] == ["one"]
    finally:
        release.set()


@pytest.mark.asyncio
async def test_transition_retries_the_same_arguments_after_store_failure(monkeypatch):
    import asyncio

    from flyte_agent_factory import _supervise_wait

    calls = []

    def transition(ident, outcome):
        calls.append((ident, outcome))
        if len(calls) == 1:
            raise RuntimeError("store unavailable")
        return "committed"

    async def no_wait(delay):
        assert delay == 1

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    assert (
        await _supervise_wait._apply_journal_transition(asyncio.Lock(), transition, "one", "done")
        == "committed"
    )
    assert calls == [("one", "done"), ("one", "done")]


@pytest.mark.asyncio
async def test_failed_stale_snapshot_retains_records():
    import asyncio

    from flyte_agent_factory import _supervise_wait

    async def failed_snapshot():
        raise RuntimeError("store unavailable")

    task = asyncio.create_task(failed_snapshot())
    await asyncio.wait({task})
    records: list[tuple[str | None, str]] = [("one", "DONE one")]
    assert _supervise_wait._collect_stale_snapshot_records(task, records, lambda note: True) == (records, [])
