#!/usr/bin/env python3
"""Offline check of the owner-local Antigravity token file; never transfers it."""

import os
import stat
import sys
from contextlib import ExitStack

_MAX_TOKEN_BYTES = 1024 * 1024


def _check_private(info: os.stat_result, *, directory: bool) -> None:
    expected = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    required = 0o700 if directory else 0o400
    if (
        not expected
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) & 0o077
        or stat.S_IMODE(info.st_mode) & required != required
        or (not directory and (info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o111))
    ):
        raise ValueError("file or directory is not private")


def _open_token(stack: ExitStack, home: str) -> int:
    """Open the token file after checking every step is private; the descriptor closes with `stack`."""
    # Descriptor-relative opens prevent symlink substitution within the token tree.
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    stack.callback(os.close, fd)
    _check_private(os.fstat(fd), directory=True)
    for name in (".gemini", "antigravity-cli"):
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        stack.callback(os.close, fd)
        _check_private(os.fstat(fd), directory=True)
    fd = os.open("antigravity-oauth-token", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    _check_private(info, directory=False)
    if not 0 < info.st_size <= _MAX_TOKEN_BYTES:
        raise ValueError("token file is empty or exceeds the size limit")
    return fd


def _check_token(home: str) -> None:
    with ExitStack() as stack:
        _open_token(stack, home)


def main() -> int:
    """Run the offline check without displaying paths or token contents."""
    # The checks rely on POSIX descriptor-relative opens, O_NOFOLLOW and ownership.
    if os.name != "posix" or not hasattr(os, "O_DIRECTORY"):
        print("Unsupported platform: POSIX (Linux or macOS) required.", file=sys.stderr)
        return 2
    if len(sys.argv) != 2 or sys.argv[1].startswith("-"):
        print("Usage: check_gemini_token.py <owner-local-home> (offline check only)", file=sys.stderr)
        return 2
    try:
        _check_token(sys.argv[1])
    except (OSError, ValueError):
        # Paths and OS errors may contain sensitive user input.
        print("Offline check failed: token missing, inaccessible, or unsafe.", file=sys.stderr)
        # Unverified: the file-storage selector may not exist in the installed agy.
        print(
            "If the login succeeded, agy may have stored the token in a system keyring instead of "
            "this file; the pinned selector AGY_CLI_FORCE_FILE_TOKEN_STORAGE is unverified.",
            file=sys.stderr,
        )
        return 1
    print(
        "Offline check passed: private token file present. "
        "To provision it, see scripts/provision_gemini_secret.py in docs/engines.md."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
