"""Headless Gemini process and the seam for the shared engine adapter."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, Literal, cast

from . import (
    _account_lease,
    _account_safety,
    _author,
    _gemini_containment,
    _gemini_credentials,
    _gemini_refusal,
    _gemini_runtime,
    _gemini_secret,
    _gemini_turns,
    _names,
    _session_config,
    _session_setup,
    _state_store,
    _timeline,
    _unprivileged,
    _usage,
)
from ._author_session import AuthorProcess
from ._bridge_common import _write_atomic
from ._coordinator_events import CoordinatorEvent, _read_process_event
from ._errors import REMOTE_ERRORS
from ._state_store import Store

_STATUS_IN_TEXT = re.compile(r"\b(403|429|401)\b")
_LEAF_DEPTH = 8
_LEAF_LIMIT = 10_000
_OUTPUT_LIMIT = 4 * 1024 * 1024
#: Recent stderr lines kept for an exit report, and the longest line kept of each.
_TAIL_LINES = 400
_TAIL_LINE_CHARS = 1000
_HANDSHAKE_TIMEOUT = 5.0
_CLI = "/opt/antigravity/agy"


def _structured(value: object) -> tuple[int | None, str] | None:
    """Return (status, text) for an error field, or None when it carries nothing."""
    if isinstance(value, dict):
        text = json.dumps(value)
        if isinstance(value.get("message"), str):
            text += " " + value["message"]
        code = value.get("code")
        status = code if type(code) is int else None
    elif isinstance(value, str) and value:
        text, status = value, None
    else:
        return None
    if status is None:
        # A 429 or 403 in a structured error is the response status, unlike the same digits in free text.
        found = _STATUS_IN_TEXT.search(text)
        status = int(found.group(1)) if found else None
    return status, text


def _result_of(doc: object) -> dict[str, Any] | None:
    """Return the result of a stream-json result event or of a single-document json reply."""
    if not isinstance(doc, dict):
        return None
    if doc.get("event") == "result":
        result = doc.get("result")
    elif "event" not in doc and isinstance(doc.get("result"), dict):
        result = doc["result"]
    elif "event" not in doc and "status" in doc:
        result = doc
    else:
        return None
    return result if isinstance(result, dict) else None


def _diagnostics(doc: object, *, exit_failed: bool, depth: int = 3) -> list[tuple[int | None, str]]:
    """Return what a stdout document says went wrong, if its turn failed.

    A successful turn's prose may discuss HTTP errors, so a SUCCESS result counts only when the exit
    code or finished_reason says it failed anyway.
    """
    if isinstance(doc, list):
        # Gemini's streaming error body is an array of documents; the depth bound keeps hostile nesting cheap.
        if depth <= 0:
            return []
        return [d for item in doc for d in _diagnostics(item, exit_failed=exit_failed, depth=depth - 1)]
    if not isinstance(doc, dict):
        return []
    result = _result_of(doc)
    if result is not None:
        if result.get("status") == "SUCCESS" and not (exit_failed or result.get("finished_reason")):
            return []
        found = [_structured(result.get(field)) for field in ("error", "message")]
        # With an error present, `response` is the model's prose about it; without one it is the older
        # CLIs' only diagnostic.
        if not any(found) and (exit_failed or result.get("status") != "SUCCESS"):
            found.append(_structured(result.get("response")))
    elif doc.get("event") == "error":
        found = [_structured(doc.get("error")), _structured(doc.get("message"))]
    else:
        found = [_structured(doc.get("error"))]
    return [item for item in found if item is not None]


def _leaf_diagnostics(doc: object) -> list[tuple[int | None, str]]:
    """Return every string and number in a failed turn's stdout document that names a refusal.

    Gemini's error shapes vary (`type`, `event`, `status`, `finished_reason`, `error_code`, nested `data`),
    and a missed suspension notice costs the account, so a failed turn is scanned whole, not field by field.
    Only leaves that classify are returned, so ordinary output stays out of the owner's report. Depth and leaf
    count are bounded; stdout is already capped, but hostile nesting must stay cheap.
    """
    found: list[tuple[int | None, str]] = []
    pending: list[tuple[object, str, int]] = [(doc, "", 0)]
    seen = 0
    while pending and seen < _LEAF_LIMIT:
        value, key, depth = pending.pop()
        if isinstance(value, dict) and depth < _LEAF_DEPTH:
            pending.extend((v, str(k), depth + 1) for k, v in value.items())
            continue
        if isinstance(value, list) and depth < _LEAF_DEPTH:
            pending.extend((v, key, depth + 1) for v in value)
            continue
        seen += 1
        # bool is an int subclass; `true` is not a status code.
        if type(value) is int:
            status, text = value, f"{key}: {value}"
        elif isinstance(value, str):
            status, text = None, value
        else:
            continue
        # `response` is the model's prose about the failure: it may name a stop, never a rate limit.
        if (
            _account_safety.is_disabled(status, text)
            or _account_safety.is_bad_credential(status, text)
            or (key != "response" and _account_safety.is_rate_limit(status, text))
        ):
            found.append((status, text))
    return found


def _parse_stdout(stdout: bytes) -> tuple[list[object], list[str]]:
    """Split stdout into JSON documents and stray text lines.

    One pretty-printed `--output-format json` document spans lines, so try the whole output first.
    """
    text = stdout.decode(errors="replace")
    decoder = json.JSONDecoder()
    docs: list[object] = []
    stray: list[str] = []
    pos = 0
    while pos < len(text):
        if text[pos].isspace():
            pos += 1
            continue
        try:
            doc, end = decoder.raw_decode(text, pos)
        except ValueError:
            # An unfinished JSON document can contain model prose; never classify its lines as diagnostics.
            if text[pos] in '{["':
                break
            end = text.find("\n", pos)
            if end < 0:
                end = len(text)
            stray.append(text[pos:end])
        else:
            docs.append(doc)
        pos = end
    return docs, stray


def _partial_error(document: bytes) -> tuple[int | None, str] | None:
    """Read only error fields belonging to a confirmed failure in a JSON prefix."""
    text = document.decode(errors="replace")
    decoder = json.JSONDecoder()
    missing = object()

    def whitespace(pos: int) -> int:
        while pos < len(text) and text[pos] in " \t\r\n":
            pos += 1
        return pos

    # JSONDecoder requires closed objects; retain their complete members while still using it for values.
    def value(pos: int, path: tuple[str, ...]) -> tuple[object, int, bool]:
        pos = whitespace(pos)
        if pos == len(text):
            return missing, pos, False
        if text[pos] == "{":
            result: dict[str, object] = {}
            pos = whitespace(pos + 1)
            if pos < len(text) and text[pos] == "}":
                return result, pos + 1, True
            while pos < len(text):
                if text[pos] != '"':
                    raise ValueError("invalid object key")
                try:
                    key, pos = decoder.raw_decode(text, pos)
                except json.JSONDecodeError as exc:
                    if exc.msg != "Unterminated string starting at":
                        raise
                    return result, len(text), False
                if not isinstance(key, str):
                    raise ValueError("invalid object key")
                pos = whitespace(pos)
                if pos == len(text):
                    return result, pos, False
                if text[pos] != ":":
                    raise ValueError("missing colon")
                item, pos, complete = value(pos + 1, (*path, key))
                if item is not missing:
                    result[key] = item
                if not complete:
                    return result, pos, False
                pos = whitespace(pos)
                if pos == len(text):
                    return result, pos, False
                if text[pos] == "}":
                    return result, pos + 1, True
                if text[pos] != ",":
                    raise ValueError("missing comma")
                pos = whitespace(pos + 1)
                if pos < len(text) and text[pos] == "}":
                    raise ValueError("trailing comma")
            return result, pos, False
        try:
            item, end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError as exc:
            # A partial string is useful only inside the designated error field. json.loads
            # still validates escapes; arbitrary response prose must never reach classification.
            if (
                path[-1:] in (("error",), ("message",))
                and exc.msg == "Unterminated string starting at"
                and exc.pos == pos
            ):
                try:
                    return json.loads(text[pos:] + '"'), len(text), False
                except ValueError:
                    pass
            return missing, len(text), False
        if end == len(text) and not isinstance(item, (str, dict, list)):
            # A number at a chunk boundary may still grow (403 can become 4030).
            return missing, end, False
        if end < len(text) and text[end] not in " \t\r\n,}]":
            raise ValueError("invalid value delimiter")
        return item, end, True

    try:
        doc, _, _ = value(0, ())
    except (ValueError, RecursionError):
        return None
    if not isinstance(doc, dict):
        return None
    event = doc.get("event")
    if event == "error":
        error = doc.get("error")
    elif event == "result" and isinstance(doc.get("result"), dict):
        result = doc["result"]
        error = result.get("error") if result.get("status") == "ERROR" else None
    elif event is None and doc.get("status") == "ERROR":
        error = doc.get("error")
    else:
        return None
    return _structured(error)


class _OutputLimitExceeded(ValueError):
    pass


class GeminiProcess:
    """Run one agy headless process per turn, retaining its explicit conversation ID."""

    # The supervisor reads this on every pump tick (`_author._assert_logged_in`). A rejected or expired Gemini
    # login is not a flag here: it ends the turn as `auth_failure` and the refusal path stops the run.
    login_expired = False

    def __init__(
        self,
        *,
        cwd: Path,
        env: dict[str, str],
        command: str = _CLI,
        model: str = "",
        effort: str = "",
        conversation_id: str | None = None,
        pending_file: Path | None = None,
        report: Callable[[int | None, str], None] | None = None,
        on_turn: Callable[[str], None] | None = None,
    ) -> None:
        self.cwd, self.env, self.command = cwd, env, command
        self.model, self.effort, self.conversation_id = model, effort, conversation_id
        self.limit_hit_at: float | None = None
        self.limit_seen_wall: float | None = None
        self.limit_text = ""
        self.limited_until: float | None = None
        self.auth_failure = ""
        self.last_message = ""
        self.failure_reason = ""
        # The same contract as the other processes' `tail`, which the supervisor prints on a non-zero exit.
        # Only stderr, never stdout: stdout carries the model's response and so the conversation. stderr can
        # quote the login, so each line is masked by `_login` before it is kept.
        self.tail: deque[str] = deque(maxlen=_TAIL_LINES)
        self._login = _gemini_credentials.LoginValues(env)
        self.coordinator_refusal: Literal["disabled", "bad_credential"] | None = None
        self.coordinator_turn_pending = False
        self.usage: dict[str, float] = {}
        #: Each finished turn's `_gemini_turns.build_record`; `on_turn` gets its timeline row.
        self.turn_records: list[dict[str, Any]] = []
        self._on_turn = on_turn
        self._submitted_since_limit = False
        #: What the supervisor's idle and limit checks read; see `last_output`. `output_count` only grows, by
        #: the characters of each answer, and `last_submission` is (text, `time.monotonic()`, `output_count`).
        self.output_count = 0
        self.last_submission: tuple[str, float, int] | None = None
        self._last_output: float | None = None
        self._reported: set[tuple[int | None, str]] = set()
        self._returncode: int | None = None
        self._wait_result = 0
        self._proc: asyncio.subprocess.Process | None = None
        self._process_groups: set[int] = set()
        self._group_handles: dict[int, int] = {}
        # Each started shim's proof pipe, nonce and process (`_gemini_containment`), until its proof is read.
        self._proofs: dict[int, tuple[int, bytes, asyncio.subprocess.Process]] = {}
        self._proof_results: dict[int, _gemini_containment.ProofResult] = {}
        self._unproven = False
        self._turn: asyncio.Task[None] | None = None
        self._stopping = False
        self._report = report
        self._queue_lock = asyncio.Lock()
        self._pending_file = pending_file or _session_config.STATE_ROOT / "gemini-pending.json"
        self._conversation_file = self._pending_file.with_name(self._pending_file.name + "-conversation")
        self._turns_file = self._pending_file.with_name("gemini-turns.jsonl")
        if self.conversation_id is None:
            try:
                self.conversation_id = json.loads(self._conversation_file.read_text()) or None
            except FileNotFoundError:
                pass
        try:
            self._queued: list[str] = json.loads(self._pending_file.read_text())
        except FileNotFoundError:
            self._queued = []
        self._execution_file = self._pending_file.with_name(self._pending_file.name + "-execution")
        self._execution = ["unknown"] * len(self._queued)
        try:
            state = json.loads(self._execution_file.read_text())
            if (
                isinstance(state, dict)
                and state.get("queue") == self._queued
                and isinstance(state.get("execution"), list)
                and len(state["execution"]) == len(self._queued)
                and all(item in ("unstarted", "started", "unknown") for item in state["execution"])
            ):
                self._execution = state["execution"]
        except (FileNotFoundError, ValueError):
            pass
        self._restored_pending = bool(self._queued)
        self._flush: asyncio.Task[None] | None = None

    @property
    def returncode(self) -> int | None:
        """Return a failed turn's exit code, or None while running or idle."""
        return self._returncode

    @property
    def last_output(self) -> float | None:
        """`time.monotonic()` of the session's last sign of work: now while a turn runs.

        agy writes nothing until it answers, so a running turn is the only liveness there is. A hung one
        is bounded by `--print-timeout`, and the pump's `BUSY_CEILING_S` stops quiet-but-running holding
        off nudges forever.
        """
        return time.monotonic() if self.running else self._last_output

    @property
    def running(self) -> bool:
        """Return whether a turn is active."""
        return self._turn is not None and not self._turn.done()

    def terminated(self) -> bool:
        """Confirm the last child and its process group are gone."""
        if self._proc is not None and self._proc.returncode is None:
            return False
        for pid in self._process_groups.copy():
            try:
                os.killpg(pid, 0)
            except ProcessLookupError:
                self._process_groups.remove(pid)
                handle = self._group_handles.pop(pid, None)
                if handle is not None:
                    os.close(handle)
                continue
            return False
        return True

    def descendants_contained(self) -> bool:
        """Confirm every turn's shim exited after proving it had no descendants left.

        One unproven turn (a killed shim, a missing subreaper, a reap that timed out) fails every later
        check: its descendants may still hold the credential.
        """
        if not self.terminated():
            return False
        for pid, (fd, _, proc) in list(self._proofs.items()):
            if proc.returncode is None:
                return False  # not reaped yet; look again
            try:
                # Only the shim's "every descendant reaped" exit counts: its other statuses (timeout, error,
                # no subreaper) prove nothing even when the pipe holds the nonce, and a signal-killed shim
                # (negative status) was killed whatever the pipe holds.
                proven = (
                    proc.returncode == _gemini_containment.CONTAINED_EXIT
                    and self._proof_result(proc).contained
                )
            finally:
                os.close(fd)
                del self._proofs[pid]
                self._proof_results.pop(pid, None)
            self._unproven = self._unproven or not proven
        return not self._unproven

    def _proof_result(self, proc: asyncio.subprocess.Process) -> _gemini_containment.ProofResult:
        """Read the exited shim's proof pipe once: reading consumes it, so keep the result."""
        if proc.pid not in self._proofs or proc.returncode is None:
            return _gemini_containment.UNPROVEN
        if proc.pid not in self._proof_results:
            fd, nonce, _ = self._proofs[proc.pid]
            self._proof_results[proc.pid] = _gemini_containment.read_result(fd, nonce)
        return self._proof_results[proc.pid]

    def _agy_status(self, proc: asyncio.subprocess.Process) -> int:
        """`agy`'s exit status as the shim reported it; nonzero when the shim did not finish cleanly."""
        if proc.returncode == _gemini_containment.CONTAINED_EXIT:
            status = self._proof_result(proc).agy_status
            if status is not None:
                return status
        return proc.returncode or 1

    def reports_quiescent(self) -> bool:
        """Confirm the stopped process has no remaining report-producing reader."""
        return self._stopping and (self._turn is None or self._turn.done())

    @staticmethod
    def _write_journal(path: Path, value: object) -> None:
        # The shared atomic writer prevents torn JSON but does not sync it to storage.
        _write_atomic(path, value)
        with path.open("rb") as stream:
            os.fsync(stream.fileno())
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _save_pending(self) -> None:
        self._pending_file.parent.mkdir(parents=True, exist_ok=True)
        if len(self._execution) != len(self._queued):
            self._execution = ["unknown"] * len(self._queued)
        # Invalidate first so an identical later queue cannot reuse stale execution state.
        self._write_journal(self._execution_file, {})
        self._write_journal(self._pending_file, self._queued)
        self._write_journal(self._execution_file, {"queue": self._queued, "execution": self._execution})

    async def submit(self, text: str, *, label: str = "") -> bool:
        """Journal a direction before starting or queuing its turn."""
        async with self._queue_lock:
            if self._restored_pending or (
                self._report is not None and (self._stopping or (self._queued and not self.running))
            ):
                return False
            self._queued.append(text)
            self._execution.append("unstarted")
            self._save_pending()
            self._stopping = False
            if not self.running:
                await self._start_pending()
        return True

    async def start_accepted(self) -> bool:
        """Start a direction that has already been journaled by the adapter."""
        async with self._queue_lock:
            if self._restored_pending or self._stopping or not self._queued or self.running:
                return False
            await self._start_pending()
            return True

    async def _start_pending(self) -> None:
        argv = [
            self.command,
            "--print-timeout",
            "900s",
            "-p",
            self._queued[0],
            "--output-format",
            "stream-json",
        ]
        if self.model:
            argv += ["--model", self.model]
        if self.effort:
            argv += ["--effort", self.effort]
        if self.conversation_id:
            argv += ["--conversation", self.conversation_id]
        self._returncode, self.auth_failure, self.last_message = None, "", ""
        self._wait_result = 0
        self.failure_reason = ""
        self._reported.clear()
        self._login.remember()
        # The wrapper cannot exec until the pidfd has been checked against its group.
        ready_read, ready_write = os.pipe()
        go_read, go_write = os.pipe()
        proof_read, proof_write = os.pipe()
        shim = _gemini_containment.shim_argv(sys.executable, go_read, ready_write, proof_write, argv)
        spawning = asyncio.create_task(
            _unprivileged.spawn(
                "a Gemini turn",
                *shim,
                pass_fds=(go_read, ready_write, proof_write),
                cwd=str(self.cwd),
                env={k: v for k, v in self.env.items() if not k.startswith(("LD_", "DYLD_", "PYTHON"))},
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        )
        handle = None
        proc = None
        started = False
        try:
            try:
                proc = await asyncio.shield(spawning)
            except asyncio.CancelledError:
                proc = await spawning
                self._proc = proc
                raise
            self._proc = proc
            os.close(go_read)
            os.close(ready_write)
            os.close(proof_write)
            go_read = ready_write = proof_write = -1
            try:
                handle = os.pidfd_open(self._proc.pid)
            except (AttributeError, OSError) as exc:
                raise RuntimeError("Cannot open Gemini pidfd") from exc

            loop = asyncio.get_running_loop()
            ready = loop.create_future()

            def read_ready() -> None:
                if not ready.done():
                    try:
                        ready.set_result(os.read(ready_read, 1))
                    except OSError as exc:
                        ready.set_exception(exc)

            loop.add_reader(ready_read, read_ready)
            try:
                async with asyncio.timeout(_HANDSHAKE_TIMEOUT):
                    if await ready != b"x":
                        raise RuntimeError("Gemini wrapper handshake failed")
            finally:
                loop.remove_reader(ready_read)
            try:
                signal.pidfd_send_signal(handle, 0, None, 1 << 2)
            except (AttributeError, OSError) as exc:
                raise RuntimeError("Gemini pidfd group signaling unavailable") from exc
            # Persist before releasing the wrapper: after this point execution is ambiguous on crash.
            self._execution[0] = "started"
            self._save_pending()
            nonce = _gemini_containment.new_nonce()
            os.write(go_write, b"x" + nonce)
            self._process_groups.add(self._proc.pid)
            self._group_handles[self._proc.pid] = handle
            self._proofs[self._proc.pid] = (proof_read, nonce, self._proc)
            handle = None
            proof_read = -1
            started = True
        finally:
            for fd in (ready_read, ready_write, go_read, go_write, proof_read, proof_write):
                if fd >= 0:
                    os.close(fd)
            if handle is not None:
                os.close(handle)
            if not started and proc is not None:
                # Before go, only the wrapper exists and its PID cannot be reused
                # while asyncio still owns the live child.
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                await proc.wait()
        self._submitted_since_limit = True
        self.last_submission = (self._queued[0], time.monotonic(), self.output_count)
        self._turn = asyncio.create_task(self._read_turn(self._proc))

    async def _drain(self, finished: asyncio.Task[None] | None = None) -> None:
        if finished is not None:
            await asyncio.wait({finished})
        async with self._queue_lock:
            if self._queued and not self.running and not self._stopping:
                await self._start_pending()

    async def _read_turn(self, proc: asyncio.subprocess.Process) -> None:
        async def read_stderr(stream: asyncio.StreamReader) -> bytes:
            data = bytearray()
            while chunk := await stream.read(65536):
                data.extend(chunk)
                if len(data) > _OUTPUT_LIMIT:
                    raise _OutputLimitExceeded("Gemini output exceeded limit")
                self._report_plain_refusal(bytes(data), proc)
            return bytes(data)

        async def read_stdout(stream: asyncio.StreamReader) -> bytes:
            data = bytearray()
            # json.loads needs a complete document; track its boundaries without repeatedly parsing
            # growing output, and keep model text inside it out of the plain-refusal path.
            plain = bytearray()
            document = bytearray()
            depth = 0
            in_string = escaped = plain_content = False
            while chunk := await stream.read(65536):
                data.extend(chunk)
                if len(data) > _OUTPUT_LIMIT:
                    raise _OutputLimitExceeded("Gemini output exceeded limit")
                for byte in chunk:
                    if document or (not plain_content and byte in (ord("{"), ord("["))):
                        document.append(byte)
                        if in_string:
                            if escaped:
                                escaped = False
                            elif byte == ord("\\"):
                                escaped = True
                            elif byte == ord('"'):
                                in_string = False
                        elif byte == ord('"'):
                            in_string = True
                        elif byte in (ord("{"), ord("[")):
                            depth += 1
                        elif byte in (ord("}"), ord("]")):
                            depth -= 1
                            if depth == 0:
                                reported = False
                                try:
                                    self._report_error(bytes(document), proc)
                                    reported = True
                                finally:
                                    if not reported:
                                        with contextlib.suppress(TimeoutError):
                                            await asyncio.wait_for(proc.wait(), 1)
                                document.clear()
                                plain.clear()
                                plain_content = False
                    elif byte == ord("\n"):
                        self._report_plain_refusal(bytes(plain), proc, stdout=True)
                        plain.clear()
                        plain_content = False
                    else:
                        plain.append(byte)
                        plain_content = plain_content or byte not in b" \t\r\v\f"
                if document and (diagnostic := _partial_error(bytes(document))) is not None:
                    self._report_diagnostic(*diagnostic, proc)
                if not document:
                    self._report_plain_refusal(bytes(plain), proc, stdout=True)
            return bytes(data)

        assert proc.stdout is not None and proc.stderr is not None
        try:
            readers = [
                asyncio.create_task(read_stdout(proc.stdout)),
                asyncio.create_task(read_stderr(proc.stderr)),
            ]
            try:
                stdout, stderr = await asyncio.gather(*readers)
            finally:
                for reader in readers:
                    if not reader.done():
                        reader.cancel()
                await asyncio.gather(*readers, return_exceptions=True)
            await proc.wait()
        except _OutputLimitExceeded:
            self._signal_group(proc.pid, signal.SIGKILL)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), 1)
            self.failure_reason = "output limit exceeded"
            self._last_output = time.monotonic()
            self._returncode = self._wait_result = 1
            return
        self._last_output = time.monotonic()
        agy_status = self._agy_status(proc)
        docs, stray = _parse_stdout(stdout)
        result = next((r for doc in reversed(docs) if (r := _result_of(doc)) is not None), None)
        # Successful responses may discuss HTTP errors; only diagnostics are refusals.
        failed = (
            agy_status != 0
            or not isinstance(result, dict)
            or result.get("status") != "SUCCESS"
            or bool(result.get("finished_reason"))
        )
        self._wait_result = (agy_status or 1) if failed else 0
        stderr_text = stderr.decode(errors="replace")
        # The login file may have been rewritten by a token refresh during the turn. Mask, then cut: a token
        # across the cut would otherwise be half shown.
        self._login.remember()
        self.tail.extend(
            self._login.scrub(line)[:_TAIL_LINE_CHARS] for line in stderr_text.splitlines()[-_TAIL_LINES:]
        )
        diagnostics: list[tuple[int | None, str]] = []
        agy_response = ""
        if failed:
            for doc in docs:
                diagnostics += _diagnostics(doc, exit_failed=agy_status != 0)
                diagnostics += _leaf_diagnostics(doc)
            # What agy said went wrong, for the turn record: the stream's own diagnostics (before the stray
            # and stderr lines are added), else the last line it wrote to stderr.
            said = [text for _, text in diagnostics if text.strip()]
            stderr_lines = [line for line in stderr_text.splitlines() if line.strip()]
            agy_response = self._login.scrub(said[0] if said else (stderr_lines[-1] if stderr_lines else ""))
            # Plain-text stdout is not a protocol event; keep only lines that name a refusal.
            for line in stray:
                if any(self._classify([(None, line)])):
                    diagnostics.append((None, line))
            if stderr_text:
                diagnostics.append((None, stderr_text))
            if self._report is not None:
                for status, text in diagnostics:
                    if (status, text) not in self._reported:
                        self._reported.add((status, text))
                        self._report(status, text)
        if not failed:
            self.limit_hit_at, self.limit_seen_wall, self.limit_text = None, None, ""
            self.limited_until = None
            self._submitted_since_limit = False
        refused = False
        kind, limited = self._classify(diagnostics)
        if kind:
            self.auth_failure = kind
        elif limited:
            refused = True
            self.limit_hit_at, self.limit_seen_wall = time.monotonic(), time.time()
            self.limit_text = "Gemini rate limit (429 or resource exhausted)"
            self.limited_until = _account_safety.limit_reset(
                " ".join(text for status, text in diagnostics if _account_safety.is_rate_limit(status, text)),
                self.limit_seen_wall,
            )
        if isinstance(result, dict):
            conversation_id = result.get("conversation_id")
            if isinstance(conversation_id, str) and conversation_id:
                self.conversation_id = conversation_id
                self._conversation_file.parent.mkdir(parents=True, exist_ok=True)
                _write_atomic(self._conversation_file, conversation_id)
            response = result.get("response")
            if isinstance(response, str):
                self.last_message = response
                # Only an answer is growth. A refusal's diagnostics are not: the limit episode ends when
                # output grows after a resume, and a refused resume would read as running again.
                if not failed:
                    self.output_count += max(len(response), 1)
        # A failed turn with no result event still gets its row: the requested model and agy's exit status.
        result_or_exit = (
            result if isinstance(result, dict) else {"status": f"no result, agy exit {agy_status}"}
        )
        turn = _gemini_turns.build_record(
            docs, result_or_exit, requested=self.model, thinking=self.effort, agy_response=agy_response
        )
        self.turn_records.append(turn)
        _gemini_turns.append(self._turns_file, turn)
        if self._on_turn is not None:
            self._on_turn(_gemini_turns.format_row(turn))
        if not self._stopping and not refused:
            if (
                agy_status
                or self.auth_failure
                or not isinstance(result, dict)
                or result.get("status") != "SUCCESS"
                or bool(result.get("finished_reason"))
            ):
                self._returncode = agy_status or 1

        self.terminated()
        async with self._queue_lock:
            if not failed and not self._stopping:
                # A crash before this acknowledgement can replay a completed turn.
                del self._queued[0]
                del self._execution[0]
                self._save_pending()
            if self._queued and not failed and not self._stopping and self._report is None:
                self._flush = asyncio.create_task(self._drain(self._turn))

    @staticmethod
    def _classify(diagnostics: list[tuple[int | None, str]]) -> tuple[str, bool]:
        """Return (auth_failure text or "", whether a rate limit was named); one classifier for every path."""
        if any(_account_safety.is_disabled(status, text) for status, text in diagnostics):
            return "Gemini permission or terms of service refusal", False
        if any(_account_safety.is_bad_credential(status, text) for status, text in diagnostics):
            return "Gemini login invalid or expired", False
        return "", any(_account_safety.is_rate_limit(status, text) for status, text in diagnostics)

    def _report_plain_refusal(
        self, data: bytes, proc: asyncio.subprocess.Process, *, stdout: bool = False
    ) -> None:
        # JSON output can contain model prose, including partial JSON received across reads.
        if stdout and data.lstrip().startswith((b"{", b"[", b'"')):
            return
        diagnostic = data.decode(errors="replace")
        if not _account_safety.is_disabled(None, diagnostic) or self._stopping:
            return
        self._stopping = True
        self.auth_failure = "Gemini permission or terms of service refusal"
        signaled = self._signal_group(proc.pid, signal.SIGKILL)
        if self._report is not None:
            self._reported.add((None, diagnostic))
            self._report(None, diagnostic)
        if not signaled and not self._group_gone(proc.pid):
            raise RuntimeError("Cannot safely terminate Gemini process group")

    def _report_error(self, line: bytes, proc: asyncio.subprocess.Process) -> None:
        if self._report is None:
            return
        try:
            doc = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            if (partial := _partial_error(line)) is not None:
                self._report_diagnostic(*partial, proc)
            return
        for status, diagnostic in _diagnostics(doc, exit_failed=False):
            self._report_diagnostic(status, diagnostic, proc)

    def _report_diagnostic(
        self, status: int | None, diagnostic: str, proc: asyncio.subprocess.Process
    ) -> None:
        if self._report is None or (status, diagnostic) in self._reported:
            return
        refusal = _account_safety.is_disabled(status, diagnostic)
        # Stop before reporting so neither an exception nor a concurrent submit can drain the queue.
        if refusal:
            self._stopping = True
        signaled = self._signal_group(proc.pid, signal.SIGKILL) if refusal else True
        reported = False
        try:
            self._reported.add((status, diagnostic))
            self._report(status, diagnostic)
            reported = True
        finally:
            if not reported and not refusal:
                self._signal_group(proc.pid, signal.SIGKILL)
        if refusal and not signaled and not self._group_gone(proc.pid):
            raise RuntimeError("Cannot safely terminate Gemini process group")

    async def wait_for_exit(self) -> int:
        """Return when a turn failed so the project must end; an idle session between turns is not an exit.

        `wait` returns 0 as soon as no turn is running, which would end a coordinator that is simply
        waiting for its first message. As for Codex, only a failed turn sets `returncode`.
        """
        # A pending turn is still inside `_run_pending`: ending the project now would cancel it and fail the
        # session (as `AuthorSession.wait_for_exit` also waits for it).
        while self._returncode is None or self.coordinator_turn_pending:
            await asyncio.sleep(1)
        return self._returncode

    async def wait(self) -> int:
        """Wait for the current turn and return its semantic result."""
        while self._turn:
            turn = self._turn
            await asyncio.shield(turn)
            flush = self._flush
            if flush:
                try:
                    await asyncio.shield(flush)
                except asyncio.CancelledError:
                    task = asyncio.current_task()
                    if not flush.cancelled() or (task is not None and task.cancelling()):
                        raise
            if self._turn is turn:
                break
        return self._wait_result

    @staticmethod
    def _group_gone(pid: int) -> bool:
        # agy often exits straight after printing a refusal; an empty group needs no signal.
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return False

    def _signal_group(self, pid: int, sig: int) -> bool:
        handle = self._group_handles.get(pid)
        if handle is None:
            return False
        try:
            # Linux 6.9 added PIDFD_SIGNAL_PROCESS_GROUP; unlike killpg, the
            # pidfd cannot refer to a new process after the original exits.
            signal.pidfd_send_signal(handle, sig, None, 1 << 2)
            return True
        except (AttributeError, OSError):
            # Unsupported kernels and dead leaders cannot prove group identity.
            return False

    async def stop(self, *, grace: float = 20.0) -> None:
        """Terminate the process group and reap the turn, escalating after grace seconds."""
        async with self._queue_lock:
            self._stopping = True
            if self._flush:
                self._flush.cancel()
            proc, turn = self._proc, self._turn
        if self._process_groups or (turn is not None and not turn.done()):
            cleanup = asyncio.create_task(self._stop_turn(proc, turn, grace))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise

    async def _stop_turn(
        self, proc: asyncio.subprocess.Process | None, turn: asyncio.Task[None] | None, grace: float
    ) -> None:
        for pid in self._process_groups:
            self._signal_group(pid, signal.SIGTERM)
        deadline = asyncio.get_running_loop().time() + grace
        while not self.terminated() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(min(0.05, max(0, deadline - asyncio.get_running_loop().time())))
        for pid in self._process_groups:
            self._signal_group(pid, signal.SIGKILL)
        if proc is not None and proc.pid in self._group_handles and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), 1)
            except TimeoutError:
                return
        if turn is not None and not turn.done() and self.terminated():
            await asyncio.shield(turn)


def descendants_contained(process: _gemini_runtime.Process) -> bool:
    """Prove containment for the deployed adapter: every turn's subreaper shim left no descendants."""
    return isinstance(process, GeminiProcess) and process.descendants_contained()


def _deployed_authority() -> tuple[Store, str, Callable[[], bytes], Callable[[bytes], None]]:
    """Build the account authority from what the deploy gave this pod: `[gemini] account` and its login.

    The login is the slot's `gemini_login` Flyte secret, mounted as an env var, so the pod holds the
    value it started with; a refresh is written back to the secret for pods started later (the lease in the
    state store keeps one process on the account, so no two pods refresh one login at once).
    """
    name = _names.getenv(_session_config.GEMINI_ACCOUNT_ENV).strip()
    secret = _names.getenv(_session_config.GEMINI_SECRET_ENV).strip()
    if not name:
        raise RuntimeError("Gemini is not deployed: the profile has no [gemini] account")
    store = _state_store.current()
    slot = _names.getenv("AGENT_FACTORY_ENV_NAME")

    def read_secret() -> bytes:
        value = _names.getenv(_gemini_secret.LOGIN_ENV)
        # adc has no login to store; every other mode fails here, for this turn only, when none was stored.
        if _session_config.gemini_auth()[0] == "adc":
            return value.encode() or b"adc"
        if _gemini_secret.is_unset(value):
            raise GeminiUnavailable(_gemini_secret.missing_message(slot, secret))
        return value.encode()

    def write_secret(value: bytes) -> None:
        _gemini_secret.save(secret, value)
        _gemini_secret.mark_stored(store, secret, "write-back")

    return store, _account_safety.account_id(name), read_secret, write_secret


class GeminiUnavailable(RuntimeError):
    """Gemini admission was denied before a process was started."""

    def __init__(
        self, message: str, outcome: _gemini_runtime.Outcome | None = None, *, retry_at: float | None = None
    ) -> None:
        super().__init__(message)
        self.outcome = outcome
        self.retry_at = retry_at


class GeminiAccountBusy(GeminiUnavailable):
    """Another live run holds the one Gemini account's lease: a wait for it to end, not a failure."""

    def __init__(self, lease: str = "") -> None:
        """`lease` describes the holder (`_account_lease.describe_gemini`), so an operator can reset it."""
        message = "Gemini account is in use by another live run"
        if lease:
            message += f" ({lease}); `gemini-lease reset --confirm-holder <holder>` frees it"
        super().__init__(message, _gemini_runtime.Outcome.ACCOUNT_BUSY)


def _owner_notifier(timeline: Any) -> Callable[[str, float], str]:
    """Return the factory's owner alert for this run; without a bridge the alert at least reaches the log."""
    notify = getattr(getattr(timeline, "bridge", None), "notify_owner", None)
    if callable(notify):
        return cast(Callable[[str, float], str], notify)

    def log_only(text: str, timeout_s: float) -> str:
        _timeline._log_line(f"[gemini] owner alert (no bridge to deliver it): {text}", err=True)
        return ""

    return log_only


class GeminiAdapter:
    """The Gemini engine behind the shared adapter interface.

    The registered instance (`_engine.ADAPTERS`) takes its authority from the deploy on first use, so
    importing it needs no Kubernetes; tests and callers that hold an authority pass one.
    """

    def __init__(
        self,
        authority: tuple[Store, str, Callable[[], bytes], Callable[[bytes], None]] | None = None,
        *,
        containment_proof: Callable[[_gemini_runtime.Process], bool] | None = None,
        from_deploy: bool = False,
        notify_owner: Callable[[str, float], str] | None = None,
        fallbacks: Mapping[str, Callable[[], Awaitable[str]]] | None = None,
    ) -> None:
        self._from_deploy = from_deploy
        self._notify_owner = notify_owner
        self._fallbacks = fallbacks or {}
        self._timelines: dict[AuthorProcess, Any] = {}
        if from_deploy and authority is not None:
            raise ValueError("Choose one Gemini account authority")
        self._authority = authority
        self._containment_proof = containment_proof
        self._sessions: dict[AuthorProcess, _gemini_runtime.Session] = {}
        self._tasks: dict[AuthorProcess, asyncio.Task[None]] = {}
        self._closing: set[AuthorProcess] = set()
        self._limited: set[AuthorProcess] = set()

    def _require_authority(self) -> None:
        # The deployed adapter must not acquire a lease it cannot safely release.
        configured = _session_config._gemini_deployed()
        if self._from_deploy and self._containment_proof is None:
            if not configured:
                raise RuntimeError("Gemini is not deployed: the profile has no [gemini] account")
            raise RuntimeError("Gemini descendant containment is unavailable")
        if self._from_deploy and configured:
            # Not on import, and not when Gemini is unconfigured: only a deployed adapter starts shims.
            _gemini_containment.make_supervisor_undumpable()
        if self._authority is None:
            if not self._from_deploy:
                raise RuntimeError("Gemini account authority is required")
            self._authority = _deployed_authority()

    async def start(
        self,
        *,
        candidates: list[list[str]],
        timeline: Any,
        model: str,
        effort: str,
        grant_env: dict[str, str],
        stop: asyncio.Event,
    ) -> GeminiProcess:
        if stop.is_set():
            raise asyncio.CancelledError
        self._require_authority()
        # Refuse before anything is leased or spawned: a stopped account must never be retried.
        authority = self._authority
        assert authority is not None
        if not _account_safety.admit(*authority[:2]):
            if timeline is not None:
                timeline.row(
                    "🛑", "the Gemini account is disabled; not starting it (operator action required)"
                )
            # No fallback without a queued owner alert: a failure raises OwnerAlertError instead.
            notifier = self._notify_owner or _owner_notifier(timeline)
            _gemini_refusal.alert(_gemini_refusal.DISABLED_ALERT, notifier)
            raise GeminiUnavailable(
                "Gemini account admission denied: the account is disabled", _gemini_runtime.Outcome.DISABLED
            )
        if (retry_at := _account_safety.limited_until(*authority[:2])) is not None:
            raise GeminiUnavailable(
                "Gemini account admission denied: rate limited",
                _gemini_runtime.Outcome.RATE_LIMITED,
                retry_at=retry_at,
            )
        if _account_safety.credential_bad(*authority[:2]):
            credential = authority[2]()
            if not _account_safety.credential_changed(*authority[:2], credential):
                _author._gemini_login_dead("a refused login is still marked bad", timeline)
                # No fallback without a queued owner alert: a failure raises OwnerAlertError instead.
                notifier = self._notify_owner or _owner_notifier(timeline)
                _gemini_refusal.alert(_gemini_refusal.CREDENTIAL_ALERT, notifier)
                raise GeminiUnavailable(
                    "Gemini account admission denied: the login is invalid; re-bootstrap it",
                    _gemini_runtime.Outcome.BAD_CREDENTIAL,
                )
        env = _session_setup._session_env(dict(os.environ))
        process: GeminiProcess | None = None

        def on_turn(text: str) -> None:
            if timeline is not None:
                timeline.row("🤖", text)
            # Only the coordinator does this: a worker's turns reach the ledger through its trailer, which
            # the parent ingests. The review round is not known here, so these land under `author@0`.
            assert process is not None
            try:
                _usage._record_usage("author", 0, _gemini_turns.build_usage_record(process.turn_records[-1:]))
            except (OSError, ValueError, TypeError, KeyError) as exc:  # the ledger must not fail a turn
                _timeline._log_line(
                    f"[usage] gemini coordinator turn not recorded: {type(exc).__name__}", err=True
                )

        def factory(home: Path, report: Callable[[int | None, str], None]) -> GeminiProcess:
            nonlocal process
            process = GeminiProcess(
                cwd=Path.cwd(),
                env=_gemini_credentials.process_env(env, home, grants=grant_env),
                model=model,
                effort=effort,
                report=report,
                on_turn=on_turn,
            )
            return process

        runtime = self._open_worker_session(factory)
        if runtime is None:
            # A stopped, limited or bad-login account was refused above, so the lease is held.
            assert self._authority is not None
            store, account = self._authority[:2]
            try:
                held = _account_lease.describe_gemini(_account_lease.read_gemini(store, account), time.time())
            except (
                *REMOTE_ERRORS,
                _account_lease.LeaseError,
            ):  # the refusal is still right without the detail
                held = ""
            raise GeminiAccountBusy(held)
        assert process is not None
        runtime.start_watchdog()
        self._sessions[process] = runtime
        self._timelines[process] = timeline
        return process

    async def send(self, process: AuthorProcess, text: str, *, label: str = "") -> bool:
        return await self._accept(process, text, resume=False)

    async def _accept(self, process: AuthorProcess, text: str, *, resume: bool) -> bool:
        gemini = cast(GeminiProcess, process)
        if process in self._closing or self._sessions[process].lease_unconfirmed():
            return False
        async with self._sessions[process].admit_action(), gemini._queue_lock:
            task = self._tasks.get(process)
            if process in self._closing or gemini.returncode is not None:
                return False
            authority = self._authority
            if authority is not None and (
                not _account_safety.admit(*authority[:2]) or _account_safety.credential_bad(*authority[:2])
            ):
                return False
            # A restored journal needs explicit recovery, not automatic replay.
            if gemini._restored_pending:
                return False
            if process in self._limited:
                if not resume or (task is not None and not task.done()):
                    return False
            elif gemini._queued and (task is None or task.done()):
                return False
            gemini._queued.append(text)
            gemini._execution.append("unstarted")
            saved = False
            try:
                gemini._save_pending()
                saved = True
            finally:
                if not saved:
                    # The atomic replacement may have succeeded before a sync failed.
                    gemini.failure_reason = "Gemini journal write failed"
                    gemini._returncode = 1
            if task is None or task.done():
                self._limited.discard(process)
                gemini.coordinator_turn_pending = True
                task = asyncio.create_task(self._run_pending(process))
                task.add_done_callback(self._observe_task)
                self._tasks[process] = task
        return True

    @staticmethod
    def _observe_task(task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            task.exception()

    async def _run_pending(self, process: AuthorProcess) -> None:
        gemini = cast(GeminiProcess, process)
        completed = False
        try:
            while gemini._queued and process not in self._closing:
                outcome = await self._sessions[process].turn_accepted()
                if outcome != _gemini_runtime.Outcome.OK:
                    if outcome == _gemini_runtime.Outcome.RATE_LIMITED:
                        self._limited.add(process)
                    else:
                        if outcome == _gemini_runtime.Outcome.LEASE_LOST:
                            timeline = self._timelines.get(process)
                            if timeline is not None:
                                timeline.row(
                                    "🛑", "Gemini stopped because its account lease could not be renewed"
                                )
                        if outcome in (
                            _gemini_runtime.Outcome.DISABLED,
                            _gemini_runtime.Outcome.BAD_CREDENTIAL,
                        ):
                            if await self._refused(process, outcome):
                                gemini.coordinator_refusal = (
                                    "disabled"
                                    if outcome == _gemini_runtime.Outcome.DISABLED
                                    else "bad_credential"
                                )
                        gemini._returncode = gemini._returncode or 1
                    break
            completed = True
        finally:
            gemini.coordinator_turn_pending = False
            task = asyncio.current_task()
            if not completed and (task is None or not task.cancelling()):
                gemini.failure_reason = "Gemini background turn failed"
                gemini._returncode = 1

    async def _refused(self, process: AuthorProcess, outcome: _gemini_runtime.Outcome) -> bool:
        """Say what happened, alert the owner and hand over per ENGINE_FALLBACK; the account stays blocked."""
        timeline = self._timelines.get(process)
        if outcome == _gemini_runtime.Outcome.DISABLED:
            if timeline is not None:
                timeline.row(
                    "🛑", "the Gemini account was refused (403, permission or terms) and is stopped for good"
                )
            message = _gemini_refusal.DISABLED_ALERT
        else:
            _author._gemini_login_dead(cast(GeminiProcess, process).auth_failure, timeline)
            message = _gemini_refusal.CREDENTIAL_ALERT
        notify = self._notify_owner or _owner_notifier(timeline)

        try:
            await _gemini_refusal.handoff(message, notify, self._fallbacks)
        except _gemini_refusal.OwnerAlertError as error:
            # Notifier errors may contain credentials; `alert` leaves only the exception type in the message.
            _timeline._log_line(f"[gemini] {error}", err=True)
            failure = _gemini_refusal.ALERT_FAILED
            _timeline._log_line(f"[gemini] {failure}", err=True)
            if timeline is not None:
                timeline.row("🛑", failure)
            cast(GeminiProcess, process).failure_reason = failure
            return False
        return True

    def limit_until(self, process: AuthorProcess) -> float | None:
        """Return when the account's rate limit ends, or None when it is not limited (the limit expires)."""
        authority = self._authority
        if authority is not None:
            return _account_safety.limited_until(*authority[:2])
        return cast(GeminiProcess, process).limited_until

    async def resume(self, process: AuthorProcess, text: str, *, label: str = "") -> bool:
        return await self._accept(process, text, resume=True)

    async def stop(self, process: AuthorProcess, *, grace: float | None = None) -> None:
        self._closing.add(process)

        async def close() -> None:
            task = self._tasks.get(process)
            try:
                if task is not None:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        if not task.cancelled():
                            raise
            finally:
                await self._sessions[process].close()

        cleanup = asyncio.create_task(close())
        self._timelines.pop(process, None)
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise

    async def preserve_interrupted(self, session: Any, interrupted: str) -> None:
        # A live handoff (refusal or limit) carries the journal to the next engine exactly as Claude and
        # Codex carry theirs (#87). Only a journal that survives a crash, whose outcome nobody observed,
        # needs the operator acknowledgement in `_author` (docs/engines.md, "Interrupted author turn").
        async with session.current._queue_lock:
            session.pending[:0] = session.current._queued
            session._save()
            session.current._queued.clear()
            session.current._save_pending()

    def read_coordinator_event(self, process: Any) -> CoordinatorEvent:
        event = _read_process_event(process)
        return CoordinatorEvent(limit=event.limit, refusal=getattr(process, "coordinator_refusal", None))

    def _open_worker_session(
        self, factory: Callable[[Path, Callable[[int | None, str], None]], GeminiProcess]
    ) -> _gemini_runtime.Session | None:
        self._require_authority()
        assert self._authority is not None
        return _gemini_runtime.open_session(
            *self._authority,
            factory,
            lambda process: process.terminated(),
            containment_proof=self._containment_proof,
            secret_name=_names.getenv(_session_config.GEMINI_SECRET_ENV).strip(),
        )

    async def run_worker(self, **kwargs: Any) -> str:
        from . import _gemini_worker

        self._require_authority()

        def account(factory: Callable[[Path, Callable[[int | None, str], None]], GeminiProcess]) -> Any:
            session = self._open_worker_session(factory)
            if session is None:
                authority = self._authority
                assert authority is not None
                if not _account_safety.admit(*authority[:2]):
                    raise GeminiUnavailable(_gemini_refusal.DISABLED_ALERT)
                if _account_safety.credential_bad(*authority[:2]):
                    raise GeminiUnavailable(_gemini_refusal.CREDENTIAL_ALERT)
            return session

        return await _gemini_worker.run(**kwargs, account=account)
