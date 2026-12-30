"""The bridge CLIs' relay transport (`_bridge_relay`): a POST/GET to the relay instead of files.

The relay is the real one (`RelayThread`) with a bridge dir; the CLIs run in this process with
`AGENT_FACTORY_BRIDGE_RELAY` set, as they do in the sealed author's pod. The file transport (no variable) is
what every other bridge test covers.
"""

import json
import threading
import time

import pytest

from flyte_agent_factory import _bridge, _bridge_relay
from tests._seal_fakes import SPEC
from tests._seal_relay_thread import RelayThread, make_role


@pytest.fixture
def relayed(tmp_path, monkeypatch):
    bridge = tmp_path / "bridge"
    # Where the supervisor's files would be if the CLIs used them: nothing may land here in relay mode.
    local = tmp_path / "local"
    monkeypatch.setattr(_bridge, "BRIDGE_DIR", local)
    monkeypatch.setattr(_bridge, "_POLL_INTERVAL_S", 0.05)
    with RelayThread() as relays:
        handle = relays.add(make_role(tmp_path / "logs", SPEC, bridge_dir=bridge))
        monkeypatch.setenv(_bridge_relay.RELAY_ENV, f"http://127.0.0.1:{handle.port}/k/{handle.key}/bridge")
        yield bridge, local, handle


def test_flyte_note_posts_the_note_and_writes_no_local_file(relayed):
    bridge, local, _ = relayed
    assert _bridge.note_cli(["progress: halfway"]) == 0
    (line,) = [json.loads(text) for text in (bridge / "notes.jsonl").read_text().splitlines()]
    assert line["message"] == "progress: halfway" and line["id"] and line["at"]
    assert not local.exists()


def test_ask_human_waits_for_the_answer_the_supervisor_writes(relayed, capsys):
    bridge, local, _ = relayed

    def supervisor():
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            for path in (bridge / "requests").glob("*.json"):
                request = json.loads(path.read_text())
                _bridge._write_atomic(bridge / "answers" / path.name, {"id": request["id"], "value": "blue"})
                return
            time.sleep(0.02)

    thread = threading.Thread(target=supervisor)
    thread.start()
    assert _bridge.ask_human_cli(["which colour?", "--timeout", "20"]) == 0
    thread.join()
    assert capsys.readouterr().out.strip() == "blue"
    (request,) = [json.loads(p.read_text()) for p in (bridge / "requests").glob("*.json")]
    assert request["question"] == "which colour?"
    assert not local.exists()


def test_an_ask_nobody_answers_leaves_the_gave_up_marker_in_the_supervisors_answers(relayed):
    bridge, _, _ = relayed
    assert _bridge.ask_human_cli(["anyone?", "--timeout", "0.3"]) == _bridge._EXIT_NO_ANSWER
    (marker,) = (bridge / "answers").glob("*.gaveup")
    assert json.loads(marker.read_text())["id"] == marker.stem


def test_end_project_and_ci_status_and_delegate_go_through_the_relay(relayed, capsys):
    bridge, local, _ = relayed
    assert _bridge.end_cli(["all done"]) == 0
    assert json.loads((bridge / "stop.json").read_text())["summary"] == "all done"

    def answer(prefix):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            for path in (bridge / "requests").glob(f"{prefix}*.json"):
                _bridge._write_atomic(
                    bridge / "answers" / path.name, {"result": CI, "state": "done", "summary": "ok"}
                )
                return
            time.sleep(0.02)

    CI = {
        "repo": "r",
        "branch": "b",
        "sha": "a" * 40,
        "runs": [],
        "checks": [],
        "statuses": [],
        "missing": [],
    }
    thread = threading.Thread(target=answer, args=("ci-status-",))
    thread.start()
    assert _bridge.ci_status_cli(["--timeout", "20"]) == 0
    thread.join()
    assert "r b @ aaaaaaaaaaaa" in capsys.readouterr().out
    assert _bridge.delegate_cli(["do a thing"]) == 0
    job = capsys.readouterr().out.strip()
    assert json.loads((bridge / "requests" / f"{job}.json").read_text())["brief"] == "do a thing"
    assert not local.exists()


def test_the_files_are_the_default_transport(tmp_path, monkeypatch):
    monkeypatch.delenv(_bridge_relay.RELAY_ENV, raising=False)
    monkeypatch.setattr(_bridge, "BRIDGE_DIR", tmp_path / "bridge")
    assert _bridge.note_cli(["hello"]) == 0
    _bridge._put_request("r.json", {"id": "r"})
    assert json.loads((tmp_path / "bridge" / "requests" / "r.json").read_text()) == {"id": "r"}
    assert _bridge._read_answer_bytes(_bridge.ANSWERS, "r.json") is None
    (tmp_path / "bridge" / "answers" / "r.json").write_text('{"value": 1}')
    assert _bridge._read_answer_bytes(_bridge.ANSWERS, "r.json") == b'{"value": 1}'
    assert "hello" in (tmp_path / "bridge" / "notes.jsonl").read_text()


def test_a_refused_request_is_an_error_and_a_missing_answer_is_none(relayed):
    bridge, _, handle = relayed
    with pytest.raises(OSError, match="refused"):
        _bridge_relay.put("elsewhere", "x.json", {})
    assert _bridge_relay.get(_bridge.ANSWERS, "none.json") is None
    (bridge / "answers" / "a.json").write_text("{}")
    assert _bridge_relay.get(_bridge.ANSWERS, "a.json") == b"{}"


def test_a_relay_that_cannot_be_reached_reads_as_no_answer_yet(monkeypatch):
    monkeypatch.setenv(_bridge_relay.RELAY_ENV, "http://127.0.0.1:1/k/key/bridge")
    assert _bridge_relay.get(_bridge.ANSWERS, "x.json") is None
    with pytest.raises(OSError):
        _bridge_relay.put(_bridge.REQUESTS, "x.json", {})
