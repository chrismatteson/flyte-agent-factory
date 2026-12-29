"""The body of a sealed role pod: dial the relay, prove the seal, then serve the harness.

Runs inside the role pod, before any engine and with nothing of the role in it yet. Imports only the standard
library and this package (a test checks): the pod holds no secret and this is the one piece of harness code in
it, so it stays a small stdio pump.

Sequence: dial the relay, `POST /session` with the one-time claim, switch to frames, receive HELLO{key, plan},
run the self-check and answer CHECK, receive the shipped work, then serve SPAWN / STDIN / SIGNAL / COLLECT /
PING until BYE.

Exit codes (also the task's result):

* 0  - the harness said BYE: clean end.
* 86 - `SEAL_NOT_ENFORCED`: the self-check failed; no engine ran and none will.
* 87 - `RELAY_LOST`: the relay could not be dialled, or sent nothing for `LOST_AFTER_S` (no PING), or the
  connection closed. Every process group is killed first, so no orphan keeps acting without a peer.
* 88 - `CLAIM_REFUSED`: the relay refused the claim (already used, unknown, or dead).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import os
import signal
import struct
import sys
import tarfile
import tempfile
from collections.abc import Coroutine
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from flyte_agent_factory import _seal_selfcheck, _workspace_archive
from flyte_agent_factory._seal_channel import (
    CHUNK,
    LOST_AFTER_S,
    ChannelError,
    Frame,
    Kind,
    encode,
    pack_json,
    read_frame,
)

SEAL_NOT_ENFORCED = 86
RELAY_LOST = 87
CLAIM_REFUSED = 88


class _Child:
    """One spawned process and the tasks that pump its stdio into frames."""

    def __init__(self, stream: int, proc: asyncio.subprocess.Process) -> None:
        self.stream, self.proc = stream, proc
        self.stdin_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.tasks: list[asyncio.Task[None]] = []

    def kill_group(self, sig: int = signal.SIGKILL) -> None:
        """Signal the process group (the child is its leader); a finished one is ignored."""
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.proc.pid, sig)


class _Session:
    """The pod's side of an open session."""

    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, lost_after_s: float
    ) -> None:
        self.reader, self.writer, self.lost_after_s = reader, writer, lost_after_s
        self.children: dict[int, _Child] = {}
        self.background: set[asyncio.Task[None]] = set()

    def send(self, kind: Kind, stream: int = 0, payload: bytes = b"") -> None:
        """Write one frame (atomic: one `write`)."""
        self.writer.write(encode(kind, stream, payload))

    def kill_all(self) -> None:
        """SIGKILL every process group still running."""
        for child in self.children.values():
            if child.proc.returncode is None:
                child.kill_group()

    def spawn_task(self, coro: Coroutine[Any, Any, None]) -> None:
        """Run `coro` in the background, keeping a reference until it ends."""
        task = asyncio.ensure_future(coro)
        self.background.add(task)
        task.add_done_callback(self.background.discard)


async def _dial(relay: str, claim: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | int:
    """Open the relay connection and claim the session; return the streams, or an exit status."""
    parts = urlsplit(relay)
    try:
        reader, writer = await asyncio.open_connection(parts.hostname, parts.port or 80)
    except OSError:
        return RELAY_LOST
    body = json.dumps({"claim": claim}).encode()
    writer.write(
        b"POST /session HTTP/1.1\r\nHost: relay\r\nContent-Type: application/json\r\n"
        b"Connection: Upgrade\r\nUpgrade: seal-session\r\n"
        + f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    try:
        await writer.drain()
        status_line = await reader.readline()
        while (await reader.readline()) not in (b"\r\n", b"\n", b""):
            pass  # response headers; nothing in them matters
    except OSError:
        return RELAY_LOST
    if not status_line:
        return RELAY_LOST
    if status_line.split()[1:2] != [b"200"]:
        writer.close()
        return CLAIM_REFUSED
    return reader, writer


async def _pump_output(
    session: _Session, child: _Child, stream: asyncio.StreamReader | None, kind: Kind
) -> None:
    """Forward a child's stdout or stderr as frames until EOF."""
    assert stream is not None
    while data := await stream.read(CHUNK):
        session.send(kind, child.stream, data)
        await session.writer.drain()


async def _pump_input(child: _Child) -> None:
    """Write queued STDIN frames to the child; None closes stdin. A full pipe never stalls the frame loop."""
    stdin = child.proc.stdin
    assert stdin is not None
    while (data := await child.stdin_queue.get()) is not None:
        try:
            stdin.write(data)
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            break
    with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
        stdin.close()


async def _supervise(session: _Session, child: _Child) -> None:
    """Send EXIT after the child ended and its output was fully forwarded."""
    out = asyncio.ensure_future(_pump_output(session, child, child.proc.stdout, Kind.STDOUT))
    err = asyncio.ensure_future(_pump_output(session, child, child.proc.stderr, Kind.STDERR))
    code = await child.proc.wait()
    await asyncio.gather(out, err, return_exceptions=True)
    session.send(Kind.EXIT, child.stream, struct.pack(">i", code))


async def _spawn(session: _Session, frame: Frame) -> None:
    """Handle SPAWN: write the files, start the process in its own session, wire up its stdio."""
    request = json.loads(frame.payload)
    for path, content in request["files"].items():
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(content))
        target.chmod(0o600)
    try:
        # An empty-but-present env: the harness chose every variable; none of the pod's own are inherited.
        proc = await asyncio.create_subprocess_exec(
            *request["argv"],
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=request["env"],
            cwd=request["cwd"],
            start_new_session=True,
        )
    except OSError as exc:
        session.send(Kind.STDERR, frame.stream, f"cannot start {request['argv'][0]}: {exc}\n".encode())
        session.send(Kind.EXIT, frame.stream, struct.pack(">i", 127))
        return
    child = _Child(frame.stream, proc)
    session.children[frame.stream] = child
    child.tasks = [
        asyncio.ensure_future(_pump_input(child)),
        asyncio.ensure_future(_supervise(session, child)),
    ]


async def _ship(session: _Session, tar_path: Path) -> None:
    """Handle SHIP_END: unpack the received tar at its absolute paths, then answer with the error or empty."""
    error = ""
    try:

        def replace_existing(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo:
            # What GNU tar does by default: a member replaces the file at its path rather than being written
            # into it, so a read-only file (a git object) is no obstacle. A pod's file system is fresh and
            # has none; the local launcher's pod shares the harness's, which has them all.
            member = tarfile.tar_filter(member, dest)
            target = os.path.join(dest, member.name)
            if not member.isdir() and os.path.lexists(target) and not os.path.isdir(target):
                os.unlink(target)
            return member

        def unpack() -> None:
            with tarfile.open(tar_path, "r:") as archive:
                # The harness is trusted and the paths are absolute names without the slash. "tar" keeps the
                # members under "/" and allows a .venv's absolute interpreter link, which "data" refuses.
                archive.extractall("/", filter=replace_existing)

        await asyncio.to_thread(unpack)
    except (OSError, tarfile.TarError) as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        tar_path.unlink(missing_ok=True)
    session.send(Kind.SHIP_END, 0, error.encode())


async def _collect(session: _Session, roots: list[str]) -> None:
    """Handle COLLECT: stream a tar of `roots` back, TAR_END carrying an error message or empty."""
    loop = asyncio.get_running_loop()
    error = ""

    class Sink:
        """Streams tar output as frames from the worker thread."""

        def __init__(self) -> None:
            self.buffer = bytearray()

        def write(self, data: bytes) -> int:
            self.buffer += data
            while len(self.buffer) >= CHUNK:
                self.flush_one(CHUNK)
            return len(data)

        def flush_one(self, size: int) -> None:
            chunk = bytes(self.buffer[:size])
            del self.buffer[:size]

            async def send() -> None:
                session.send(Kind.TAR, 0, chunk)
                await session.writer.drain()

            asyncio.run_coroutine_threadsafe(send(), loop).result()

        def flush(self) -> None:
            if self.buffer:
                self.flush_one(len(self.buffer))

    # The names the ship skips: a venv the role made holds an absolute interpreter link the harness refuses.
    regenerable = _workspace_archive.skip_dirs(_workspace_archive.REGENERABLE)

    def write_tar() -> None:
        sink = Sink()
        with tarfile.open(fileobj=sink, mode="w|") as archive:  # type: ignore[call-overload]
            for root in roots:
                if os.path.lexists(root):
                    archive.add(root, arcname=root.lstrip("/"), filter=regenerable)
        sink.flush()

    try:
        await asyncio.to_thread(write_tar)
    except (OSError, tarfile.TarError) as exc:
        error = f"{type(exc).__name__}: {exc}"
    session.send(Kind.TAR_END, 0, error.encode())


async def _serve(session: _Session) -> int:
    """Handle frames until BYE (0) or the relay goes silent or away (87)."""
    ship_file = None
    ship_path: Path | None = None
    try:
        while True:
            frame = await asyncio.wait_for(read_frame(session.reader), session.lost_after_s)
            match frame.kind:
                case Kind.PING:
                    session.send(Kind.PONG)
                case Kind.SHIP:
                    if ship_file is None:
                        fd, name = tempfile.mkstemp(prefix="seal-ship-")
                        ship_file, ship_path = os.fdopen(fd, "wb"), Path(name)
                    ship_file.write(frame.payload)
                case Kind.SHIP_END:
                    if ship_file is not None and ship_path is not None:
                        ship_file.close()
                        session.spawn_task(_ship(session, ship_path))
                    else:
                        session.send(Kind.SHIP_END, 0, b"")
                    ship_file = ship_path = None
                case Kind.SPAWN:
                    await _spawn(session, frame)
                case Kind.STDIN | Kind.STDIN_EOF if frame.stream in session.children:
                    session.children[frame.stream].stdin_queue.put_nowait(
                        frame.payload if frame.kind is Kind.STDIN else None
                    )
                case Kind.SIGNAL if frame.stream in session.children:
                    session.children[frame.stream].kill_group(struct.unpack(">i", frame.payload)[0])
                case Kind.COLLECT:
                    session.spawn_task(_collect(session, [str(r) for r in json.loads(frame.payload)]))
                case Kind.BYE:
                    return 0
                case _:
                    raise ChannelError(f"unexpected {frame.kind.name}")
            await session.writer.drain()
    except (ChannelError, TimeoutError, OSError):
        return RELAY_LOST


async def main(relay: str, claim: str, *, lost_after_s: float = LOST_AFTER_S) -> int:
    """Run the pod's side of one session; return the exit status documented in the module docstring."""
    dialled = await _dial(relay, claim)
    if isinstance(dialled, int):
        return dialled
    reader, writer = dialled
    session = _Session(reader, writer, lost_after_s)
    try:
        try:
            hello = await asyncio.wait_for(read_frame(reader), lost_after_s)
        except (ChannelError, TimeoutError, OSError):
            return RELAY_LOST
        if hello.kind is not Kind.HELLO:
            return RELAY_LOST
        plan = _seal_selfcheck.Plan.from_json(json.loads(hello.payload)["plan"])
        if plan.relay is None:
            parts = urlsplit(relay)
            plan.relay = _seal_selfcheck.HostPort(parts.hostname or "", parts.port or 80)
        verdict = await asyncio.to_thread(_seal_selfcheck.run, plan)
        session.send(Kind.CHECK, 0, pack_json(verdict.to_json()))
        await writer.drain()
        if not verdict.enforced:
            return SEAL_NOT_ENFORCED
        return await _serve(session)
    finally:
        session.kill_all()
        for task in [*session.background, *(t for c in session.children.values() for t in c.tasks)]:
            task.cancel()
        with contextlib.suppress(OSError):
            writer.close()
            await writer.wait_closed()


def _run_cli() -> int:
    """`python -m flyte_agent_factory._seal_pod_entry <relay-url> <claim>`: what the role pod's task runs."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("relay")
    parser.add_argument("claim")
    parser.add_argument(
        "--lost-after", type=float, default=LOST_AFTER_S, help="seconds of silence before exit 87"
    )
    args = parser.parse_args()
    return asyncio.run(main(args.relay, args.claim, lost_after_s=args.lost_after))


if __name__ == "__main__":
    sys.exit(_run_cli())
