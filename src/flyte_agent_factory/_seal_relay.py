"""The relay: the one network peer of a sealed role pod, running in the pod that launched the role.

One `Relay` per harness process listens on TCP and serves many roles, each behind its own key. A role pod
holds the key and nothing else: it is the engine's "token" for the model routes, and a path prefix
(`/k/<key>/`) for everything else. Routes:

* `POST /session` - the pod's one-time claim; the connection is then handed to the role's `on_session`
  (the frame channel, `_seal_channel`).
* the engine's model routes (`_seal_model.UPSTREAMS`), `Authorization: Bearer <key>` - the body is checked,
  the key is swapped for the real credential, the request goes to the fixed upstream over verified TLS and
  the response streams back byte for byte.
* `/k/<key>/index|files|push/...` - `_seal_proxy.SealProxy`'s policy (date-frozen PyPI, package files,
  `git push`), with file links rebased onto this relay.
* `/k/<key>/bridge/...` - the author's bridge CLIs (`_bridge`), only when the role has a `bridge_dir`.

Anything else, any `CONNECT` and any absolute-form target is a 403. Every request of a known role leaves one
line in its `proxy.jsonl` (no headers, no bodies, never the key or the credential), and every tool call in a
model request's conversation is judged by `_seal_guard.decide` and logged to `guard.jsonl`. Both logs are
written here, outside the pod, so the role cannot edit them.

Every response closes the connection; a request is re-framed, never passed on raw.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import re
import secrets
import socket
import stat
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import unquote

from . import _profile, _seal_guard, _seal_model, _seal_pod_spec
from ._bridge_common import ANSWERS as ANSWERS  # re-exported: the test pins it to the bridge's
from ._bridge_common import _write_atomic
from ._errors import REMOTE_ERRORS
from ._seal_proxy import (
    _HEAD_LIMIT,
    PYPI_FILES,
    PYPI_SIMPLE,
    Outcome,
    SealProxy,
    _BadRequestError,
    _parse_head,
    _read_head,
    _Request,
    _Upstream,
    stream_response,
    write_response,
)
from ._seal_spec import SealSpec

logger = logging.getLogger(__name__)
#: What reading a role's credential can raise short of a bug: none yet, or a file that does not read or parse.
CREDENTIAL_ERRORS: tuple[type[Exception], ...] = (*REMOTE_ERRORS, LookupError, AttributeError)

#: `_bridge.REQUESTS`; not imported because `_bridge` is the whole supervisor. A test pins the two together.
REQUESTS = "requests"
#: `_bridge.NOTES` and `_bridge.STOP`, likewise pinned: the POST subs of `flyte-note` and `end-project`.
NOTES = "notes"
STOP = "stop"
_NOTES_FILE = "notes.jsonl"
_BRIDGE_NAME = re.compile(r"[A-Za-z0-9._-]{1,128}")
_BRIDGE_REQUEST_LIMIT = 1 << 20
_BRIDGE_READ_LIMIT = 8 << 20
_SESSION_BODY_LIMIT = 4096
_UPSTREAM_SECONDS = 30
_PATH_LOG_CHARS = 256

SessionHandler = Callable[[asyncio.StreamReader, asyncio.StreamWriter, "RelayRole"], Awaitable[None]]


@dataclass
class RelayRole:
    """One role the relay serves: what it may reach, where its records go, who it hands its session to."""

    role_id: str
    spec: SealSpec
    #: `author`, `subagent`, `reviewer`, `judge`, `delegate` or `plain`. Only an author may push.
    kind: str
    #: `claude` or `codex`: which model routes the role has.
    engine: str
    #: Where `proxy.jsonl` and `guard.jsonl` are written (the record's role directory).
    log_dir: Path
    #: Called for every model request, so a refreshed token is seen. Never logged.
    credential: Callable[[], _seal_model.Credential]
    #: Called for every push request; the header value it returns replaces the role's own.
    push_auth: Callable[[], str] | None
    #: The author's bridge directory; None turns the bridge routes off.
    bridge_dir: Path | None
    #: Takes over the connection after a valid claim; it owns (and must close) the streams from then on.
    on_session: SessionHandler
    #: Awaited with each `flyte-note` before it is written, so a DONE finds the work already collected. A
    #: failure refuses the note (the CLI reports it and the session tries again).
    on_note: Callable[[str], Awaitable[None]] | None = None
    #: What `_seal_guard.decide` is given; the spec's task project and forbidden paths when None.
    guard_config: Mapping[str, Any] | None = None
    #: The role's working directory as the pod sees it, for the guard's relative paths.
    work_dir: str = ""
    #: Set when a second connection presented the burnt claim: the harness aborts the attempt.
    claim_reused: bool = field(default=False, init=False)


@dataclass(frozen=True)
class Claim:
    """What the launcher hands the pod (`relay_url`, `claim_token`) and the harness keeps (`key`)."""

    claim_token: str
    relay_url: str
    #: The role's key: the pod's model "token" and URL prefix. It goes to the pod over the channel only.
    key: str


@dataclass
class _Entry:
    role: RelayRole
    key: str
    claim_token: str
    proxy: SealProxy
    proxy_log: TextIO
    guard_log: TextIO
    claim_burnt: bool = False
    seen_calls: set[str] = field(default_factory=set)
    sessions: list[asyncio.StreamWriter] = field(default_factory=list)


def _matches(secret: str, offered: str) -> bool:
    return hmac.compare_digest(secret.encode(), offered.encode("utf-8", "replace"))


def _format_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _read_bearer(request: _Request) -> str:
    scheme, _, token = request.header("authorization").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def _strip_key_from_path(path: str) -> str:
    """Return `path` without its `/k/<key>` segment (wherever it is), shortened: what a log may say."""
    return re.sub(r"/k/[^/]+", "", path, count=1)[:_PATH_LOG_CHARS]


def _inspect(
    engine: str, body: bytes, headers: tuple[tuple[str, str], ...]
) -> tuple[str | None, str, list[tuple[str, str, dict[str, Any]]]]:
    """Parse a model request off the event loop: (refusal, model name, tool calls)."""
    refusal = _seal_model.find_body_refusal(engine, body, headers)
    if refusal:
        return refusal, _seal_model.read_model_name(body), []
    return None, _seal_model.read_model_name(body), list(_seal_model.extract_tool_calls(engine, body))


def _append_note(path: Path, record: dict[str, Any]) -> None:
    """Append one `notes.jsonl` line in one `write`, so the supervisor reading forward never sees half."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, (json.dumps(record) + "\n").encode())
    finally:
        os.close(fd)


def _read_regular(directory: Path, sub: str, name: str) -> bytes | None:
    """Return a regular file's bytes, or None if there is none; raise `PermissionError` for anything else.

    Opened relative to a directory descriptor with `O_NOFOLLOW` at both steps, so a link planted in either
    place is refused rather than followed. `O_NONBLOCK`: a FIFO must fail the type check, not hang the open.
    """
    try:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return None
    try:
        sub_fd = os.open(sub, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError:
        raise PermissionError(sub) from None
    finally:
        os.close(dir_fd)
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=sub_fd)
        except FileNotFoundError:
            return None
        except OSError:
            raise PermissionError(name) from None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > _BRIDGE_READ_LIMIT:
                raise PermissionError(name)
            with os.fdopen(fd, "rb", closefd=False) as handle:
                return handle.read(_BRIDGE_READ_LIMIT)
        finally:
            os.close(fd)
    finally:
        os.close(sub_fd)


class Relay:
    """The TCP relay; `start` it, `register` each role, `unregister` it when its role ends, `stop` at exit."""

    def __init__(
        self,
        *,
        upstreams: Mapping[str, _seal_model.Upstream] | None = None,
        pypi_simple: str = PYPI_SIMPLE,
        pypi_files: str = PYPI_FILES,
        push_remote: str | None = None,
        advertise_host: str | None = None,
        allow_http_upstreams_for_tests: bool = False,
    ) -> None:
        """Build a relay; the keyword arguments exist so tests can aim it at fake servers.

        `upstreams` replaces `_seal_model.UPSTREAMS`, `pypi_*` and `push_remote` replace the real index,
        file host and the spec's push remote, and `allow_http_upstreams_for_tests` permits plain http for
        them. The spec can never switch any of it on. `advertise_host` is the address pods are told to dial
        (default: the bound host, or this pod's IP when bound to every interface).
        """
        upstreams_ = _seal_model.UPSTREAMS if upstreams is None else upstreams
        self._targets = {
            engine: (_Upstream.parse(up.base_url, allow_http=allow_http_upstreams_for_tests), up.routes)
            for engine, up in upstreams_.items()
        }
        self._proxy_options = {
            "pypi_simple": pypi_simple,
            "pypi_files": pypi_files,
            "allow_http_upstreams_for_tests": allow_http_upstreams_for_tests,
        }
        self._push_remote = push_remote
        self._advertise = advertise_host
        self._entries: dict[str, _Entry] = {}
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._host = ""
        self.port = 0

    async def start(self, host: str = "0.0.0.0", port: int = 0) -> None:
        """Listen on `host:port` (port 0: pick one; read it back from `port`)."""
        self._server = await asyncio.start_server(self._serve, host, port, limit=_HEAD_LIMIT)
        self.port = self._server.sockets[0].getsockname()[1]
        self._host = self._advertise or host
        if self._host in ("0.0.0.0", "::", ""):
            try:
                self._host = socket.gethostbyname(socket.gethostname())
            except OSError:
                self._host = "127.0.0.1"

    async def ensure_started(self) -> None:
        """Start on the profile's `[seal] relay_port` unless already listening."""
        if self._server is None:
            shape = _seal_pod_spec.build_shape_from_profile(_profile.current())
            await self.start("0.0.0.0", shape.relay_port)

    @property
    def relay_url(self) -> str:
        """Where a role pod reaches this relay."""
        return f"http://{self._host}:{self.port}"

    def register(self, role: RelayRole) -> Claim:
        """Admit `role` and return its one-time claim and key; open its logs."""
        if self._server is None:
            raise RuntimeError("the relay is not started")
        if role.role_id in self._entries:
            raise ValueError(f"role {role.role_id!r} is already registered")
        role.log_dir.mkdir(parents=True, exist_ok=True)
        if role.bridge_dir is not None:
            for sub in (REQUESTS, ANSWERS):
                (role.bridge_dir / sub).mkdir(parents=True, exist_ok=True)
        proxy = SealProxy(
            role.spec,
            push_remote=(self._push_remote if role.kind == "author" else ""),
            push_auth=role.push_auth,
            **self._proxy_options,  # type: ignore[arg-type]
        )
        entry = _Entry(
            role=role,
            key=secrets.token_urlsafe(32),
            claim_token=secrets.token_urlsafe(32),
            proxy=proxy,
            proxy_log=(role.log_dir / "proxy.jsonl").open("a", encoding="utf-8"),
            guard_log=(role.log_dir / "guard.jsonl").open("a", encoding="utf-8"),
        )
        self._entries[role.role_id] = entry
        return Claim(entry.claim_token, self.relay_url, entry.key)

    def unregister(self, role_id: str) -> None:
        """End the role: its key and claim stop working, its session is closed and its logs are closed."""
        entry = self._entries.pop(role_id, None)
        if entry is None:
            return
        for writer in entry.sessions:
            writer.close()
        entry.proxy_log.close()
        entry.guard_log.close()

    async def stop(self) -> None:
        """Stop listening, end every role and drop open connections."""
        if self._server is not None:
            self._server.close()
        for role_id in list(self._entries):
            self.unregister(role_id)
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()
            self._server = None

    # --- connections ------------------------------------------------------------------------------

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        handed_over = False
        # An error escaping one connection ends only that connection's task: asyncio reports it through the
        # loop's exception handler ("Unhandled exception in client_connected_cb") and keeps serving.
        try:
            handed_over = await self._handle(reader, writer)
        finally:
            self._tasks.discard(task)
            if not handed_over:
                with contextlib.suppress(OSError, RuntimeError):
                    await writer.drain()
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()

    def _find(self, key: str) -> _Entry | None:
        """Return the role whose key is `key`; compares against every key so timing does not say which."""
        found = None
        for entry in self._entries.values():
            if _matches(entry.key, key):
                found = entry
        return found

    def _log(self, entry: _Entry | None, line: dict[str, Any]) -> None:
        """Append one `proxy.jsonl` line; a request that names no role is only warned about."""
        if entry is None:
            logger.warning(
                "seal relay: refused %s %s (%s)", line["method"], line["path_without_key"], line["refused"]
            )
            return
        text = json.dumps(line, separators=(",", ":"))
        entry.proxy_log.write(text.replace(entry.key, "<key>") + "\n")
        entry.proxy_log.flush()

    def _finish(
        self,
        entry: _Entry | None,
        request: _Request,
        path: str,
        started: float,
        outcome: Outcome,
        model: str = "",
    ) -> None:
        line: dict[str, Any] = {
            "at": _format_now(),
            "route": outcome.route,
            "method": request.method,
            "path_without_key": _strip_key_from_path(path),
            "status": outcome.status,
            "bytes_up": outcome.bytes_up,
            "bytes_down": outcome.bytes_down,
            "ms": round((time.monotonic() - started) * 1000),
        }
        if model:
            line["model"] = model
        if outcome.refused:
            line["refused"] = outcome.refused
        self._log(entry, line)

    @staticmethod
    def _deny(
        writer: asyncio.StreamWriter, request: _Request, route: str, rule: str, status: int = 403
    ) -> Outcome:
        body = f"denied by seal rule: {rule}\n".encode()
        return Outcome(route, status, rule, bytes_down=write_response(writer, request.method, status, body))

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bool:
        """Serve one connection; return True when it was handed to a role's session (not to be closed)."""
        started = time.monotonic()
        try:
            request_line, headers = _parse_head(await _read_head(reader))
            method, target, version = request_line.split(" ", 2)
            if not version.startswith("HTTP/1."):
                raise _BadRequestError("not an HTTP/1 request line")
        except (_BadRequestError, ValueError) as error:
            write_response(writer, "GET", 400, f"denied by seal rule: bad-request\n{error}".encode())
            return False
        request = _Request(method.upper(), target, tuple(headers))
        path, _, query = target.partition("?")
        entry: _Entry | None = None
        route_path = path
        if path.startswith("/k/"):
            segments = path.split("/", 3)
            entry = self._find(segments[2])
            route_path = "/" + (segments[3] if len(segments) > 3 else "")
        elif path != "/session":
            entry = self._find(_read_bearer(request))
        if request.method == "CONNECT" or not target.startswith("/"):
            rule = "connect" if request.method == "CONNECT" else "absolute-form"
            self._finish(entry, request, path, started, self._deny(writer, request, "none", rule))
            return False
        if ".." in unquote(path).split("/"):
            self._finish(entry, request, path, started, self._deny(writer, request, "none", "bad-path"))
            return False
        if path == "/session":
            return await self._handle_session(reader, writer, request, started)
        if entry is None:
            self._finish(None, request, path, started, self._deny(writer, request, "none", "bad-key"))
            return False
        try:
            if path.startswith("/k/"):
                outcome, model = (
                    await self._handle_keyed(reader, writer, entry, request, route_path, query),
                    "",
                )
            else:
                outcome, model = await self._handle_model(reader, writer, entry, request, path, query)
        except Exception:
            # Not the role's fault, so not its record's either; it sees the connection drop. The record says
            # 500, and the error goes on to `_serve`, which closes the connection while asyncio reports it.
            self._finish(entry, request, path, started, Outcome("none", 500, "internal-error"))
            raise
        self._finish(entry, request, path, started, outcome, model)
        return False

    # --- /session -----------------------------------------------------------------------------------

    async def _handle_session(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, request: _Request, started: float
    ) -> bool:
        if request.method != "POST":
            self._finish(
                None, request, "/session", started, self._deny(writer, request, "session", "method", 405)
            )
            return False
        try:
            length = int(request.header("content-length") or 0)
            if not 0 < length <= _SESSION_BODY_LIMIT:
                raise ValueError("body size")
            offered = json.loads(await asyncio.wait_for(reader.readexactly(length), _UPSTREAM_SECONDS))[
                "claim"
            ]
            if not isinstance(offered, str):
                raise ValueError("claim")
        except (ValueError, KeyError, TypeError, asyncio.IncompleteReadError, TimeoutError):
            self._finish(
                None, request, "/session", started, self._deny(writer, request, "session", "bad-claim")
            )
            return False
        match = None
        for entry in self._entries.values():
            if _matches(entry.claim_token, offered):
                match = entry
        if match is None or match.claim_burnt:
            if match is not None:
                match.role.claim_reused = True
            rule = "claim-reused" if match is not None else "bad-claim"
            self._finish(match, request, "/session", started, self._deny(writer, request, "session", rule))
            return False
        match.claim_burnt = True
        writer.write(b"HTTP/1.1 200 OK\r\nConnection: Upgrade\r\nUpgrade: seal-session\r\n\r\n")
        await writer.drain()
        match.sessions.append(writer)
        self._finish(match, request, "/session", started, Outcome("session", 200))
        # An error here reaches `_serve`, which closes the stream (not handed over); asyncio reports it.
        await match.role.on_session(reader, writer, match.role)
        return True

    # --- /k/<key>/... -------------------------------------------------------------------------------

    async def _handle_keyed(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        entry: _Entry,
        request: _Request,
        path: str,
        query: str,
    ) -> Outcome:
        if path.startswith("/bridge/"):
            if entry.role.bridge_dir is None or entry.role.kind != "author":
                return self._deny(writer, request, "bridge", "bridge-disabled")
            return await self._handle_bridge(reader, writer, entry.role, request, path)
        if path.startswith(("/index/", "/files/", "/push/")):
            host = request.header("host")
            # The role dials this host to reach us, so links on it are links it can follow; anything that
            # is not a plain host:port falls back to the address we advertised.
            base = f"http://{host}" if re.fullmatch(r"[A-Za-z0-9.:\[\]-]{1,255}", host) else self.relay_url
            return await entry.proxy.handle(reader, writer, request, path, query, f"{base}/k/{entry.key}")
        return self._deny(writer, request, "none", "unknown-route")

    # --- bridge ---------------------------------------------------------------------------------------

    async def _handle_bridge(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        role: RelayRole,
        request: _Request,
        path: str,
    ) -> Outcome:
        assert role.bridge_dir is not None
        bridge_dir = role.bridge_dir
        parts = path.split("/")  # "", "bridge", sub, name
        if len(parts) != 4 or not _BRIDGE_NAME.fullmatch(parts[3]) or not parts[3].strip("."):
            return self._deny(writer, request, "bridge", "bad-name")
        sub, name = parts[2], parts[3]
        posted = sub in (REQUESTS, NOTES, STOP) or (sub == ANSWERS and name.endswith(".gaveup"))
        if request.method == "POST" and posted:
            # `.gaveup` is the marker the ask CLI leaves in `answers/` when it stops waiting.
            try:
                length = int(request.header("content-length") or -1)
            except ValueError:
                length = -1
            if not 0 <= length <= _BRIDGE_REQUEST_LIMIT:
                return self._deny(writer, request, "bridge", "bad-length", 413)
            body = await _read_exact_body(reader, length, _UPSTREAM_SECONDS)
            if body is None:
                return self._deny(writer, request, "bridge", "short-body", 400)
            try:
                payload = json.loads(body)
            except ValueError:
                return self._deny(writer, request, "bridge", "not-json")
            if sub == NOTES:
                message = payload.get("message") if isinstance(payload, dict) else None
                if not isinstance(message, str):
                    return self._deny(writer, request, "bridge", "bad-note")
                try:
                    if role.on_note is not None:
                        await role.on_note(message)
                except REMOTE_ERRORS:  # a failed collect is the note's answer, not the relay's end
                    logger.exception(
                        "seal relay: collecting the work for a note of role %s failed", role.role_id
                    )
                    return self._deny(writer, request, "bridge", "collect-failed", 502)
                await asyncio.to_thread(_append_note, bridge_dir / _NOTES_FILE, {**payload, "id": name})
            else:
                # `end-project`'s file sits at the top of the bridge dir, not in a subdirectory.
                target = bridge_dir / f"{STOP}.json" if sub == STOP else bridge_dir / sub / name
                await asyncio.to_thread(_write_atomic, target, payload)
            return Outcome(
                "bridge", 200, bytes_up=length, bytes_down=write_response(writer, "POST", 200, b"ok\n")
            )
        if request.method == "GET" and sub in (REQUESTS, ANSWERS):
            try:
                data = await asyncio.to_thread(_read_regular, bridge_dir, sub, name)
            except PermissionError:
                return self._deny(writer, request, "bridge", "not-regular")
            if data is None:
                return Outcome("bridge", 404, bytes_down=write_response(writer, "GET", 404, b"not found\n"))
            sent = write_response(writer, "GET", 200, data, "application/json")
            return Outcome("bridge", 200, bytes_down=sent)
        return self._deny(
            writer, request, "bridge", "bridge-route", 405 if sub in (REQUESTS, ANSWERS) else 403
        )

    # --- model ------------------------------------------------------------------------------------------

    async def _read_body(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, request: _Request
    ) -> bytes | str:
        """Return the request body, or the rule that refuses it."""
        headers = dict(request.headers)
        if "chunked" in headers.get("transfer-encoding", "").lower():
            length = -1
        else:
            try:
                length = int(headers["content-length"])
            except (KeyError, ValueError):
                return "no-content-length"
            if not 0 <= length <= _seal_model.MAX_BODY_BYTES:
                return "body-too-large"
        if "expect" in headers:
            writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            await writer.drain()
        if length >= 0:
            body = await _read_exact_body(reader, length, _UPSTREAM_SECONDS * 20)
            return "short-body" if body is None else body
        # A malformed chunked body (a size that is not hex, a truncated or stalled chunk, a size line past the
        # stream's limit) is the role's error, refused like any other bad request, not a dropped connection.
        try:
            return await asyncio.wait_for(_read_chunked(reader), _UPSTREAM_SECONDS * 20)
        except (ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            return "bad-chunk"

    def _judge_calls(
        self, entry: _Entry, calls: list[tuple[str, str, dict[str, Any]]], secrets_: tuple[str, ...]
    ) -> None:
        """Judge each tool call not seen before and log it; log-only, the call has already run."""
        role = entry.role
        config = role.guard_config or {
            "task_project": role.spec.task_project,
            "forbidden_paths": list(role.spec.forbidden_paths),
        }
        for call_id, name, tool_input in calls:
            if call_id in entry.seen_calls:
                continue
            entry.seen_calls.add(call_id)
            try:
                decision = _seal_guard.decide(name, tool_input, config, cwd=role.work_dir)
                verdict, rule = ("allow" if decision.allow else "deny"), decision.rule
            except Exception:  # a guard that cannot judge says so; it never stops the traffic
                logger.exception("seal relay: guard failed on a %s call", name)
                verdict, rule = "error", "guard-error"
            line = {
                "ts": _format_now(),
                "role_id": role.role_id,
                "tool": name,
                "input": tool_input,
                "decision": verdict,
                "rule": rule,
                "call_id": call_id,
            }
            text = json.dumps(line)
            for secret in (entry.key, *secrets_):
                if secret:
                    text = text.replace(secret, "<redacted>")
            entry.guard_log.write(text + "\n")
        entry.guard_log.flush()

    async def _handle_model(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        entry: _Entry,
        request: _Request,
        path: str,
        query: str,
    ) -> tuple[Outcome, str]:
        role = entry.role
        upstream, routes = self._targets.get(role.engine, (None, {}))
        upstream_path = routes.get(path)
        if upstream is None or upstream_path is None:
            return self._deny(writer, request, "none", "unknown-route"), ""
        if request.method != "POST":
            return self._deny(writer, request, "model", "method", 405), ""
        body = await self._read_body(reader, writer, request)
        if isinstance(body, str):
            return self._deny(writer, request, "model", body, 413 if body == "body-too-large" else 400), ""
        refusal, model, calls = await asyncio.to_thread(_inspect, role.engine, body, request.headers)
        if refusal:
            return self._deny(writer, request, "model", refusal), model
        try:
            credential = await asyncio.to_thread(role.credential)
        except CREDENTIAL_ERRORS:  # no credential yet (or an unreadable one) is a 502, not the relay's end
            logger.exception("seal relay: no credential for role %s", role.role_id)
            return Outcome(
                "model",
                502,
                "no-credential",
                bytes_down=write_response(writer, "POST", 502, b"no credential\n"),
            ), model
        self._judge_calls(entry, calls, (credential.bearer, credential.account_id))
        outcome = await self._forward(
            writer, upstream, upstream_path, query, request, role.engine, credential, body
        )
        return outcome, model

    async def _forward(
        self,
        writer: asyncio.StreamWriter,
        upstream: _Upstream,
        upstream_path: str,
        query: str,
        request: _Request,
        engine: str,
        credential: _seal_model.Credential,
        body: bytes,
    ) -> Outcome:
        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(
                    upstream.host, upstream.port, ssl=upstream.ssl_context, limit=_HEAD_LIMIT
                ),
                _UPSTREAM_SECONDS,
            )
        except (OSError, TimeoutError):
            return Outcome(
                "model",
                502,
                "upstream-unreachable",
                bytes_down=write_response(writer, "POST", 502, b"upstream unreachable\n"),
            )
        try:
            target = f"{upstream.base_path}{upstream_path}" + (f"?{query}" if query else "")
            host = upstream.host if upstream.port in (80, 443) else f"{upstream.host}:{upstream.port}"
            head = f"POST {target} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n"
            head += f"Content-Length: {len(body)}\r\n"
            forwarded = _seal_model.rewrite_headers(engine, request.headers, credential)
            head += "".join(f"{name}: {value}\r\n" for name, value in forwarded)
            up_writer.write(head.encode("latin-1") + b"\r\n" + body)
            await up_writer.drain()
            outcome = await stream_response(up_reader, writer, "POST")
            return Outcome(
                "model", outcome.status, outcome.refused, bytes_up=len(body), bytes_down=outcome.bytes_down
            )
        except (
            OSError,
            TimeoutError,
            ValueError,
            IndexError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            _BadRequestError,
        ):
            logger.warning("seal relay: the model upstream failed mid-request")
            return Outcome("model", 502, "upstream-failed", bytes_up=len(body))
        finally:
            up_writer.close()


_RELAY: Relay | None = None


def get_relay() -> Relay:
    """Return this process's relay, creating it (not yet listening) on first use.

    `await get_relay().ensure_started()` before `register`: the listening port comes from the profile.
    """
    global _RELAY
    if _RELAY is None:
        _RELAY = Relay()
    return _RELAY


async def _read_exact_body(reader: asyncio.StreamReader, length: int, seconds: float) -> bytes | None:
    """Read a role's `length`-byte body; None when it ends early or stalls past `seconds` (a 400)."""
    try:
        return await asyncio.wait_for(reader.readexactly(length), seconds)
    except (asyncio.IncompleteReadError, TimeoutError):
        return None


#: A chunk-size line: hex digits only (no sign, no `0x`, no blanks), then an optional `;extension`.
_CHUNK_SIZE = re.compile(rb"([0-9A-Fa-f]{1,16})(?:;[^\r\n]*)?\r\n")


async def _read_chunked(reader: asyncio.StreamReader) -> bytes | str:
    """Read a chunked body; `ValueError` for a size line that is not hex, "body-too-large" past the limit."""
    body = bytearray()
    while True:
        match = _CHUNK_SIZE.fullmatch(await reader.readuntil(b"\r\n"))
        if match is None:
            raise ValueError("bad chunk size")
        size = int(match.group(1), 16)
        if size == 0:
            while (await reader.readuntil(b"\r\n")) != b"\r\n":
                pass
            return bytes(body)
        if len(body) + size > _seal_model.MAX_BODY_BYTES:
            return "body-too-large"
        body += await reader.readexactly(size)
        if await reader.readexactly(2) != b"\r\n":
            raise ValueError("chunk not followed by CRLF")
