"""Operator command for the Gemini account lease.

    gemini-lease show --account NAME
    gemini-lease reset --account NAME --confirm-holder HOLDER --reason TEXT

Installed on the session's PATH in a slot where Gemini is deployed; uses that deploy's account and the
factory state store. `show` prints the holder, generation and expiry. `reset` frees the lease, live or
expired, only if its holder is the one named; a live holder is fenced (its heartbeat sees the lease lost and
its write-back is refused). The lease expires on its own five minutes after its holder stops renewing, and
the next start takes it over; reset is for freeing it sooner (docs/engines.md, "The account lease").
"""

from __future__ import annotations

import argparse
import getpass
import sys
import time
from collections.abc import Callable, Sequence

from . import _account_lease, _account_safety, _names, _session_config
from ._state_store import Store


def main(
    argv: Sequence[str] | None = None,
    store: Store | None = None,
    clock: Callable[[], float] = time.time,
) -> int:
    """Run the command; exit 0 only when the lease was reset. Tests pass the store and clock."""
    parser = argparse.ArgumentParser(prog="gemini-lease", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    account_help = "the account name from the profile's [gemini] section"
    show = commands.add_parser("show", help="print the lease's holder, generation and expiry")
    show.add_argument("--account", required=True, help=account_help)
    reset = commands.add_parser("reset", help="free the lease whose holder is confirmed gone")
    reset.add_argument("--account", required=True, help=account_help)
    reset.add_argument(
        "--confirm-holder", required=True, help="the holder id shown by the refused start or `show`"
    )
    reset.add_argument("--reason", required=True, help="why the holder is gone; kept in the lease record")
    reset.add_argument("--operator", default=None, help="who is resetting (default: the current user)")
    args = parser.parse_args(argv)

    if args.account != _names.getenv(_session_config.GEMINI_ACCOUNT_ENV).strip():
        print("--account is not the account this deploy is configured with", file=sys.stderr)
        return 2
    if store is None:
        from . import _state_store

        store = _state_store.current()
    account = _account_safety.account_id(args.account)
    if args.command == "show":
        try:
            view = _account_lease.read_gemini(store, account)
        except _account_lease.LeaseError as exc:
            print(f"Cannot read the lease: {exc}", file=sys.stderr)
            return 1
        print(_account_lease.describe_gemini(view, clock()))
        return 0
    try:
        _account_lease.reset_gemini(
            store,
            account,
            args.confirm_holder,
            args.operator or getpass.getuser(),
            args.reason,
            clock(),
        )
    except _account_lease.LeaseError as exc:
        print(f"Not reset: {exc}", file=sys.stderr)
        return 1
    print("Lease reset. Start Gemini again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
