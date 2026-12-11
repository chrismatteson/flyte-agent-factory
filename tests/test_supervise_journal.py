"""The supervisor consumes durable DONE requests independently of transient notes."""

import asyncio

from flyte_agent_factory import _done_journal, _supervise
from flyte_agent_factory._supervise_support import _run_declared_checks as real_declared_checks
from tests import test_release
from tests.state_git import make_store
from tests.test_release import settle

rig = test_release.rig


async def test_restart_consumes_distinct_requests_once(rig, tmp_path, monkeypatch):
    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    journal.enqueue("first", "DONE: delivered")
    journal.enqueue("first", "DONE: delivered")
    journal.enqueue("second", "DONE: delivered")
    journal.activate()  # a previous supervisor died after activation
    rig.bridge.drain_notes()
    calls = []

    async def review(*args):
        calls.append(1)
        return True, "", None, ""

    monkeypatch.setattr("flyte_agent_factory._review._review_round", review)
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    await settle(rig, lambda: len(journal.read().terminal) == 2)
    assert len(calls) == 2
    assert [r.id for r in journal.read().terminal] == ["first", "second"]
    await rig.finish()


async def test_capacity_retry_survives_restart(rig, tmp_path, monkeypatch):
    from tests.test_capacity_wait import Checks, use

    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    journal.enqueue("first", "DONE: delivered")
    checks = Checks(1)
    use(monkeypatch, checks)
    rig.bridge.drain_notes()
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    await settle(rig, lambda: (active := journal.read().active) is not None and active.due_at is not None)
    active = journal.read().active
    assert active is not None
    assert active.attempts == 1 and active.due_at == rig.clock.now + 300
    await rig.finish()

    rig.stop = asyncio.Event()
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    await rig.advance(299)
    assert checks.calls == 1
    await rig.advance(1)
    await settle(rig, lambda: len(journal.read().terminal) == 1)
    assert checks.calls == 2
    await rig.finish()


async def test_new_request_supersedes_capacity_wait_and_keeps_its_identity(rig, tmp_path, monkeypatch):
    from flyte_agent_factory import _gates
    from tests.test_capacity_wait import Checks, use

    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    journal.enqueue("first", "DONE: delivered")
    checks = Checks(1)
    use(monkeypatch, checks)
    ids = []

    def gate(*args):
        ids.append(args[9].request_id)
        return ""

    monkeypatch.setattr(_gates, "run", gate)
    rig.bridge._notes = ["progress"]
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    await settle(rig, lambda: (active := journal.read().active) is not None and active.due_at is not None)
    journal.enqueue("second", "DONE: delivered")
    await settle(rig, lambda: len(journal.read().terminal) == 2)
    assert [r.outcome for r in journal.read().terminal] == ["superseded", "done"]
    assert ids == ["first", "second"]
    assert any("progress" in row for row in rig.rows())
    await rig.finish()


async def test_review_stays_active_until_result(rig, tmp_path, monkeypatch):
    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    journal.enqueue("first", "DONE: delivered")
    started = asyncio.Event()
    release = asyncio.Event()

    async def review(*args):
        started.set()
        await release.wait()
        return True, "", None, ""

    monkeypatch.setattr("flyte_agent_factory._review._review_round", review)
    rig.bridge.drain_notes()
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    await settle(rig, started.is_set)
    active = journal.read().active
    assert active is not None and active.review_round == 1
    assert not journal.read().terminal
    release.set()
    await settle(rig, lambda: len(journal.read().terminal) == 1)
    await rig.finish()


async def test_interrupted_review_is_not_dispatched_again(rig, tmp_path, monkeypatch):
    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    journal.enqueue("first", "DONE: delivered")
    journal.activate()
    journal.start_review("first", 2)
    calls = []

    async def review(*args):
        calls.append(1)
        return True, "", None, ""

    monkeypatch.setattr("flyte_agent_factory._review._review_round", review)
    rig.bridge.drain_notes()
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    await settle(rig, lambda: any("outcome is unknown" in row for row in rig.rows()))
    assert not calls
    active = journal.read().active
    assert active is not None and active.review_round == 2
    await rig.finish()


async def test_blocked_store_does_not_block_event_loop(rig, tmp_path, monkeypatch):
    import threading

    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    entered = threading.Event()
    release = threading.Event()
    select = journal.select

    def blocked_select():
        entered.set()
        release.wait(timeout=10)
        return select()

    monkeypatch.setattr(journal, "select", blocked_select)
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 5), timeout=6)
        await asyncio.wait_for(asyncio.sleep(0.01), timeout=1)
    finally:
        release.set()
        await rig.finish()


async def test_notes_reconciled_by_id_and_legacy_notes_preserved(rig, tmp_path, monkeypatch):
    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    journal.enqueue("durable", "DONE: delivered")
    records = [
        ("durable", "DONE: delivered"),
        ("other", "DONE: delivered"),
        (None, "DONE: delivered"),
        ("durable", "progress"),
    ]

    def drain():
        result = records[:]
        records.clear()
        return result

    monkeypatch.setattr(rig.bridge, "drain_note_records", drain, raising=False)
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    await settle(rig, lambda: len([row for row in rig.rows() if "DONE: delivered" in row]) >= 3)
    assert sum("DONE: delivered" in row for row in rig.rows()) == 3
    assert any("progress" in row for row in rig.rows())
    await rig.finish()


async def test_store_failure_retries_drained_notes(rig, tmp_path, monkeypatch, caplog):
    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    journal.enqueue("durable", "DONE: delivered")
    records = [("durable", "DONE: delivered"), (None, "progress")]

    def drain():
        result = records[:]
        records.clear()
        return result

    select = journal.select
    attempts = 0

    def fail_once():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("store unavailable")
        return select()

    monkeypatch.setattr(rig.bridge, "drain_note_records", drain)
    monkeypatch.setattr(journal, "select", fail_once)
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    await settle(
        rig,
        lambda: (
            attempts >= 2
            and any("progress" in row for row in rig.rows())
            and any("DONE: delivered" in row for row in rig.rows())
        ),
    )
    assert attempts >= 2
    assert "DONE journal snapshot failed: OSError" in caplog.text
    assert sum("DONE: delivered" in row for row in rig.rows()) == 1
    await rig.finish()


async def test_checks_reuses_durable_request_identity_after_restart(tmp_path, monkeypatch):
    from flyte_agent_factory import _gate_tests, _supervise_support, _timeline

    journal = _done_journal.Journal(make_store(tmp_path), "done/checks")
    journal.enqueue("first", "DONE: delivered")
    journal.activate()
    script = tmp_path / "checks.sh"
    script.write_text('printf "%s\\n" "$AGENT_FACTORY_LANE_REQUEST_ID" >> identities\n')
    monkeypatch.setattr(_gate_tests, "_run_image", lambda *args: "")
    active = journal.read().active
    assert active is not None
    restarted = journal.read().active
    assert restarted is not None
    for request_id in (active.id, restarted.id, "second"):
        junit = tmp_path / request_id
        junit.mkdir(exist_ok=True)
        await _supervise_support._run_declared_checks(
            tmp_path, _timeline._Timeline(), junit, script=str(script), request_id=request_id
        )
    first, restarted, second = (tmp_path / "identities").read_text().splitlines()
    assert first == restarted
    assert first != second


async def test_checks_without_identity_does_not_launch(tmp_path):
    import pytest

    from flyte_agent_factory import _supervise_support, _timeline

    script = tmp_path / "checks.sh"
    script.write_text("touch launched\n")
    with pytest.raises(ValueError, match="request identity"):
        await _supervise_support._run_declared_checks(
            tmp_path, _timeline._Timeline(), tmp_path, script=str(script)
        )
    assert not (tmp_path / "launched").exists()


async def test_unrelated_notes_are_reported_while_journal_is_unavailable(rig, tmp_path, monkeypatch):
    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    records = [("request", "DONE: delivered"), (None, "progress during outage")]

    def drain():
        result = records[:]
        records.clear()
        return result

    def unavailable(*args):
        raise OSError("store unavailable")

    monkeypatch.setattr(rig.bridge, "drain_note_records", drain)
    monkeypatch.setattr(journal, "enqueue", unavailable)
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    try:
        await settle(rig, lambda: any("progress during outage" in row for row in rig.rows()))
        assert not journal.read().queue
    finally:
        await rig.finish()


async def test_note_ingress_drives_real_pump_and_declared_checks(rig, tmp_path, monkeypatch):
    from flyte_agent_factory import _bridge, _done_ingress, _gate_tests, _session_config, _supervise_support

    journal = _done_journal.Journal(make_store(tmp_path / "store"), "done/demo")
    bridge_dir = tmp_path / "bridge"
    monkeypatch.setattr(_bridge, "BRIDGE_DIR", bridge_dir)
    rig.bridge = _bridge.Bridge(bridge_dir)
    script = tmp_path / _session_config._checks_rel("demo")
    script.write_text('printf "%s\\n" "$AGENT_FACTORY_LANE_REQUEST_ID" >> identities\n')
    monkeypatch.setattr(_supervise_support, "_run_declared_checks", real_declared_checks)
    monkeypatch.setattr(_gate_tests, "_run_image", lambda *args: "")

    async def head(*args):
        return "head"

    monkeypatch.setattr(_supervise_support, "_head_sha", head)
    with _done_ingress.start_private_session(journal) as capability:
        monkeypatch.setenv("AGENT_FACTORY_DONE_CAPABILITY", str(capability))
        assert _bridge.note_cli(["progress"]) == 0
        assert _bridge.note_cli(["DONE: delivered"]) == 0
        request_id = journal.read().queue[0].id
        rig.task = asyncio.create_task(
            _supervise._pump(
                rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
            )
        )
        try:
            await settle(rig, lambda: bool(journal.read().terminal))
            assert journal.read().terminal[0].id == request_id
            assert (tmp_path / "identities").read_text().strip() == "checks-" + request_id
            assert any("progress" in row for row in rig.rows())
        finally:
            await rig.finish()


async def test_lost_review_and_finish_replies_are_retried(rig, tmp_path, monkeypatch):
    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    journal.enqueue("first", "DONE: delivered")
    calls = []

    for name in ("start_review", "finish"):
        original = getattr(journal, name)
        attempts: list[tuple[object, ...]] = []

        def lost_reply(*args, original=original, attempts=attempts):
            result = original(*args)
            attempts.append(args)
            if len(attempts) == 1:
                raise OSError("reply lost")
            return result

        monkeypatch.setattr(journal, name, lost_reply)
        calls.append(attempts)

    reviews = []

    async def review(*args):
        reviews.append(1)
        return True, "", None, ""

    monkeypatch.setattr("flyte_agent_factory._review._review_round", review)
    rig.bridge.drain_notes()
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    try:
        await settle(rig, lambda: len(calls[1]) >= 2)
        assert len(reviews) == 1
        assert calls[0][0] == calls[0][1]
        assert calls[1][0] == calls[1][1]
        assert [r.id for r in journal.read().terminal] == ["first"]
    finally:
        await rig.finish()


async def test_transition_outage_keeps_notes_and_shutdown_responsive(rig, tmp_path, monkeypatch):
    import threading

    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    journal.enqueue("first", "DONE: delivered")
    entered = threading.Event()
    release = threading.Event()
    start_review = journal.start_review

    def blocked_reply(*args):
        result = start_review(*args)
        entered.set()
        release.wait(timeout=10)
        return result

    monkeypatch.setattr(journal, "start_review", blocked_reply)
    rig.bridge.drain_notes()
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 5), 6)
        rig.bridge._notes.append("progress during transition")
        await settle(rig, lambda: any("progress during transition" in row for row in rig.rows()))
        await asyncio.wait_for(rig.finish(), 2)
    finally:
        release.set()
        if not rig.task.done():
            await rig.finish()


async def test_blocked_select_does_not_prevent_shutdown(rig, tmp_path, monkeypatch):
    import threading

    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    entered, release = threading.Event(), threading.Event()

    def blocked_select():
        entered.set()
        release.wait(timeout=10)
        return None

    monkeypatch.setattr(journal, "select", blocked_select)
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 5), 6)
        rig.stop.set()
        await asyncio.wait_for(asyncio.shield(rig.task), 0.5)
    finally:
        release.set()
        await rig.task


async def test_progress_during_blocked_select(rig, tmp_path, monkeypatch):
    import threading

    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    entered, release = threading.Event(), threading.Event()
    calls = []
    select = journal.select

    def blocked_select():
        calls.append("select")
        entered.set()
        release.wait(timeout=10)
        return select()

    monkeypatch.setattr(journal, "select", blocked_select)
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 5), 6)
        rig.bridge._notes.append("progress during blocked select")
        await asyncio.wait_for(
            settle(rig, lambda: any("progress during blocked select" in row for row in rig.rows())), 2
        )
        assert calls == ["select"]
        await asyncio.wait_for(rig.finish(), 2)
    finally:
        release.set()
        if not rig.task.done():
            await rig.finish()


async def test_done_records_wait_for_blocked_select_in_order(rig, tmp_path, monkeypatch):
    import threading

    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    entered, release = threading.Event(), threading.Event()
    select = journal.select
    enqueue = journal.enqueue
    calls = []
    records: list[tuple[str | None, str]] = []

    def blocked_select():
        if not entered.is_set():
            entered.set()
            release.wait(timeout=10)
        return select()

    def record_enqueue(ident, note):
        calls.append(ident)
        return enqueue(ident, note)

    def drain():
        result = records[:]
        records.clear()
        return result

    monkeypatch.setattr(journal, "select", blocked_select)
    monkeypatch.setattr(journal, "enqueue", record_enqueue)
    monkeypatch.setattr(rig.bridge, "drain_note_records", drain)
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 5), 6)
        records.extend([("first", "DONE: first"), ("second", "DONE: second"), (None, "progress")])
        await asyncio.wait_for(settle(rig, lambda: any("progress" in row for row in rig.rows())), 2)
        assert calls == []
        release.set()
        await settle(rig, lambda: len(journal.read().terminal) == 2)
        assert calls == ["first", "second"]
        assert [request.id for request in journal.read().terminal] == ["first", "second"]
    finally:
        release.set()
        await rig.finish()


async def test_journal_failure_does_not_log_secret(rig, tmp_path, monkeypatch, capsys, caplog):
    journal = _done_journal.Journal(make_store(tmp_path), "done/demo")
    select = journal.select
    attempts = 0

    def fail_once():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("synthetic-secret-123")
        return select()

    monkeypatch.setattr(journal, "select", fail_once)
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    try:
        await settle(rig, lambda: attempts >= 2)
        assert "DONE journal snapshot failed: OSError" in caplog.text
        assert "synthetic-secret-123" not in caplog.text + capsys.readouterr().err
        report = next(record for record in caplog.records if record.message.startswith("DONE journal"))
        assert not report.exc_info and not report.stack_info
    finally:
        await rig.finish()


async def test_capacity_retry_gets_a_new_lane_identity_and_a_restart_keeps_it(rig, tmp_path, monkeypatch):
    """A retry after no capacity places new shards; a restart during it reattaches to the same request."""
    from tests.test_capacity_wait import Checks, use

    journal = _done_journal.Journal(make_store(tmp_path / "one"), "done/demo")
    journal.enqueue("first", "DONE: delivered")
    checks = Checks(1)
    use(monkeypatch, checks)
    rig.bridge.drain_notes()
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    await settle(rig, lambda: (active := journal.read().active) is not None and active.due_at is not None)
    await rig.advance(300)
    await settle(rig, lambda: len(journal.read().terminal) == 1)
    assert checks.request_ids == ["first", "first-capacity-1"]
    await rig.finish()

    # The pod died during that retry's checks (its lanes ended 70 or 76, or never reported): the journal holds
    # the request with its one capacity retry, due. Recovery runs the same lane request again.
    journal = _done_journal.Journal(make_store(tmp_path / "two"), "done/demo")
    journal.enqueue("first", "DONE: delivered")
    journal.activate()
    journal.retry("first", 1, rig.clock.now)
    recovered = Checks(0)
    use(monkeypatch, recovered)
    rig.stop = asyncio.Event()
    rig.task = asyncio.create_task(
        _supervise._pump(
            rig.bridge, rig.proc, rig.timeline, rig.stop, workspace=rig.workspace, journal=journal
        )
    )
    await rig.advance(1)
    await settle(rig, lambda: len(journal.read().terminal) == 1)
    assert recovered.request_ids == ["first-capacity-1"]
    await rig.finish()
