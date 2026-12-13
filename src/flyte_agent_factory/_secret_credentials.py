"""Offline credential lifecycle using a single Secret as the authority.

The caller must provide independent proof that callbacks have drained and all
credential-bearing descendants are contained. The Gemini adapter (`_gemini.py`) uses
it; ambiguous outcomes require operator recovery.
"""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import _gemini_credentials, _secret_holder_pod, _session_config
from ._secret_account_lease import (
    HEARTBEAT_SECONDS,
    LEASE_TTL_SECONDS,
    AccountBusy,
    LeaseError,
    SecretAccountLease,
    Snapshot,
)
from ._secret_operation_journal import Journal
from ._secret_recovery import recover_dead_holder

log = logging.getLogger(__name__)

#: Documented Secret value meaning "not provisioned yet: seed it from the slot's `gemini_login` secret".
SLOT_LOGIN_PLACEHOLDER = b"slot-login"
SLOT_LOGIN_ENV = "AGENT_FACTORY_GEMINI_LOGIN"


class Credentials:
    """A private home backed by a journaled Secret lease."""

    def __init__(self, journal: Journal, account: str, lease: SecretAccountLease, held: Snapshot, home: Path):
        self._journal = journal
        self._account = account
        self._lease = lease
        self._held = held
        self.home = home
        self._lock = threading.Lock()
        self._started = False
        self._closed = False
        self._beat_stop = threading.Event()
        self._beat_thread: threading.Thread | None = None
        # Set when a renewal fails: the lease may be fenced or expiring, so this holder must stop.
        self.lease_lost = threading.Event()
        self._last_renewal = time.monotonic()
        self._clock = time.monotonic

    def start_heartbeat(self, interval: float = HEARTBEAT_SECONDS) -> None:
        """Renew the lease expiry until close; a renewal failure sets `lease_lost` and stops renewing."""
        self._beat_thread = threading.Thread(target=self._beat, args=(interval,), daemon=True)
        self._beat_thread.start()

    def _beat(self, interval: float) -> None:
        while not self._beat_stop.wait(interval):
            try:
                started = self._clock()
                self._held = self._lease.renew(self._held)
                self._last_renewal = started
            except LeaseError as exc:
                log.warning("Gemini lease renewal failed; holder must stop: %s", exc)
                self.lease_lost.set()
                return

    def lease_unconfirmed(self) -> bool:
        # Leave a full heartbeat interval for stopping before the remote expiry.
        return self.lease_lost.is_set() or self._clock() - self._last_renewal >= (
            LEASE_TTL_SECONDS - HEARTBEAT_SECONDS
        )

    def _stop_heartbeat(self) -> None:
        self._beat_stop.set()
        if self._beat_thread is not None:
            self._beat_thread.join()

    def close(self, drained: Callable[[], bool], contained: Callable[[], bool]) -> None:
        """Fence and release only after quiescence, containment, readback and cleanup."""
        if not self._lock.acquire(blocking=False):
            raise LeaseError("Close already in progress")
        try:
            if self._closed:
                return
            if self._started:
                raise LeaseError("Close outcome requires operator recovery")
            if not callable(drained) or not callable(contained) or drained() is not True:
                raise LeaseError("Callback quiescence not confirmed")
            if contained() is not True:
                raise LeaseError("Descendant containment not confirmed")
            # Any failure after submission may have changed the authority or started cleanup.
            self._started = True
            # After this the heartbeat must not move the held snapshot out from under the fence.
            self._stop_heartbeat()
            fenced = self._journal.fence(self._account, self._lease, self._held, secrets.token_hex(32))

            def read_refreshed(_value: bytes) -> bytes:
                return _gemini_credentials._read_token(self.home)

            self._journal.finish(
                self._account,
                self._lease,
                fenced,
                lambda: True,
                read_refreshed,
                secrets.token_hex(32),
                secrets.token_hex(32),
                persist_operation=secrets.token_hex(32),
                cleanup=lambda: shutil.rmtree(self.home),
            )
            self._closed = True
        finally:
            self._lock.release()


def _initial_value(snapshot: Snapshot, env: Mapping[str, str]) -> bytes:
    """Return what to stage: the Secret's value, or the slot login when the Secret holds the placeholder.

    A real value in the Secret always wins, since the Secret is the authority and may be newer. Never put the
    login in a message: it is a live credential.
    """
    if snapshot.value != SLOT_LOGIN_PLACEHOLDER:
        return snapshot.value
    login = env.get(SLOT_LOGIN_ENV, "")
    if _session_config.gemini_auth(env)[0] != "subscription" or not login.strip():
        raise LeaseError(
            "The Gemini credential Secret holds the slot-login placeholder, but this slot has no "
            "gemini_login secret to seed it from (only subscription mode can); name gemini_login on the slot"
        )
    return login.encode()


def acquire(
    journal: Journal,
    account: str,
    lease: SecretAccountLease,
    *,
    pods: Any = None,
    env: Mapping[str, str] | None = None,
    clock: Callable[[], float] = time.time,
) -> Credentials:
    """Journal acquisition before putting the Secret credential in a private home.

    `pods` reads pods through the Kubernetes API (the lease's own client by default). It lets this holder
    record where it runs, and lets a later start prove a crashed holder dead and recover its lease. Without
    it, or if the pod cannot be identified, a crashed holder's lease needs the operator's reset.
    """
    if pods is None and hasattr(lease.client, "read_namespaced_pod"):
        pods = lease.client
    verify_dead = None
    if pods is not None:

        def verify_dead(observed: Snapshot) -> bool:
            return _secret_holder_pod.holder_is_dead(pods, observed.holder_pod)

    env = os.environ if env is None else env
    snapshot = lease.read()
    if snapshot.state != "free" and recover_dead_holder(
        journal, account, lease, verify_dead=verify_dead, clock=clock
    ):
        snapshot = lease.read()
    if snapshot.state != "free":
        raise AccountBusy()
    # Refuse before journaling so nothing is held when the Secret cannot be used.
    value = _initial_value(snapshot, env)
    identity = _secret_holder_pod.discover(pods, env) if pods else None
    acquired_at = time.monotonic()
    held = journal.acquire(
        account, lease, snapshot, secrets.token_hex(32), identity.encode() if identity else ""
    )
    home = _gemini_credentials._stage_token(held.value if held.value != SLOT_LOGIN_PLACEHOLDER else value)
    credentials = Credentials(journal, account, lease, held, home)
    credentials._last_renewal = acquired_at
    credentials.start_heartbeat()
    return credentials
