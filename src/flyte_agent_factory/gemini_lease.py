"""Operator command for the Gemini account lease.

    gemini-lease reset --account NAME --confirm-holder HOLDER --reason TEXT

Installed on the session's PATH in a slot where Gemini is deployed; uses that deploy's account and Secret.
`reset` frees an expired lease only if its holder is the one named. Use it after confirming the holder and
every descendant it started have stopped, when automatic recovery could not prove it (docs/engines.md,
"Dead lease holder").
"""

from __future__ import annotations

import argparse
import getpass
import sys
import time
from collections.abc import Callable, Sequence

from . import _account_safety, _names, _secret_recovery, _session_config
from ._secret_account_lease import LeaseError, SecretAccountLease
from ._secret_operation_journal import Journal, JournalError


def main(
    argv: Sequence[str] | None = None,
    authority: tuple[Journal, SecretAccountLease] | None = None,
    clock: Callable[[], float] = time.time,
) -> int:
    """Run the command; exit 0 only when the lease was reset. Tests pass the authority and clock."""
    parser = argparse.ArgumentParser(prog="gemini-lease", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    reset = commands.add_parser("reset", help="free an expired lease whose holder is confirmed gone")
    reset.add_argument(
        "--account", required=True, help="the account name from the profile's [gemini] section"
    )
    reset.add_argument("--confirm-holder", required=True, help="the holder id shown by the refused start")
    reset.add_argument("--reason", required=True, help="why the holder is gone; kept in the journal")
    reset.add_argument("--operator", default=None, help="who is resetting (default: the current user)")
    args = parser.parse_args(argv)

    if args.account != _names.getenv(_session_config.GEMINI_ACCOUNT_ENV).strip():
        print("--account is not the account this deploy is configured with", file=sys.stderr)
        return 2
    account = _account_safety.account_id(args.account)
    if authority is None:
        from . import _gemini

        _store, _, journal, lease = _gemini._deployed_secret_authority()
    else:
        journal, lease = authority
    try:
        _secret_recovery.reset_expired_lease(
            journal,
            account,
            lease,
            confirm_holder=args.confirm_holder,
            operator=args.operator or getpass.getuser(),
            reason=args.reason,
            clock=clock,
        )
    except (LeaseError, JournalError) as exc:
        print(f"Not reset: {exc}", file=sys.stderr)
        return 1
    print("Lease reset. Start Gemini again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
