import json

import pytest

from flyte_agent_factory import _bridge, _done_ingress, _done_journal
from tests.state_git import make_store


def test_note_ingress_retries_same_id_and_distinguishes_declarations(tmp_path, monkeypatch):
    journal = _done_journal.Journal(make_store(tmp_path), "done/test")
    bridge = tmp_path / "bridge"
    monkeypatch.setattr(_bridge, "BRIDGE_DIR", bridge)
    real_enqueue = _done_ingress.enqueue
    calls = []

    def lost_reply(path, capability, request_id, note):
        calls.append(request_id)
        real_enqueue(path, capability, request_id, note)
        if len(calls) == 1:
            raise _done_ingress.IngressError("lost reply")

    monkeypatch.setattr(_done_ingress, "enqueue", lost_reply)
    with _done_ingress.start_private_session(journal) as capability:
        monkeypatch.setenv("AGENT_FACTORY_DONE_CAPABILITY", str(capability))
        assert _bridge.note_cli(["progress"]) == 0
        assert _bridge.note_cli(["DONE: delivered"]) == 0
        assert _bridge.note_cli(["DONE: delivered"]) == 0
    assert calls[0] == calls[1]
    assert calls[1] != calls[2]
    assert [r.id for r in journal.read().queue] == [calls[0], calls[2]]
    records = [json.loads(line) for line in (bridge / _bridge.NOTES).read_text().splitlines()]
    assert [r["message"] for r in records] == ["progress", "DONE: delivered", "DONE: delivered"]


async def test_project_reopens_ingress_journal_on_restart(tmp_path, monkeypatch):
    from flyte_agent_factory import _author, _state_store
    from tests.test_release import Ending

    ending = Ending(monkeypatch, tmp_path)
    store = make_store(tmp_path / "store")
    monkeypatch.setattr(_state_store, "current", lambda: store)
    monkeypatch.setattr(_bridge, "BRIDGE_DIR", tmp_path / "bridge")
    captured = []

    async def start(*args, env, **kwargs):
        monkeypatch.setenv("AGENT_FACTORY_DONE_CAPABILITY", env["AGENT_FACTORY_DONE_CAPABILITY"])
        assert _bridge.note_cli(["progress"]) == 0
        assert _bridge.note_cli(["DONE: delivered"]) == 0
        return ending.proc

    async def pump(bridge, proc, timeline, stop, *, journal, **kwargs):
        captured.append(journal.activate())
        if len(captured) == 1:
            raise _author.AuthorHandoffRestart("supervisor interrupted")
        stop.set()

    monkeypatch.setattr(_author, "_start_session", start)
    monkeypatch.setattr(ending, "pump", pump)
    with pytest.raises(_author.AuthorHandoffRestart, match="supervisor interrupted"):
        await ending.run()
    ending.state.resumed = True
    await ending.run()
    assert captured[0].id == captured[1].id
    journal = _done_journal.Journal(store, captured_journal_key())
    assert len(journal.read().queue) == 1
    assert journal.read().queue[0].id != captured[0].id


def captured_journal_key():
    import hashlib

    return "done/" + hashlib.sha256(b"r-own").hexdigest()
