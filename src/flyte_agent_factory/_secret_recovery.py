"""Recover an expired account lease only with independent proof of containment.

Expiry and Secret fencing cannot stop a paused credential-bearing process. A caller
must prove the observed holder and all its descendants can no longer use the account.
"""

from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Callable

from ._secret_account_lease import RECOVERY_GRACE_SECONDS, LeaseError, SecretAccountLease, Snapshot
from ._secret_operation_journal import Journal, JournalError

log = logging.getLogger(__name__)


def recover_dead_holder(
    journal: Journal,
    account: str,
    lease: SecretAccountLease,
    *,
    verify_dead: Callable[[Snapshot], bool] | None = None,
    grace: float = RECOVERY_GRACE_SECONDS,
    clock: Callable[[], float] = time.time,
) -> bool:
    """Free the account if its holder is provably dead; return whether this call freed it."""
    observed = lease.read()
    # A "recovering" lease is a recoverer that crashed after fencing; finish it under the same proof.
    # "cleaning" is never resumed: an earlier cleanup callback may still be running.
    if observed.state not in ("held", "recovering"):
        return False
    expires = observed.expires
    if expires is None:
        log.warning("Gemini account lease has no expiry; not recovering it automatically")
        return False
    if clock() <= expires + grace:
        return False

    # Check before fencing to leave the holder untouched when proof is unavailable.
    if verify_dead is None or verify_dead(observed) is not True:
        log.warning("Gemini lease expired without proof of holder containment; operator recovery required")
        return False

    def holder_is_dead() -> bool:
        # Recheck the same holder after the claim, before reading or releasing credentials.
        return verify_dead(observed) is True

    try:
        fenced = observed
        if observed.state == "held":
            fenced = journal.fence(account, lease, observed, secrets.token_hex(32))
        journal.finish(
            account,
            lease,
            fenced,
            holder_is_dead,
            # The dead pod's home is gone with it; the Secret's token is the one kept.
            lambda secret_value: secret_value,
            secrets.token_hex(32),
            secrets.token_hex(32),
            persist_operation=secrets.token_hex(32),
            cleanup=lambda: None,
        )
    except (LeaseError, JournalError) as exc:
        # Most likely another recoverer won the race; the caller re-reads the lease.
        log.warning("Gemini lease recovery not completed: %s", exc)
        return False
    log.warning(
        "Recovered Gemini account lease from holder %s: expired %ds ago, persisted token kept",
        observed.holder[:12],
        int(clock() - expires),
    )
    return True


def reset_expired_lease(
    journal: Journal,
    account: str,
    lease: SecretAccountLease,
    *,
    confirm_holder: str,
    operator: str,
    reason: str,
    clock: Callable[[], float] = time.time,
) -> None:
    """Free an expired lease for an operator who confirmed its holder is gone; raise LeaseError if refused.

    The operator stands in for `verify_dead`, but only for the holder they name: a lease that was taken
    again since they looked has a different holder and is refused. An unexpired lease is never reset.
    The reset goes through the same fence, persist and release steps as automatic recovery.
    """
    if not reason.strip() or not operator.strip():
        raise LeaseError("A reset needs an operator and a reason")
    observed = lease.read()
    if observed.state not in ("held", "recovering") or observed.expires is None:
        raise LeaseError("The lease is not held with an expiry; nothing to reset")
    if observed.holder != confirm_holder:
        raise LeaseError("The lease holder is not the one confirmed")
    if clock() <= observed.expires:
        raise LeaseError("The lease has not expired; its holder may still be running")
    # Logged before acting: an attempt that fails midway is still on record.
    journal.record_operator_reset(account, observed, operator, reason, clock())
    log.warning("Operator %s resets Gemini lease, holder %s: %s", operator, observed.holder[:12], reason)
    if not recover_dead_holder(
        journal,
        account,
        lease,
        verify_dead=lambda snapshot: snapshot.holder == confirm_holder,
        grace=0,
        clock=clock,
    ):
        raise LeaseError("The reset did not complete; read the lease and the log, then retry")
