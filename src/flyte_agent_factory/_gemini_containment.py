"""Descendant containment for `agy` turns: a child subreaper that proves every descendant is gone.

Process-group death cannot prove containment: a descendant may `setsid` or double-fork out of the group
and keep the credential. Each turn therefore runs under a small shim (`SHIM`) that marks itself a child
subreaper (`PR_SET_CHILD_SUBREAPER`) before it forks `agy`. Any descendant orphaned while the shim lives is
reparented to the shim, whatever session or group it moved to, so the shim can always find and kill it.

When `agy` exits, or when the supervisor asks it to stop with SIGTERM, the shim kills every child it has,
reaps them, and repeats until `waitpid` reports that it has no children at all. Linux reparents a dying
process's children before its parent can reap it, so no children means no descendants. Only then does it
write the turn's proof nonce and `agy`'s own status to a private pipe and exit with `CONTAINED_EXIT`. The
shim's exit status says only how the shim ended, never how `agy` did: any other status (a timeout, an error,
no subreaper) proves nothing even if the pipe holds the nonce, and a shim that was killed writes nothing, so
the turn is unproven (`read_proof`).

The proof must not be forgeable by `agy` or its descendants, which run as the same user. Three things keep it
so: the shim is not dumpable (`PR_SET_DUMPABLE` 0), so a same-user, non-root process cannot reach its
descriptors through `/proc/<pid>/fd`; the proof is a random per-turn nonce that the supervisor sends with the
go byte and that `agy` never inherits (the pipes are closed in the forked child before `exec`); and the
supervisor also rejects a shim that ended by a signal. `agy` runs with umask 077 so that a token file it
rewrites stays private.

The shim never execs anything except `agy`, uses only the standard library and is run with `python -I`.
"""

from __future__ import annotations

import ctypes
import hmac
import os
import secrets
import sys
from typing import NamedTuple

#: Seconds the shim gives descendants after SIGTERM before it kills them. Below the shortest supervisor
#: grace (the author stop uses 5 s), so the shim finishes before the supervisor kills its group.
TERM_GRACE = 2.0
#: Seconds the shim spends killing and reaping before it gives up without proof.
REAP_LIMIT = 10.0
#: The shim's exit status when it reaped every descendant; `agy`'s own status travels on the proof pipe.
CONTAINED_EXIT = 0
#: prctl option that clears (0) or sets (1) whether a process's memory and /proc files are accessible.
PR_SET_DUMPABLE = 4
#: Bytes in a proof nonce, hex encoded. The go message is b"x" followed by it.
NONCE_BYTES = 32

# argv: go_fd ready_fd proof_fd term_grace reap_limit agy-argv...
SHIM = r"""
import ctypes, os, signal, sys, time
go, ready, proof = int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
grace, limit, argv = float(sys.argv[4]), float(sys.argv[5]), sys.argv[6:]
me = os.getpid()
term = []
signal.signal(signal.SIGTERM, lambda *a: term or term.append(time.monotonic()))
for s in (signal.SIGHUP, signal.SIGINT, signal.SIGPIPE):
    signal.signal(s, signal.SIG_IGN)
if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
    os.write(ready, b"n")
    sys.exit(125)
# Not dumpable: a same-user process cannot open this process's descriptors (the proof pipe) via /proc.
if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:
    os.write(ready, b"n")
    sys.exit(125)
os.umask(0o077)
os.write(ready, b"x")
g = os.read(go, 1 + NONCE_LEN)
os.close(go)
os.close(ready)
if len(g) != 1 + NONCE_LEN or g[:1] != b"x":
    # Released without a nonce: agy never starts, and there is nothing to prove.
    sys.exit(1)
nonce = g[1:]

def children():
    found = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                with open("/proc/%s/stat" % name, "rb") as f:
                    stat = f.read()
            except OSError:
                continue
            fields = stat[stat.rfind(b")") + 2:].split()
            if len(fields) > 1 and int(fields[1]) == me:
                found.append(int(name))
    return found

def signal_all(sig):
    # Unreaped children cannot be recycled: only this process reaps them.
    for pid in children():
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass

pid = os.fork()
if pid == 0:
    for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGPIPE):
        signal.signal(s, signal.SIG_DFL)
    os.close(proof)
    try:
        os.execvpe(argv[0], argv, os.environ)
    finally:
        os._exit(127)
status = None
forwarded = False
deadline = None
while True:
    now = time.monotonic()
    if term and not forwarded:
        signal_all(signal.SIGTERM)
        forwarded = True
    if status is not None or (term and now - term[0] >= grace):
        signal_all(signal.SIGKILL)
        if deadline is None:
            deadline = now + limit
    if deadline is not None and now > deadline:
        sys.exit(124)
    try:
        done, code = os.waitpid(-1, os.WNOHANG)
    except ChildProcessError:
        break
    except InterruptedError:
        continue
    if done == pid:
        status = code
    elif done == 0:
        time.sleep(0.02)
if status is None:
    sys.exit(1)
agy = os.waitstatus_to_exitcode(status) if os.WIFEXITED(status) else 128 + os.WTERMSIG(status)
os.write(proof, nonce + b":" + str(agy).encode())
sys.exit(CONTAINED)
""".replace("NONCE_LEN", str(2 * NONCE_BYTES)).replace("CONTAINED", str(CONTAINED_EXIT))


def make_supervisor_undumpable() -> None:
    """Make this process non-dumpable: a same-user descendant of `agy` can then not ptrace it or open its fds.

    The supervisor holds each turn's nonce and the proof pipe's read end; with `ptrace_scope` 0 a dumpable
    process lets a same-user descendant read the nonce from its memory or open `/proc/<pid>/fd/<n>`. Fails
    closed: without the protection the proof can be forged, so no turn may start.
    """
    if not sys.platform.startswith("linux"):
        raise RuntimeError("Gemini containment needs Linux: cannot make the supervisor non-dumpable")
    if ctypes.CDLL(None, use_errno=True).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise RuntimeError(
            "Gemini containment is unavailable: prctl(PR_SET_DUMPABLE, 0) failed "
            f"({os.strerror(ctypes.get_errno())}), so the supervisor could be read by agy's descendants"
        )


def shim_argv(executable: str, go: int, ready: int, proof: int, argv: list[str]) -> list[str]:
    """Return the command that runs `argv` under the containment shim."""
    return [
        executable,
        "-I",
        "-c",
        SHIM,
        str(go),
        str(ready),
        str(proof),
        str(TERM_GRACE),
        str(REAP_LIMIT),
        *argv,
    ]


def new_nonce() -> bytes:
    """Return a fresh proof nonce for one turn."""
    return secrets.token_hex(NONCE_BYTES).encode()


class ProofResult(NamedTuple):
    """What a finished shim's proof pipe held."""

    contained: bool
    #: `agy`'s own exit status (128 + signal when it was killed); None unless `contained` and reported.
    agy_status: int | None = None


UNPROVEN = ProofResult(False)


def read_result(fd: int, nonce: bytes) -> ProofResult:
    """Read a finished shim's proof pipe: the nonce, optionally `:` and agy's status, then end of file."""
    os.set_blocking(fd, False)
    data = b""
    try:
        while chunk := os.read(fd, 128):
            data += chunk
    except BlockingIOError:
        # The write end is still open: the shim has not exited, so nothing is proven yet.
        return UNPROVEN
    if hmac.compare_digest(data, nonce):
        return ProofResult(True)
    head, sep, tail = data.partition(b":")
    if sep and tail.isascii() and tail.isdigit() and hmac.compare_digest(head, nonce):
        return ProofResult(True, int(tail))
    return UNPROVEN


def read_proof(fd: int, nonce: bytes) -> bool:
    """Return True only for exactly the turn's nonce (and agy's status) followed by end of file."""
    return read_result(fd, nonce).contained
