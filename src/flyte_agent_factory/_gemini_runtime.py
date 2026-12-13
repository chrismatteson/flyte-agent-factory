"""Offline account-safe Gemini session; not registered as an engine.

The process factory must create an idle process with no queued turns. It must call
report synchronously when a confirmed response diagnostic is available, before
starting any further work. GeminiProcess reports structured result errors while reading
output, but cannot prevent the CLI doing more work before the diagnostic is read.
All users of an account must use the same store and nonsecret identifier. A process
must truthfully prove its report producers have stopped after stop returns. Stop
requires a cooperative process; external users and concurrent lease resets are not
fenced by this store.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, TypeVar

from . import _account_safety, _gemini_credentials, _secret_credentials, _timeline
from ._errors import REMOTE_ERRORS
from ._secret_account_lease import SecretAccountLease
from ._secret_operation_journal import Journal
from ._state_store import Store

_T = TypeVar("_T")


class Outcome(Enum):
    OK = "ok"
    FAILED = "failed"
    RATE_LIMITED = "rate_limited"
    DISABLED = "disabled"
    # The login was refused as invalid or expired; unlike DISABLED the account is intact.
    BAD_CREDENTIAL = "bad_credential"
    LEASE_LOST = "lease_lost"
    # Another live run holds the one account: a wait, never a reason to move the work.
    ACCOUNT_BUSY = "account_busy"


class Process(Protocol):
    async def submit(self, text: str, *, label: str = "") -> bool: ...
    async def start_accepted(self) -> bool: ...
    async def wait(self) -> int: ...
    async def stop(self) -> None: ...
    def terminated(self) -> bool: ...
    def reports_quiescent(self) -> bool: ...


class FactoryError(RuntimeError):
    """Factory failed without a process handle; operator must establish termination."""

    def __init__(self, credentials: Any) -> None:
        super().__init__("process factory failed; operator recovery required")
        self.credentials = credentials


class PreSpawnError(RuntimeError):
    """The factory guarantees it did not start a process or delegate a spawn."""


class Session:
    def __init__(
        self,
        store: Store,
        account: str,
        credentials: _gemini_credentials.Credentials | _secret_credentials.Credentials,
        write_secret: Callable[[bytes], None],
        stopped: Callable[[Process], bool],
        containment_proof: Callable[[Process], bool] | None,
    ) -> None:
        self._store = store
        self._account = account
        self._credentials = credentials
        self._write_secret = write_secret
        self._stopped = stopped
        self._containment_proof = containment_proof
        self._process: Process
        self._outcome = Outcome.OK
        self._stop_task: asyncio.Task[None] | None = None
        self._failed = False
        self.durable_mark_error: Exception | None = None
        self._closed = False
        self._lock = asyncio.Lock()
        self._turn_task: asyncio.Task[Any] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._closing = False
        self._stop_requested = asyncio.Event()
        self._operations: set[asyncio.Task[Any]] = set()
        self._actions: dict[asyncio.Task[Any], int] = {}
        self._report_lock = threading.Lock()
        self._reports = 0
        self._report_changed: asyncio.Event | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._reports_closed = False
        self._loop: asyncio.AbstractEventLoop | None = None

    def start_watchdog(self) -> None:
        if isinstance(self._credentials, _secret_credentials.Credentials) and self._watch_task is None:
            self._loop = asyncio.get_running_loop()
            self._watch_task = asyncio.create_task(self._watch_lease())

    async def _watch_lease(self) -> None:
        assert isinstance(self._credentials, _secret_credentials.Credentials)
        while not self._closing and not self._closed:
            if self._credentials.lease_unconfirmed():
                self._outcome = Outcome.LEASE_LOST
                await asyncio.shield(self._start_stop())
                return
            await asyncio.sleep(1)

    def lease_unconfirmed(self) -> bool:
        return (
            isinstance(self._credentials, _secret_credentials.Credentials)
            and self._credentials.lease_unconfirmed()
        )

    @asynccontextmanager
    async def admit_action(self) -> AsyncIterator[None]:
        """Admit an action until all of its work has finished."""
        if self._closing or self._closed or self._failed:
            raise RuntimeError("session is unavailable")
        task = asyncio.current_task()
        assert task is not None
        self._actions[task] = self._actions.get(task, 0) + 1
        try:
            yield
        finally:
            self._actions[task] -= 1
            if not self._actions[task]:
                del self._actions[task]

    def _report(self, status: int | None, diagnostic: str) -> None:
        with self._report_lock:
            late = (
                self._reports_closed
                or self._closed
                or (self._closing and self._process.terminated() and self._process.reports_quiescent())
            )
            if late:
                self._failed = True
            self._reports += 1
        completed = False
        try:
            # agy can refresh the login before a refusal, so its starting value cannot identify it.
            try:
                _account_safety.observe(self._store, self._account, status=status, diagnostic=diagnostic)
            # A store failure (OSError, StateError, obstore's errors, a malformed mark): anything else is a
            # bug and propagates, failing the session.
            except REMOTE_ERRORS as error:
                if not _account_safety.is_disabled(status, diagnostic):
                    raise
                # A refusal must still stop the account, alert the owner and keep this pod from respawning,
                # even when the durable mark cannot be written; the write failure is reported, not hidden.
                _account_safety.refuse_in_memory(self._account)
                self.durable_mark_error = error
                _timeline._log_line(
                    f"[gemini] refusal could not be recorded durably ({type(error).__name__}); "
                    "the account is stopped for this process only",
                    err=True,
                )
            if not _account_safety.admit(self._store, self._account):
                self._outcome = Outcome.DISABLED
                self._request_stop()
            elif _account_safety.credential_bad(self._store, self._account):
                self._outcome = Outcome.BAD_CREDENTIAL
                self._request_stop()
            elif _account_safety.is_rate_limit(status, diagnostic):
                self._outcome = Outcome.RATE_LIMITED
            completed = True
            if late:
                raise RuntimeError("session is closed to reports")
        finally:
            if not completed:
                self._failed = True
                self._request_stop()
            with self._report_lock:
                self._reports -= 1
                loop, changed = self._loop, self._report_changed
            if loop is not None and changed is not None:
                loop.call_soon_threadsafe(changed.set)

    def _request_stop(self) -> None:
        loop = self._loop
        if loop is None:
            self._failed = True
            return
        loop.call_soon_threadsafe(self._start_stop)

    def _start_stop(self) -> asyncio.Task[None]:
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._process.stop())
            self._stop_requested.set()
        return self._stop_task

    async def _race_stop(self, operation: Coroutine[Any, Any, _T]) -> _T | None:
        task = asyncio.create_task(operation)
        self._operations.add(task)
        task.add_done_callback(self._operations.discard)
        stop_requested = asyncio.create_task(self._stop_requested.wait())
        try:
            # report() can request stop while either submit or wait is suspended.
            done, _ = await asyncio.wait({task, stop_requested}, return_when=asyncio.FIRST_COMPLETED)
            if task in done and not task.cancelled() and task.exception() is not None:
                return task.result()
            if stop_requested in done:
                await asyncio.shield(self._start_stop())
                return None
            return task.result()
        finally:
            for pending in (task, stop_requested):
                if not pending.done():
                    pending.cancel()
                # Retrieve late errors even if a process operation ignores cancellation.
                pending.add_done_callback(self._consume_result)

    def _consume_result(self, task: asyncio.Task[Any]) -> None:
        if not task.cancelled() and task.exception() is not None:
            self._failed = True

    async def turn(self, text: str, *, label: str = "") -> Outcome:
        return await self._turn(text, label=label, accepted=False)

    async def turn_accepted(self) -> Outcome:
        """Run the first direction already stored in the process journal."""
        return await self._turn("", label="", accepted=True)

    async def _turn(self, text: str, *, label: str, accepted: bool) -> Outcome:
        self._loop = asyncio.get_running_loop()
        self.start_watchdog()
        async with self.admit_action(), self._lock:
            if self._failed or self._closed or self._closing:
                raise RuntimeError("session is unavailable")
            if self.lease_unconfirmed():
                self._outcome = Outcome.LEASE_LOST
                await asyncio.shield(self._start_stop())
            if self._outcome in (Outcome.DISABLED, Outcome.BAD_CREDENTIAL, Outcome.LEASE_LOST):
                return self._outcome
            self._turn_task = asyncio.current_task()
            completed = False
            cancelled = False
            try:
                if not _account_safety.admit(self._store, self._account):
                    self._outcome = Outcome.DISABLED
                    await asyncio.shield(self._start_stop())
                    completed = True
                    return self._outcome
                if _account_safety.limited_until(self._store, self._account):
                    self._outcome = Outcome.RATE_LIMITED
                    completed = True
                    return self._outcome
                if _account_safety.credential_bad(self._store, self._account):
                    self._outcome = Outcome.BAD_CREDENTIAL
                    await asyncio.shield(self._start_stop())
                    completed = True
                    return self._outcome
                self._outcome = Outcome.OK
                operation = (
                    self._process.start_accepted() if accepted else self._process.submit(text, label=label)
                )
                submitted = await self._race_stop(operation)
                result = await self._race_stop(self._process.wait()) if submitted else 1
                if self._failed:
                    raise RuntimeError("session failed; operator recovery required")
                if self._outcome in (Outcome.DISABLED, Outcome.BAD_CREDENTIAL, Outcome.LEASE_LOST):
                    await asyncio.shield(self._start_stop())
                elif self._outcome == Outcome.OK and result:
                    self._outcome = Outcome.FAILED
                completed = True
                return self._outcome
            except asyncio.CancelledError:
                cancelled = True
                if isinstance(self._credentials, _secret_credentials.Credentials):
                    self._failed = True
                raise
            finally:
                self._turn_task = None
                if not completed:
                    if not self._closing and not cancelled:
                        self._failed = True
                    await asyncio.shield(self._start_stop())

    async def close(self) -> None:
        if self._close_task is None:
            self._loop = asyncio.get_running_loop()
            self._report_changed = asyncio.Event()
            with self._report_lock:
                self._closing = True
            self._start_stop()
            if self._turn_task is not None:
                self._turn_task.cancel()
            self._close_task = asyncio.create_task(self._close())
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            if isinstance(self._credentials, _secret_credentials.Credentials) and not self._close_task.done():
                self._failed = True
            raise

    async def _close(self) -> None:
        if self._closed:
            return
        completed = False
        try:
            await asyncio.shield(self._start_stop())
            with self._report_lock:
                self._reports_closed = True
            if self._watch_task is not None:
                self._watch_task.cancel()
            # Stop can race an admitted spawn or journal write, so drain both.
            if self._actions:
                await asyncio.wait(set(self._actions))
            if self._operations:
                await asyncio.wait(self._operations.copy())
            assert self._report_changed is not None
            while True:
                with self._report_lock:
                    if not self._reports:
                        break
                    self._report_changed.clear()
                await self._report_changed.wait()
            if self._failed:
                raise RuntimeError("session failed; operator recovery required")
            # Only the producer can establish that no future callback can start.
            quiescent = getattr(self._process, "reports_quiescent", None)
            if not callable(quiescent) or not quiescent():
                raise RuntimeError("report producer has not stopped; operator recovery required")

            # A descendant can leave the process group; only an independent
            # containment authority can establish that it no longer holds credentials.
            def contained() -> bool:
                return (
                    self._process.terminated()
                    and self._stopped(self._process)
                    and self._containment_proof is not None
                    and self._containment_proof(self._process)
                )

            # Keep the callback admission barrier through the Secret release. The
            # producer proof must still rule out callbacks after this barrier opens.
            with self._report_lock:
                if self._failed or self._reports or not quiescent():
                    raise RuntimeError("report producer has not stopped; operator recovery required")
                if isinstance(self._credentials, _secret_credentials.Credentials):
                    self._credentials.close(lambda: not self._failed, contained)
                else:
                    self._credentials.close(contained, self._write_secret)
                self._closed = True
            completed = True
        finally:
            if not completed:
                self._failed = True


def open_session(
    store: Store,
    account: str,
    read_secret: Callable[[], bytes],
    write_secret: Callable[[bytes], None],
    process_factory: Callable[[Path, Callable[[int | None, str], None]], Process],
    stopped: Callable[[Process], bool],
    *,
    containment_proof: Callable[[Process], bool] | None = None,
) -> Session | None:
    """Acquire a session, or return None when the account is stopped or leased.

    containment_proof must independently establish that all credential-holding
    descendants are gone; process-group death alone cannot establish that.
    Without it, closing retains the lease for operator recovery.
    """
    if not _account_safety.admit(store, account) or _account_safety.limited_until(store, account):
        return None
    if _account_safety.credential_bad(store, account) and not _account_safety.credential_changed(
        store, account, read_secret()
    ):
        return None
    credentials = _gemini_credentials.acquire(store, account, read_secret)
    if credentials is None:
        return None
    session = Session(store, account, credentials, write_secret, stopped, containment_proof)
    # The factory must not spawn: the first admission after acquisition is in turn().
    created = False
    cleaned = False
    try:
        session._process = process_factory(credentials.home, session._report)
        created = True
    except PreSpawnError:
        credentials.close(lambda: True, write_secret)
        cleaned = True
        raise PreSpawnError("process factory failed before spawn") from None
    finally:
        if not created and not cleaned:
            # A failed factory may have started a process without returning its handle.
            raise FactoryError(credentials) from None
    return session


def open_secret_session(
    store: Store,
    account: str,
    journal: Journal,
    lease: SecretAccountLease,
    process_factory: Callable[[Path, Callable[[int | None, str], None]], Process],
    stopped: Callable[[Process], bool],
    *,
    containment_proof: Callable[[Process], bool] | None = None,
) -> Session | None:
    """Open an offline session using the Secret as its only credential authority.

    The producer's quiescence proof must rule out all future reports, and the
    containment proof must independently cover escaped descendants. Neither
    assertion can be established by this runtime or by process-group death.
    """
    if journal._store is not store:
        raise ValueError("safety and journal must use the same store")
    if not _account_safety.admit(store, account) or _account_safety.limited_until(store, account):
        return None
    if _account_safety.credential_bad(store, account) and not _account_safety.credential_changed(
        store, account, lease.read().value
    ):
        return None
    credentials = _secret_credentials.acquire(journal, account, lease)
    session = Session(store, account, credentials, lambda value: None, stopped, containment_proof)
    created = False
    try:
        session._process = process_factory(credentials.home, session._report)
        created = True
    finally:
        if not created:
            # A pre-spawn claim does not prove that report producers are quiescent.
            raise FactoryError(credentials) from None
    return session
