"""The harness's seeded root `DESIGN.md`, and how the gates recognise it as the harness's own.

The harness re-seeds a missing `DESIGN.md` after a pod restart, so an untracked, unedited copy is
harness state, not project work. It is not git-excluded (a project may commit its own), so the gates
recognise it by content: the current seed, or a hash recorded when an earlier seed was written.
"""

import hashlib
import os
import stat
from pathlib import Path

DESIGN_FILE = "DESIGN.md"

#: One sha256 per line, so a seed from an older harness version stays recognised after the text changes.
HASHES_FILE = ".claude-flyte/design-seed.sha256"

#: Seeds shipped before hashes were recorded (2026-10-13 to 2026-11-04): a project seeded then has no
#: hashes file, and its DESIGN.md is never re-seeded, so these are known here instead.
EARLIER_SEEDS = frozenset(
    {
        "0ba879824d60e6c7419204d66e2632e4ecd140f2c4026ed439e5aa06579315f1",
        "df7817c86036bdf30235ff1f99b92585b8d3ba3d8675d7d5cfbf5cb4f34054ae",
        "77cca3952d2b6d3ec99f263a749c8ee4d9559a7c126e3c7977d1ceaafc3197eb",
        "92ad82f62f9d5e35376d0568bb22954aca7c8e4a2937169a4726d9f07edd1dc1",
        "24e65fe23d9b67381058853b9372f464812c0403d96e1be6824a9b0434015cab",
        "1d6e7a211274f6a51ff1a2c3ab112b25f99d5031fd4fb38b5f5b27b11639ecaa",
        # The seed that named one cluster's image builder and queue fallback (before #99).
        "10ac08d7bd3afa40982f2f8d08caf5d86ff9dd5320422d954b7f0e8d8d7dab20",
    }
)

# Seeded once and then left alone: this is where a human writes the house rules
# the agents are told to follow, so re-seeding would overwrite their edits.
SEED = """\
# Design guidance

House rules for this project. Every agent reads this; it overrides their own
instructions where they conflict. Edit it freely -- it is not regenerated.

General engineering and security practice lives in `.claude-flyte/standards/`,
including "Don't reinvent the wheel". Read those standards alongside
this project guidance.

## Things about this environment that have already cost time

- **Containers run as an unprivileged user.** Nothing may assume it can write
  outside `$HOME` (or `/tmp`). This broke three separate things before it was
  understood: the agent's own state paths, the `claude` binary's install
  location, and the browser app's profile directory. Derive writable paths from
  `$HOME`; never hardcode `/var/lib`, `/state` or `/usr/local/bin`.
- **The code bundle carries Python modules, not package data.** Anything that
  is not a `.py` has to be put into the image (`Image.with_source_folder`), or
  it will be present locally and silently absent in the container.
- **Building an image is not running it.** An image that builds can still exit
  on its first line. Prove a component starts, not that it compiles.

## Running work on the cluster

- Attach once with `flyte_agent_factory.child.attach()`, then write ordinary Flyte.
  Anything you submit becomes a child action of this run.
- **Images must already exist.** Reuse `$FLYTE_INTERNAL_IMAGE` or a public
  image; how to get a new one on this cluster is in CLAUDE.md.
- **Always bound the queue** with `flyte.Timeout(max_queued_time=...)`, and on
  `MaxQueuedTimeExceededError` follow CLAUDE.md's guidance for this cluster: retry
  if a fallback is declared, otherwise ask the owner. A job with no queue bound
  waits forever and that is not a failure.
- **Keep the workspace small.** It is checkpointed whole on a timer, so cost
  scales with its size. Datasets and model artifacts belong in a child action's
  outputs, not in the working tree.

## Working as a team

Use the subagents in `.claude/agents/`, named by what they do: `scope` settles scope and
acceptance criteria, `discover` finds out what the problem really is (DISCOVERY.md),
`prototype` tries two or more shapes of anything a person will see or use, `shape` settles the
design (DESIGN-RATIONALE.md), `build` builds it, and `verify` -- several in parallel, on
different aspects -- finds out whether it actually works. Don't let one agent both build and
bless its own work. The old names `product`, `designer`, `dev` and `qa` still work as aliases
this release.
"""


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def record(workspace: Path) -> None:
    """Remember the current seed's hash in the harness directory of `workspace`."""
    # Directory-relative opens with O_NOFOLLOW keep a swapped symlink from redirecting writes.
    try:
        root_fd = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                os.mkdir(".claude-flyte", dir_fd=root_fd)
            except FileExistsError:
                pass
            dir_fd = os.open(".claude-flyte", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
            try:
                fd = os.open(
                    "design-seed.sha256",
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                    0o666,
                    dir_fd=dir_fd,
                )
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        return
                    with os.fdopen(fd, "r+", encoding="utf-8", closefd=False) as hashes:
                        known = hashes.read().split()
                        digest = _digest(SEED.encode())
                        if digest not in known:
                            hashes.seek(0)
                            hashes.write("".join(f"{h}\n" for h in [*known, digest]))
                            hashes.truncate()
                finally:
                    os.close(fd)
            finally:
                os.close(dir_fd)
        finally:
            os.close(root_fd)
    except (OSError, UnicodeError):
        # Hash bookkeeping is optional; never replace guidance or follow an unsafe path.
        return


def is_untouched_seed(workspace: Path, path: str, current: bytes | None, original: bytes | None) -> bool:
    """Return True for the root `DESIGN.md` that is untracked at base and still exactly a seed.

    An edited copy, or one the project tracks (`original` is set), is the project's work.
    """
    if path != DESIGN_FILE or current is None or original is not None:
        return False
    if current == SEED.encode() or _digest(current) in EARLIER_SEEDS:
        return True
    try:
        # O_PATH needs only search permission; platforms without it retain the read-only open.
        directory_flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY
        root_fd = os.open(workspace, directory_flags)
        try:
            dir_fd = os.open(".claude-flyte", directory_flags | os.O_NOFOLLOW, dir_fd=root_fd)
            try:
                fd = os.open("design-seed.sha256", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        return False
                    with os.fdopen(fd, encoding="utf-8", closefd=False) as hashes:
                        return _digest(current) in hashes.read().split()
                finally:
                    os.close(fd)
            finally:
                os.close(dir_fd)
        finally:
            os.close(root_fd)
    except (OSError, UnicodeError):
        return False
