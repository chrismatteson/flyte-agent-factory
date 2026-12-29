"""The session channel between the harness and a sealed role pod.

The role pod's only network peer is the relay in the harness pod. After a one-time claim (`POST /session`) the
relay turns the connection into length-prefixed frames, `type:u8 | stream:u32 | len:u32 | payload`, and this
module's `PodHost` drives the pod over them: ship the work in, spawn engine processes and pump their stdio,
collect the work back, and watch a heartbeat. `PodProcess` is what an engine driver gets back: the subset of
`asyncio.subprocess.Process` the drivers use, so they run unchanged against a process in another pod.

`_seal_pod_entry` is the other end and imports the codec from here, so this module is stdlib plus
`_workspace_archive` only. Nothing the pod sends is trusted: frames are bounded, a collected tar goes through
the untrusted extractor into a fresh staging directory.

Also here: the `Launcher` protocol (start a role pod that dials a relay with a claim) and `LocalLauncher`,
which
runs the entry as a local subprocess with a scrubbed environment, for tests.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import fnmatch
import json
import logging
import os
import signal
import struct
import sys
import tarfile
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path, PurePosixPath
from typing import IO, Any, Protocol

from flyte_agent_factory import _workspace_archive

_log = logging.getLogger(__name__)

#: A larger length field is a protocol violation, not a big message: senders chunk to `CHUNK`.
MAX_FRAME = 1 << 20
CHUNK = 256 * 1024
_HEADER = struct.Struct(">BII")

PING_INTERVAL_S = 10.0
#: Three missed pings. The pod uses the same bound for "the relay is gone".
LOST_AFTER_S = 30.0
#: A collected tar larger than this is refused, not buffered: the pod is the adversary.
MAX_COLLECT_BYTES = 8 << 30

#: Exit status of a `PodProcess` when its pod was lost.
RELAY_LOST = 87

#: Environment a spawn may carry; anything else is dropped (and logged by name) unless the caller adds it.
ENV_ALLOW = frozenset(
    "PATH HOME LANG LC_ALL TERM TZ USER PYTHONUNBUFFERED CLAUDE_CONFIG_DIR CODEX_HOME "
    "AGENT_FACTORY_WORKSPACE "
    "AGENT_FACTORY_BRIDGE_RELAY UV_INDEX_URL PIP_INDEX_URL UV_EXCLUDE_NEWER ANTHROPIC_BASE_URL "
    "CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC DISABLE_AUTOUPDATER".split()
)


class Kind(IntEnum):
    """Frame types."""

    HELLO = 1
    CHECK = 2
    SHIP = 3
    SHIP_END = 4
    SPAWN = 5
    STDIN = 6
    STDIN_EOF = 7
    STDOUT = 8
    STDERR = 9
    EXIT = 10
    SIGNAL = 11
    COLLECT = 12
    TAR = 13
    TAR_END = 14
    PING = 15
    PONG = 16
    BYE = 17


class ChannelError(RuntimeError):
    """The channel broke the protocol, or the pod refused or lost a request."""


class ChannelLost(ChannelError):
    """The pod stopped answering (or closed the connection)."""


@dataclass(frozen=True)
class Frame:
    """One decoded frame."""

    kind: Kind
    stream: int
    payload: bytes


def encode(kind: Kind, stream: int, payload: bytes = b"") -> bytes:
    """Return one frame. `payload` over `MAX_FRAME` is a caller bug: chunk it."""
    if len(payload) > MAX_FRAME:
        raise ValueError(f"frame payload of {len(payload)} bytes exceeds {MAX_FRAME}")
    return _HEADER.pack(int(kind), stream, len(payload)) + payload


async def read_frame(reader: asyncio.StreamReader) -> Frame:
    """Read one frame; `ChannelLost` on EOF, `ChannelError` on a type or length the protocol forbids."""
    try:
        raw_kind, stream, length = _HEADER.unpack(await reader.readexactly(_HEADER.size))
        if length > MAX_FRAME:
            raise ChannelError(f"frame of {length} bytes exceeds {MAX_FRAME}")
        payload = await reader.readexactly(length) if length else b""
    except (asyncio.IncompleteReadError, ConnectionError) as exc:
        raise ChannelLost("connection closed") from exc
    try:
        kind = Kind(raw_kind)
    except ValueError:
        raise ChannelError(f"unknown frame type {raw_kind}") from None
    return Frame(kind, stream, payload)


def pack_json(obj: Any) -> bytes:
    """Return `obj` as a compact JSON payload."""
    return json.dumps(obj, separators=(",", ":")).encode()


def is_under_glob(path: str, pattern: str) -> bool:
    """Return True when absolute `path` is `pattern` or inside it, matching `*`/`?` within one component."""
    path_parts = PurePosixPath(path).parts
    pattern_parts = PurePosixPath(pattern).parts
    return len(path_parts) >= len(pattern_parts) and all(
        fnmatch.fnmatchcase(p, q) for p, q in zip(path_parts, pattern_parts, strict=False)
    )


def filter_env(env: dict[str, str], extra: Iterable[str] = ()) -> dict[str, str]:
    """Keep what a role pod may see: `ENV_ALLOW` plus `extra`. Dropped names (never values) are logged."""
    allowed = ENV_ALLOW | frozenset(extra)
    dropped = sorted(name for name in env if name not in allowed)
    if dropped:
        _log.info("sealed spawn: dropped environment names not allowed in the pod: %s", ", ".join(dropped))
    return {name: value for name, value in env.items() if name in allowed}


class _FrameSink:
    """A write-only file object for `tarfile` stream mode that sends what it is given as frames.

    Runs in a worker thread; each chunk is written and drained on the loop, so a slow pod slows the tar
    instead of buffering the whole work tree in memory.
    """

    def __init__(self, host: PodHost, kind: Kind, loop: asyncio.AbstractEventLoop) -> None:
        self._host, self._kind, self._loop = host, kind, loop
        self._pending = bytearray()

    def write(self, data: bytes) -> int:
        """Buffer `data`, sending full chunks."""
        self._pending += data
        while len(self._pending) >= CHUNK:
            self._send(bytes(self._pending[:CHUNK]))
            del self._pending[:CHUNK]
        return len(data)

    def flush(self) -> None:
        """Send what is buffered."""
        if self._pending:
            self._send(bytes(self._pending))
            self._pending.clear()

    def _send(self, chunk: bytes) -> None:
        asyncio.run_coroutine_threadsafe(self._host._send_drained(self._kind, 0, chunk), self._loop).result()


class _StdinWriter:
    """The `StreamWriter` subset the drivers use on a process's stdin."""

    def __init__(self, host: PodHost, stream: int) -> None:
        self._host, self._stream, self._closed = host, stream, False

    def write(self, data: bytes) -> None:
        """Send `data` to the process's stdin."""
        if self._closed:
            raise ChannelError("stdin is closed")
        for i in range(0, len(data), CHUNK):
            self._host._send(Kind.STDIN, self._stream, data[i : i + CHUNK])

    async def drain(self) -> None:
        """Wait until the connection has taken what was written."""
        await self._host._drain()

    def close(self) -> None:
        """Send EOF on stdin (once)."""
        if not self._closed:
            self._closed = True
            with contextlib.suppress(ChannelError):
                self._host._send(Kind.STDIN_EOF, self._stream)

    def is_closing(self) -> bool:
        """Return True once `close` was called."""
        return self._closed

    async def wait_closed(self) -> None:
        """Return at once: closing is a frame, not a pipe."""


class PodProcess:
    """A process in the role pod, with the `asyncio.subprocess.Process` surface the engine drivers use."""

    pid: int | None = None  # the pod's pids mean nothing here; drivers that killpg check for None

    def __init__(self, host: PodHost, stream: int) -> None:
        self._host, self._stream = host, stream
        self.stdin = _StdinWriter(host, stream)
        self.stdout = asyncio.StreamReader(limit=1 << 26)
        self.stderr = asyncio.StreamReader(limit=1 << 26)
        self.returncode: int | None = None
        self._done = asyncio.Event()

    async def wait(self) -> int:
        """Return the exit status once the process exited (or its pod was lost: 87)."""
        await self._done.wait()
        assert self.returncode is not None
        return self.returncode

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
        """Send `input`, close stdin, read both streams to EOF and wait; as `Process.communicate`."""
        if input is not None and self.returncode is None:
            self.stdin.write(input)
            await self.stdin.drain()
        self.stdin.close()
        out, err = await asyncio.gather(self.stdout.read(-1), self.stderr.read(-1))
        await self.wait()
        return out, err

    def send_signal(self, sig: int) -> None:
        """Signal the process's group in the pod (the process is a session leader there)."""
        self.signal_group(sig)

    def signal_group(self, sig: int) -> None:
        """Send `sig` to the process group; a finished process or a lost pod ignores it."""
        if self.returncode is None:
            with contextlib.suppress(ChannelError):
                self._host._send(Kind.SIGNAL, self._stream, struct.pack(">i", int(sig)))

    def terminate(self) -> None:
        """SIGTERM the group."""
        self.signal_group(signal.SIGTERM)

    def kill(self) -> None:
        """SIGKILL the group."""
        self.signal_group(signal.SIGKILL)

    def _finish(self, code: int) -> None:
        """Record the exit and end both output streams."""
        if self.returncode is None:
            self.returncode = code
            self.stdout.feed_eof()
            self.stderr.feed_eof()
            self._done.set()


class PodHost:
    """The harness end of one role pod's session, over the streams the relay hands to its session hook."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        secrets: Iterable[str] = (),
        ping_interval_s: float = PING_INTERVAL_S,
        lost_after_s: float = LOST_AFTER_S,
    ) -> None:
        """Wrap an already-switched connection. `secrets` are values that must never reach the pod's env."""
        self._reader, self._writer = reader, writer
        self._secrets = [s for s in secrets if s]
        self._ping_interval_s, self._lost_after_s = ping_interval_s, lost_after_s
        self._procs: dict[int, PodProcess] = {}
        self._next_stream = 1
        self._replies: asyncio.Queue[Frame] = asyncio.Queue()
        self._lost = False
        self._tasks: list[asyncio.Task[None]] = []
        self._signal_tasks: set[asyncio.Task[None]] = set()

    @property
    def lost(self) -> bool:
        """True once the pod stopped answering or the connection closed."""
        return self._lost

    async def start(self, key: str, plan: dict[str, Any]) -> dict[str, Any]:
        """Send HELLO{key, plan}, start the pump and heartbeat; return the pod's self-check verdict (JSON)."""
        self._tasks = [asyncio.create_task(self._pump()), asyncio.create_task(self._send_heartbeats())]
        self._send(Kind.HELLO, 0, pack_json({"key": key, "plan": plan}))
        frame = await self._reply(Kind.CHECK)
        return dict(json.loads(frame.payload))

    async def ship(self, roots: list[Path], skip: Iterable[str] = (), forbidden: Iterable[str] = ()) -> None:
        """Send `roots` into the pod at the same absolute paths, minus `skip` names and `forbidden` globs.

        Refuses before sending anything when a root is a symlink or lies inside a forbidden glob (a symlink
        root is checked by its target too); members under a forbidden glob are dropped.
        """
        patterns = [os.path.abspath(os.path.expanduser(p)) for p in forbidden]
        skipped = frozenset(skip)
        for root in roots:
            if not root.is_absolute():
                raise ValueError(f"shipped root {root} is not absolute")
            if root.is_symlink():
                raise ChannelError(f"shipped root {root} is a symlink")
            for pattern in patterns:
                if is_under_glob(str(root), pattern) or is_under_glob(os.path.realpath(root), pattern):
                    raise ChannelError(f"shipped root {root} is inside the forbidden path {pattern}")

        def filter_member(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
            absolute = "/" + member.name
            if skipped.intersection(PurePosixPath(absolute).parts):
                return None
            return None if any(is_under_glob(absolute, pattern) for pattern in patterns) else member

        def write_tar() -> None:
            sink = _FrameSink(self, Kind.SHIP, loop)
            with tarfile.open(fileobj=sink, mode="w|") as archive:  # type: ignore[call-overload]
                for root in roots:
                    archive.add(root, arcname=str(root).lstrip("/"), filter=filter_member)
            sink.flush()

        loop = asyncio.get_running_loop()
        await asyncio.to_thread(write_tar)
        self._send(Kind.SHIP_END, 0)
        await self._drain()
        error = (await self._reply(Kind.SHIP_END)).payload.decode("utf-8", "replace")
        if error:
            raise ChannelError(f"the pod could not unpack the shipped work: {error}")

    async def spawn(
        self,
        argv: list[str],
        *,
        env: dict[str, str],
        cwd: str | Path,
        files: dict[str, bytes] | None = None,
        extra_env: Iterable[str] = (),
    ) -> PodProcess:
        """Start `argv` in the pod in its own session, with `env` filtered to `ENV_ALLOW` plus `extra_env`.

        `files` (absolute path -> bytes) are written first. Refused, naming the variable, when an env value
        holds a registered secret.
        """
        pod_env = filter_env(env, extra_env)
        for name, value in pod_env.items():
            if any(secret in value for secret in self._secrets):
                raise ChannelError(f"environment variable {name} holds a secret value; not sent to the pod")
        stream = self._next_stream
        self._next_stream += 1
        proc = PodProcess(self, stream)
        self._procs[stream] = proc
        encoded = {path: base64.b64encode(data).decode() for path, data in (files or {}).items()}
        self._send(
            Kind.SPAWN,
            stream,
            pack_json({"argv": argv, "env": pod_env, "cwd": str(cwd), "files": encoded}),
        )
        await self._drain()
        return proc

    async def collect(
        self, roots: list[Path], staging: Path | None = None, dropped: list[str] | None = None
    ) -> Path:
        """Fetch `roots` back from the pod into a fresh staging directory and return it.

        The tar is the pod's word: it is extracted by the untrusted extractor, which refuses links out of the
        tree, absolute and `..` names, devices, and anything outside `roots`. Each root lands at
        `<staging>/<root without its leading slash>`. Given `dropped`, a link that is absolute or leaves its
        root is left out and listed there instead of refusing the whole tar.
        """
        self._send(Kind.COLLECT, 0, pack_json([str(r) for r in roots]))
        await self._drain()
        staging = staging or Path(tempfile.mkdtemp(prefix="seal-collect-"))
        fd, name = tempfile.mkstemp(prefix="seal-tar-")
        tar_path = Path(name)
        try:
            with os.fdopen(fd, "wb") as tar_file:
                await self._receive_tar(tar_file)
            within = [str(r).lstrip("/") for r in roots]
            await asyncio.to_thread(
                _workspace_archive.extract, tar_path, staging, untrusted=True, within=within, dropped=dropped
            )
        finally:
            tar_path.unlink(missing_ok=True)
        return staging

    async def close(self) -> None:
        """Tell the pod to exit, stop the pump and heartbeat, and close the connection."""
        if not self._lost:
            with contextlib.suppress(ChannelError, ConnectionError):
                self._send(Kind.BYE, 0)
                await self._drain()
        self._mark_lost()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._writer.close()
        with contextlib.suppress(ConnectionError, OSError):
            await self._writer.wait_closed()

    # -- internals ---------------------------------------------------------------------------------------

    def _send(self, kind: Kind, stream: int, payload: bytes = b"") -> None:
        """Queue one frame on the connection (atomic: a frame is one `write`)."""
        if self._lost:
            raise ChannelLost("the pod is lost")
        self._writer.write(encode(kind, stream, payload))

    async def _drain(self) -> None:
        try:
            await self._writer.drain()
        except ConnectionError as exc:
            self._mark_lost()
            raise ChannelLost("connection closed") from exc

    async def _send_drained(self, kind: Kind, stream: int, payload: bytes) -> None:
        self._send(kind, stream, payload)
        await self._drain()

    async def _reply(self, kind: Kind) -> Frame:
        """Wait for the next control reply of `kind`; `ChannelLost` if the pod is lost first."""
        frame = await self._read_next_reply()
        if frame.kind is not kind:
            raise ChannelError(f"expected {kind.name} from the pod, got {frame.kind.name}")
        return frame

    async def _read_next_reply(self) -> Frame:
        """Return the next control reply; the BYE sentinel `_mark_lost` queues means the pod is gone."""
        frame = await self._replies.get()
        if frame.kind is Kind.BYE:
            self._replies.put_nowait(frame)  # stay lost for the next waiter too
            raise ChannelLost("the pod was lost")
        return frame

    async def _receive_tar(self, sink: IO[bytes]) -> None:
        total = 0
        while True:
            frame = await self._reply_any({Kind.TAR, Kind.TAR_END})
            if frame.kind is Kind.TAR_END:
                if frame.payload:
                    raise ChannelError(
                        f"the pod could not collect: {frame.payload.decode('utf-8', 'replace')}"
                    )
                return
            total += len(frame.payload)
            if total > MAX_COLLECT_BYTES:
                raise ChannelError(f"collected tar exceeds {MAX_COLLECT_BYTES} bytes")
            sink.write(frame.payload)

    async def _reply_any(self, kinds: set[Kind]) -> Frame:
        frame = await self._read_next_reply()
        if frame.kind not in kinds:
            raise ChannelError(f"unexpected {frame.kind.name} from the pod")
        return frame

    def _mark_lost(self) -> None:
        """Fail everything waiting on the pod: processes exit 87, reply waiters wake with `ChannelLost`."""
        if self._lost:
            return
        self._lost = True
        for proc in self._procs.values():
            proc._finish(RELAY_LOST)
        self._replies.put_nowait(Frame(Kind.BYE, 0, b""))

    async def _pump(self) -> None:
        """Dispatch frames from the pod until the connection ends, a frame is invalid, or it goes silent."""
        try:
            while True:
                frame = await asyncio.wait_for(read_frame(self._reader), self._lost_after_s)
                self._dispatch(frame)
        except (ChannelError, TimeoutError):
            _log.warning("sealed pod session lost", exc_info=True)
        finally:
            self._mark_lost()

    def _dispatch(self, frame: Frame) -> None:
        proc = self._procs.get(frame.stream)
        match frame.kind:
            case Kind.PONG:
                pass  # any frame counts as liveness; the read itself reset the timer
            case Kind.STDOUT | Kind.STDERR if proc is not None:
                (proc.stdout if frame.kind is Kind.STDOUT else proc.stderr).feed_data(frame.payload)
            case Kind.EXIT if proc is not None:
                proc._finish(struct.unpack(">i", frame.payload)[0] if len(frame.payload) == 4 else -1)
            case Kind.CHECK | Kind.SHIP_END | Kind.TAR | Kind.TAR_END:
                self._replies.put_nowait(frame)
            case _:
                raise ChannelError(f"unexpected {frame.kind.name} on stream {frame.stream}")

    async def _send_heartbeats(self) -> None:
        while not self._lost:
            await asyncio.sleep(self._ping_interval_s)
            with contextlib.suppress(ChannelError):
                self._send(Kind.PING, 0)


class LaunchHandle(Protocol):
    """A launched role pod."""

    async def wait(self) -> int:
        """Return the pod entry's exit status; raise when the pod itself failed (evicted, preempted, ...)."""
        ...

    async def cancel(self) -> None:
        """Stop the pod."""
        ...


class Launcher(Protocol):
    """Starts a role pod that dials `relay_url` and claims its session with `claim`."""

    async def launch(self, relay_url: str, claim: str) -> LaunchHandle:
        """Start the pod and return a handle."""
        ...


class ChildActionHandle:
    """A launched pod that is an asyncio task awaiting a child action."""

    def __init__(self, task: asyncio.Future[int]) -> None:
        self._task = task

    async def wait(self) -> int:
        return await asyncio.shield(self._task)

    async def cancel(self) -> None:
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            # The child's own cancellation is the expected outcome; a cancellation aimed at the caller
            # (a timeout, a cancelled parent) must keep propagating, which `suppress` would swallow.
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise


class _LocalHandle:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc

    async def wait(self) -> int:
        return await self._proc.wait()

    async def cancel(self) -> None:
        if self._proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._proc.kill()
        await self._proc.wait()


class LocalLauncher:
    """Runs `_seal_pod_entry` as a local subprocess with a scrubbed environment: for tests, no cluster.

    The environment holds nothing of the harness's (no tokens, no `PATH` beyond the basics), as a role pod's
    would not. Stands in for the Flyte child action that production uses.
    """

    def __init__(
        self,
        *,
        extra_env: dict[str, str] | None = None,
        lost_after_s: float | None = None,
        entry: Sequence[str] | None = None,
    ) -> None:
        """`extra_env` joins the scrubbed environment; `lost_after_s` shortens the entry's heartbeat bound.

        `entry` is the argv run after `sys.executable`, in place of
        `-m flyte_agent_factory._seal_pod_entry`: a test runs a shim that wraps the real entry (the tests'
        PID-1 stand-in) instead of the module itself.
        """
        self._extra_env = extra_env or {}
        self._lost_after_s = lost_after_s
        self._entry = list(entry) if entry is not None else ["-m", "flyte_agent_factory._seal_pod_entry"]

    async def launch(self, relay_url: str, claim: str) -> LaunchHandle:
        """Start the entry against `relay_url` with `claim`."""
        package_root = str(Path(__file__).resolve().parent.parent)
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": os.environ.get("HOME", "/tmp"),
            "LANG": "C.UTF-8",
            "PYTHONPATH": package_root,
            "PYTHONDONTWRITEBYTECODE": "1",
            **self._extra_env,
        }
        argv = [sys.executable, *self._entry]
        if self._lost_after_s is not None:
            argv += ["--lost-after", str(self._lost_after_s)]
        # After `--`: a claim token is urlsafe base64 and may start with "-", which argparse takes as a flag.
        argv += ["--", relay_url, claim]
        return _LocalHandle(await asyncio.create_subprocess_exec(*argv, env=env))


__all__ = [
    "CHUNK",
    "ENV_ALLOW",
    "MAX_FRAME",
    "RELAY_LOST",
    "ChannelError",
    "ChannelLost",
    "ChildActionHandle",
    "Frame",
    "Kind",
    "LaunchHandle",
    "Launcher",
    "LocalLauncher",
    "PodHost",
    "PodProcess",
    "encode",
    "filter_env",
    "is_under_glob",
    "pack_json",
    "read_frame",
]
