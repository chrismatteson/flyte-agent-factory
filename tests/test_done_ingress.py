import json
import socket
import struct
import subprocess
import sys
import threading
import time

import pytest

from flyte_agent_factory import _done_ingress, _done_journal
from tests.state_git import make_store


def client(path, token, ident, note):
    code = (
        "from flyte_agent_factory._done_ingress import enqueue; "
        "import json, sys; enqueue(*json.load(sys.stdin))"
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        input=json.dumps([str(path), token, ident, note]).encode(),
        capture_output=True,
    )


def send(path, body):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.connect(str(path))
        sock.sendall(struct.pack("!I", len(body)) + body)
        size = struct.unpack("!I", sock.recv(4))[0]
        return json.loads(sock.recv(size))


def test_subprocess_enqueue_and_lost_response(tmp_path):
    directory = tmp_path / "session"
    directory.mkdir(mode=0o700)
    journal = _done_journal.Journal(make_store(tmp_path), "done/project")
    with _done_ingress.Ingress(directory, journal) as ingress:
        assert client(ingress.path, ingress.capability, "one", "same").returncode == 0
        assert client(ingress.path, ingress.capability, "two", "same").returncode == 0
        # The committed reply is deliberately discarded; retry uses the same ID.
        body = json.dumps({"capability": ingress.capability, "id": "three", "note": "third"}).encode()
        with socket.socket(socket.AF_UNIX) as sock:
            sock.connect(str(ingress.path))
            sock.sendall(struct.pack("!I", len(body)) + body)
            sock.shutdown(socket.SHUT_RD)
        assert client(ingress.path, ingress.capability, "three", "third").returncode == 0
        assert client(ingress.path, ingress.capability, "one", "changed").returncode != 0
    assert {r.id for r in journal.read().queue} == {"one", "two", "three"}
    assert not ingress.path.exists()


def test_rejects_unauthorized_and_malformed(tmp_path):
    directory = tmp_path / "session"
    directory.mkdir(mode=0o700)
    journal = _done_journal.Journal(make_store(tmp_path), "done/project")
    with _done_ingress.Ingress(directory, journal) as ingress:
        assert client(ingress.path, "wrong", "id", "note").returncode != 0
        assert send(ingress.path, b"{") == {"ok": False}
        assert send(ingress.path, b'{"id":"a","id":"b"}') == {"ok": False}
        assert send(ingress.path, b"x" * (_done_ingress.MAX_FRAME + 1)) == {"ok": False}
    assert journal.read().queue == []


SENTINEL = "sentinel-7f3a9c-backend"


def test_backend_failure_is_sanitized(tmp_path, capsys, monkeypatch):
    directory = tmp_path / "session"
    directory.mkdir(mode=0o700)

    class BrokenJournal:
        def enqueue(self, request_id, note):
            raise RuntimeError(f"secret backend detail {SENTINEL}")

    reported = threading.Event()
    handle_error = _done_ingress._Server.handle_error

    def report(server, request, address):
        handle_error(server, request, address)
        reported.set()

    monkeypatch.setattr(_done_ingress._Server, "handle_error", report)
    with _done_ingress.Ingress(directory, BrokenJournal()) as ingress:
        result = client(ingress.path, ingress.capability, "id", "note")
        assert result.returncode != 0
        # The sentinel, not the word "secret": a checkout path may contain it (a project named *-secret).
        assert SENTINEL.encode() not in result.stderr
        assert b"backend detail" not in result.stderr
        assert reported.wait(5)
    captured = capsys.readouterr()
    assert "DONE ingress request failed" in captured.err
    assert SENTINEL not in captured.err
    assert "backend detail" not in captured.err


def test_requires_private_directory(tmp_path):
    directory = tmp_path / "session"
    directory.mkdir(mode=0o755)
    with pytest.raises(ValueError):
        _done_ingress.Ingress(directory, _done_journal.Journal(make_store(tmp_path), "done/project"))


def test_lock_stale_socket_and_replacement(tmp_path):
    directory = tmp_path / "session"
    directory.mkdir(mode=0o700)
    journal = _done_journal.Journal(make_store(tmp_path), "done/project")
    path = directory / "done.sock"
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind(str(path))
    with _done_ingress.Ingress(directory, journal):
        with pytest.raises(OSError):
            with _done_ingress.Ingress(directory, journal):
                pass
        path.unlink()
        path.write_text("replacement")
    assert path.read_text() == "replacement"
    path.unlink()
    with _done_ingress.Ingress(directory, journal):
        pass


def test_hung_backend_does_not_block_shutdown(tmp_path):
    directory = tmp_path / "session"
    directory.mkdir(mode=0o700)
    entered, release = threading.Event(), threading.Event()

    class HungJournal:
        def enqueue(self, request_id, note):
            entered.set()
            release.wait(10)

    try:
        with _done_ingress.Ingress(directory, HungJournal()) as ingress:
            sock = socket.socket(socket.AF_UNIX)
            sock.connect(str(ingress.path))
            body = json.dumps({"capability": ingress.capability, "id": "id", "note": "n"}).encode()
            sock.sendall(struct.pack("!I", len(body)) + body)
            assert entered.wait(2)
            start = time.monotonic()
        assert time.monotonic() - start < 2
    finally:
        release.set()
        sock.close()


def test_reply_requires_boolean_and_sanitizes_errors(tmp_path):
    path = tmp_path / "reply.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()

        def serve():
            conn, _ = listener.accept()
            with conn:
                _done_ingress._read_frame(conn)
                _done_ingress._write_frame(conn, b'{"ok":1}')

        thread = threading.Thread(target=serve)
        thread.start()
        with pytest.raises(_done_ingress.IngressError) as error:
            _done_ingress.enqueue(path, "sensitive-token", "id", "note")
        thread.join()
        assert error.value.__cause__ is None
        assert "sensitive-token" not in str(error.value)


def test_frame_deadline_is_not_reset_by_progress(monkeypatch):
    monkeypatch.setattr(_done_ingress, "_TIMEOUT", 0.15)
    left, right = socket.socketpair()

    def drip():
        try:
            for byte in b"\x00\x00\x00\x04test":
                right.send(bytes([byte]))
                time.sleep(0.05)
        except OSError:
            pass

    thread = threading.Thread(target=drip)
    thread.start()
    try:
        with pytest.raises(TimeoutError):
            _done_ingress._read_frame(left)
    finally:
        left.close()
        thread.join()
        right.close()


def test_worker_limit_rejects_excess_connections(tmp_path, monkeypatch):
    monkeypatch.setattr(_done_ingress, "_MAX_WORKERS", 1)
    directory = tmp_path / "session"
    directory.mkdir(mode=0o700)
    journal = _done_journal.Journal(make_store(tmp_path), "done/project")
    with _done_ingress.Ingress(directory, journal) as ingress:
        assert ingress._server is not None
        with socket.socket(socket.AF_UNIX) as first:
            first.connect(str(ingress.path))
            first.sendall(b"\x00")
            deadline = time.monotonic() + 2
            while ingress._server._slots._value != 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            with socket.socket(socket.AF_UNIX) as second:
                second.settimeout(2)
                second.connect(str(ingress.path))
                assert second.recv(1) == b""


def test_restart_preserves_request_ids_and_identical_notes(tmp_path):
    directory = tmp_path / "session"
    directory.mkdir(mode=0o700)
    journal = _done_journal.Journal(make_store(tmp_path), "done/project")
    with _done_ingress.Ingress(directory, journal) as first:
        assert client(first.path, first.capability, "one", "DONE: same").returncode == 0
        old_capability = first.capability

    reopened = _done_journal.Journal(journal.store, "done/project")
    with _done_ingress.Ingress(directory, reopened) as second:
        assert client(second.path, old_capability, "one", "DONE: same").returncode != 0
        assert client(second.path, second.capability, "one", "DONE: same").returncode == 0
        assert client(second.path, second.capability, "two", "DONE: same").returncode == 0

    assert [(request.id, request.note) for request in reopened.read().queue] == [
        ("one", "DONE: same"),
        ("two", "DONE: same"),
    ]
    assert not second.path.exists()


def test_private_session_capability_is_readable_by_subprocess_and_cleaned(tmp_path):
    import os
    import stat

    journal = _done_journal.Journal(make_store(tmp_path), "done/project")
    with _done_ingress.start_private_session(journal, parent=tmp_path) as capability_file:
        directory = capability_file.parent
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert stat.S_IMODE(capability_file.stat().st_mode) == 0o600
        code = (
            "import json, os; from flyte_agent_factory._done_ingress import enqueue; "
            "c=json.load(open(os.environ['CAPABILITY_FILE'])); "
            "enqueue(c['path'], c['capability'], 'id', 'DONE: ready')"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "CAPABILITY_FILE": str(capability_file)},
            capture_output=True,
        )
        assert result.returncode == 0, result.stderr
        assert [item.id for item in journal.read().queue] == ["id"]
    assert not directory.exists()
