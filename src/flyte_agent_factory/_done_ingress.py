"""Local transport for a supervisor-owned DONE journal.

The caller supplies a private, owner-only session directory and shares the
capability with authorized clients out of band. Same-UID processes able to
inspect the supervisor or its client are outside this boundary. The caller
must retain a request ID and reuse it after any uncertain result. This is a
caller must protect the directory and its ancestors from replacement. There is
bounded admission; shutdown does not wait for in-flight journal calls. A backend
call may still commit after shutdown, so its result is unknown and the caller
must retry with the same request ID. Socket paths must fit the platform Unix socket limit.
"""

from __future__ import annotations

import contextlib
import fcntl
import hmac
import json
import os
import secrets
import socket
import socketserver
import stat
import struct
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol

from flyte_agent_factory._done_journal import Request


class Journal(Protocol):
    def enqueue(self, request_id: str, note: str) -> Request: ...


MAX_FRAME = 64 * 1024
_TIMEOUT = 5.0
_HEADER = struct.Struct("!I")
_MAX_WORKERS = 16


class IngressError(RuntimeError):
    """The enqueue failed or its result is unknown; retry with the same ID."""


def _read_exact(sock: socket.socket, size: int, deadline: float) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("frame deadline exceeded")
        sock.settimeout(remaining)
        chunk = sock.recv(size - len(chunks))
        if not chunk:
            raise ValueError("truncated frame")
        chunks.extend(chunk)
    return bytes(chunks)


def _read_frame(sock: socket.socket) -> bytes:
    deadline = time.monotonic() + _TIMEOUT
    size = _HEADER.unpack(_read_exact(sock, _HEADER.size, deadline))[0]
    if size == 0 or size > MAX_FRAME:
        raise ValueError("invalid frame size")
    return _read_exact(sock, size, deadline)


def _write_frame(sock: socket.socket, body: bytes) -> None:
    if not body or len(body) > MAX_FRAME:
        raise ValueError("invalid frame size")
    sock.settimeout(_TIMEOUT)
    sock.sendall(_HEADER.pack(len(body)) + body)


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


class _Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, path: Path, journal: Journal, capability: str) -> None:
        self.journal = journal
        self.capability = capability
        self._slots = threading.BoundedSemaphore(_MAX_WORKERS)
        super().__init__(str(path), _Handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Exception details may contain credentials or request data.
        print("DONE ingress request failed", file=sys.stderr)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        sock: socket.socket = self.request
        server: _Server = self.server  # type: ignore[assignment]
        sock.settimeout(_TIMEOUT)
        response = b'{"ok":false}'
        try:
            data = json.loads(_read_frame(sock), object_pairs_hook=_reject_duplicate_keys)
            if not isinstance(data, dict) or set(data) != {"capability", "id", "note"}:
                raise ValueError("invalid request")
            token, ident, note = data["capability"], data["id"], data["note"]
            if (
                not isinstance(token, str)
                or not hmac.compare_digest(token.encode("utf-8"), server.capability.encode("ascii"))
                or not isinstance(ident, str)
                or not ident
                or not isinstance(note, str)
            ):
                raise ValueError("invalid request")
            server.journal.enqueue(ident, note)
            response = b'{"ok":true}'
        finally:
            try:
                _write_frame(sock, response)
            except OSError:
                pass


class Ingress:
    """Serve one journal until the context exits; do not share its capability broadly."""

    def __init__(self, directory: Path, journal: Journal) -> None:
        info = directory.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise ValueError("session directory must be owned by the current user and mode 0700")
        self.path = directory / "done.sock"
        self.capability = secrets.token_urlsafe(32)
        self._journal = journal
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None
        self._lock_fd: int | None = None
        self._socket_inode: tuple[int, int] | None = None

    def _unlink_socket(self) -> None:
        try:
            info = self.path.lstat()
            if self._socket_inode == (info.st_dev, info.st_ino) and stat.S_ISSOCK(info.st_mode):
                self.path.unlink()
        except FileNotFoundError:
            pass

    def __enter__(self) -> Ingress:
        if self._lock_fd is not None:
            raise RuntimeError("ingress already started")
        lock_fd = os.open(self.path.parent / "done.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        server: _Server | None = None
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                info = self.path.lstat()
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISSOCK(info.st_mode):
                    raise FileExistsError("ingress path is not a socket")
                self.path.unlink()
            server = _Server(self.path, self._journal, self.capability)
            info = self.path.lstat()
            self._socket_inode = (info.st_dev, info.st_ino)
            os.chmod(self.path, 0o600)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
        except BaseException:
            if server is not None:
                server.server_close()
                self._unlink_socket()
            os.close(lock_fd)
            raise
        self._lock_fd = lock_fd
        self._server, self._thread = server, thread
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        if self._server is not None and self._thread is not None and self._lock_fd is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
                self._thread.join()
                self._unlink_socket()
            finally:
                os.close(self._lock_fd)
                self._lock_fd = None
                self._server = None
                self._thread = None


def enqueue(path: str | Path, capability: str, request_id: str, note: str) -> None:
    """Enqueue a declaration, retaining request_id across retries after any error."""
    try:
        body = json.dumps({"capability": capability, "id": request_id, "note": note}).encode("utf-8")
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(_TIMEOUT)
            sock.connect(str(path))
            _write_frame(sock, body)
            reply: Any = json.loads(_read_frame(sock), object_pairs_hook=_reject_duplicate_keys)
            if not isinstance(reply, dict) or set(reply) != {"ok"} or reply["ok"] is not True:
                raise ValueError("enqueue failed")
    except (OSError, ValueError, TypeError, UnicodeError):
        raise IngressError("DONE enqueue failed or result unknown; retry with the same request ID") from None


@contextlib.contextmanager
def start_private_session(journal: Journal, *, parent: Path | None = None) -> Iterator[Path]:
    """Start an ingress and publish its capability in a private temporary directory."""
    with tempfile.TemporaryDirectory(prefix="done-", dir=parent) as name:
        directory = Path(name)
        with Ingress(directory, journal) as ingress:
            capability_file = directory / "capability.json"
            fd = os.open(capability_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as stream:
                json.dump({"path": str(ingress.path), "capability": ingress.capability}, stream)
            yield capability_file
