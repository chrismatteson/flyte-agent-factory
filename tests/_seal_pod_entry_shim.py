"""Run the real role-pod entry with a controlled PID-1 environment.

Usage: `_seal_pod_entry_shim.py --pid1 own|unreadable [entry args]`.

A CI runner may not let a process read the host's `/proc/1/environ`, and in a test the host's PID 1 is not a
role pod's anyway. The self-check is otherwise the real one; only what it reads as "PID 1" is decided here:

- `own`: this process's own scrubbed environment, which is what PID 1 of a role pod holds.
- `unreadable`: the real reader, with its `open` raising `PermissionError`, so the real refusal path runs.
"""

import functools
import sys
from typing import Any

from flyte_agent_factory import _seal_pod_entry, _seal_selfcheck


def _own_pid1_environ(initial: bytes) -> bytes:
    return initial


def _refuse_open(*_args: Any, **_kwargs: Any) -> Any:
    raise PermissionError(13, "Permission denied: '/proc/1/environ'")


def main(argv: list[str]) -> int:
    """Patch the self-check as asked, then run the entry's own CLI on the rest of `argv`."""
    # The mode is the first two arguments, fixed: the entry's own arguments (a claim may start with "-") are
    # never parsed here.
    if len(argv) < 2 or argv[0] != "--pid1" or argv[1] not in ("own", "unreadable"):
        raise SystemExit("usage: _seal_pod_entry_shim.py --pid1 own|unreadable [entry args]")
    mode, entry_argv = argv[1], argv[2:]
    if mode == "own":
        # `/proc/self/environ` is the environment this process started with, whatever the entry does later.
        with open("/proc/self/environ", "rb") as handle:
            initial = handle.read()
        probes = _seal_selfcheck.Probes(pid1_environ=functools.partial(_own_pid1_environ, initial))
    else:
        # The module's `open` is looked up in its globals before builtins, so this reaches only the reader.
        _seal_selfcheck.open = _refuse_open  # type: ignore[attr-defined]
        probes = _seal_selfcheck.Probes()
    real_run = _seal_selfcheck.run
    # `_seal_pod_entry` calls `_seal_selfcheck.run` through the module, so replacing the attribute reaches it.
    _seal_selfcheck.run = lambda plan, probes_=None: real_run(plan, probes_ or probes)  # type: ignore[assignment]
    sys.argv = [_seal_pod_entry.__file__, *entry_argv]
    return _seal_pod_entry._run_cli()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
