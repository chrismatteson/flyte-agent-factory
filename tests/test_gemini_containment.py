"""The subreaper shim proves every `agy` descendant is gone, including ones that left the process group."""

import asyncio
import contextlib
import ctypes
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from flyte_agent_factory import _gemini_containment, _gemini_runtime, _state_bucket
from flyte_agent_factory._gemini import GeminiAdapter, GeminiProcess, descendants_contained
from tests.test_gemini_runtime import lease_held

RESULT = json.dumps({"event": "result", "result": {"status": "SUCCESS"}})
SLEEPER = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"
# Each escape writes the pid of a process that has left agy's process group and ignores SIGTERM.
ESCAPES = {
    "setsid child": (
        "import subprocess\n"
        "child = subprocess.Popen([sys.executable, '-c', SLEEPER], start_new_session=True,\n"
        "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "pids = [child.pid]\n"
    ),
    "double-forked daemon": (
        "r, w = os.pipe()\n"
        "if os.fork() == 0:\n"
        "    os.setsid()\n"
        "    pid = os.fork()\n"
        "    if pid:\n"
        "        os.write(w, str(pid).encode()); os._exit(0)\n"
        "    os.closerange(0, 3)\n"
        "    os.execv(sys.executable, [sys.executable, '-c', SLEEPER])\n"
        "os.close(w)\n"
        "pids = [int(os.read(r, 32))]\n"
    ),
}


def fake_cli(tmp_path: Path, escape: str, *, linger: bool) -> Path:
    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys, time\n"
        f"SLEEPER = {SLEEPER!r}\n"
        + ESCAPES[escape]
        + "open(os.environ['ESCAPED'], 'w').write(json.dumps(pids))\n"
        + (
            "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(120)\n"
            if linger
            else f"print({RESULT!r}, flush=True)\n"
        )
    )
    cli.chmod(0o755)
    return cli


async def wait_terminated(process, timeout=5.0):
    """Termination is asynchronous: the group is gone a moment after stop() returns."""
    deadline = time.monotonic() + timeout
    while not process.terminated():
        assert time.monotonic() < deadline, "process did not terminate"
        await asyncio.sleep(0.02)


def alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


@pytest.fixture
def escaped(tmp_path):
    path = tmp_path / "escaped.json"
    yield path
    if path.exists():
        for pid in json.loads(path.read_text()):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def make_runtime(tmp_path, cli, escaped, proof=descendants_contained):
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    writes: list[bytes] = []
    processes: list[GeminiProcess] = []

    def factory(home, report):
        # agy refreshed the login during the turn, so the close has something to write back.
        (home / ".gemini/antigravity-cli/antigravity-oauth-token").write_bytes(b"refreshed")
        process = GeminiProcess(
            cwd=tmp_path,
            env={**os.environ, "ESCAPED": str(escaped)},
            command=str(cli),
            pending_file=tmp_path / "pending",
            report=report,
        )
        processes.append(process)
        return process

    runtime = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        writes.append,
        factory,
        lambda process: process.terminated(),
        containment_proof=proof,
    )
    assert runtime is not None
    return store, runtime, processes, writes


@pytest.mark.asyncio
@pytest.mark.parametrize("escape", sorted(ESCAPES))
async def test_finished_turn_kills_escaped_descendants_and_proves_it(tmp_path, escaped, escape):
    store, runtime, processes, writes = make_runtime(
        tmp_path, fake_cli(tmp_path, escape, linger=False), escaped
    )
    assert await runtime.turn("hello") == _gemini_runtime.Outcome.OK
    pids = json.loads(escaped.read_text())
    assert pids and not any(alive(pid) for pid in pids)
    assert descendants_contained(processes[0])
    await runtime.close()
    assert writes == [b"refreshed"]
    assert not lease_held(store)


@pytest.mark.asyncio
@pytest.mark.parametrize("escape", sorted(ESCAPES))
async def test_stop_mid_turn_kills_descendants_that_ignore_sigterm(tmp_path, escaped, escape):
    _, _, processes, _ = make_runtime(tmp_path, fake_cli(tmp_path, escape, linger=True), escaped)
    process = processes[0]
    assert await process.submit("hello")
    deadline = time.monotonic() + 10
    while not escaped.exists() or not escaped.read_text():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    pids = json.loads(escaped.read_text())
    assert all(alive(pid) for pid in pids)
    # agy and its escapees all ignore SIGTERM; the shim kills them after its own grace.
    await process.stop(grace=_gemini_containment.TERM_GRACE + 3)
    assert process.terminated()
    assert not any(alive(pid) for pid in pids)
    assert descendants_contained(process)


@pytest.mark.asyncio
async def test_killed_shim_proves_nothing_and_the_lease_is_kept(tmp_path, escaped):
    store, runtime, processes, writes = make_runtime(
        tmp_path, fake_cli(tmp_path, "setsid child", linger=True), escaped
    )
    process = processes[0]
    assert await process.submit("hello")
    deadline = time.monotonic() + 10
    while not escaped.exists() or not escaped.read_text():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    assert process._proc is not None
    # The supervisor's own escalation: SIGKILL to the whole group, shim included, with no grace.
    await process.stop(grace=0)
    await wait_terminated(process)
    assert process.terminated()
    pids = json.loads(escaped.read_text())
    assert all(alive(pid) for pid in pids), "the setsid escapee outlives a killed shim"
    assert not descendants_contained(process)
    with pytest.raises(RuntimeError):
        await runtime.close()
    assert writes == []
    assert lease_held(store)
    # One unproven turn keeps failing the proof.
    assert not descendants_contained(process)


FORGER = (
    "#!/usr/bin/env python3\n"
    "import json, os, signal, sys, time\n"
    f"SLEEPER = {SLEEPER!r}\n" + ESCAPES["setsid child"] + "shim = os.getppid()\n"
    "reopened = 0\n"
    "for name in range(64):  # the fd numbers are guessable; listing the directory is not needed\n"
    "    try:\n"
    "        fd = os.open(f'/proc/{shim}/fd/{name}', os.O_WRONLY)\n"
    "    except OSError:\n"
    "        continue\n"
    "    reopened += 1\n"
    "    try:\n"
    "        os.write(fd, b'C')\n"
    "    except OSError:\n"
    "        pass\n"
    "open(os.environ['ESCAPED'] + '.reopened', 'w').write(str(reopened))\n"
    "open(os.environ['ESCAPED'], 'w').write(json.dumps(pids))\n"
    "os.kill(shim, signal.SIGKILL)\n"
    "time.sleep(120)\n"
)


@pytest.mark.asyncio
async def test_descendant_cannot_forge_the_proof_through_the_shims_descriptors(tmp_path, escaped):
    """A fake agy writes to the shim's proof pipe via /proc, leaves a survivor, and kills the shim."""
    cli = tmp_path / "agy"
    cli.write_text(FORGER)
    cli.chmod(0o755)
    _, _, processes, _ = make_runtime(tmp_path, cli, escaped)
    process = processes[0]
    assert await process.submit("hello")
    deadline = time.monotonic() + 10
    while not escaped.exists() or not escaped.read_text():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    await process.stop(grace=0)
    await wait_terminated(process)
    assert all(alive(pid) for pid in json.loads(escaped.read_text())), "the survivor must be alive"
    assert not descendants_contained(process)
    if os.geteuid() != 0:  # root may always open them; the nonce and the signal check still hold
        assert Path(str(escaped) + ".reopened").read_text() == "0"


def test_proof_must_be_the_turns_nonce():
    nonce = _gemini_containment.new_nonce()
    assert nonce != _gemini_containment.new_nonce()
    for written, expected in [(nonce, True), (b"C", False), (nonce + nonce, False), (nonce[:-1], False)]:
        read, write = os.pipe()
        os.write(write, written)
        os.close(write)
        try:
            assert _gemini_containment.read_proof(read, nonce) is expected
        finally:
            os.close(read)


@pytest.mark.asyncio
async def test_agy_runs_with_a_private_umask_and_is_not_given_the_proof_descriptors(tmp_path, escaped):
    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os\n"
        "open(os.environ['ESCAPED'] + '.new', 'w').write('x')\n"
        "names = os.listdir('/proc/self/fd')\n"
        "fds = {n: os.readlink(f'/proc/self/fd/{n}') for n in names\n"
        "       if os.path.exists(f'/proc/self/fd/{n}')}\n"
        "open(os.environ['ESCAPED'] + '.info', 'w').write(json.dumps([os.umask(0), fds]))\n"
        "open(os.environ['ESCAPED'], 'w').write(json.dumps([os.getpid()]))\n"
        f"print({RESULT!r}, flush=True)\n"
    )
    cli.chmod(0o755)
    _, runtime, processes, _ = make_runtime(tmp_path, cli, escaped)
    assert await runtime.turn("hello") == _gemini_runtime.Outcome.OK
    umask, fds = json.loads(Path(str(escaped) + ".info").read_text())
    assert umask == 0o077
    assert (Path(str(escaped) + ".new").stat().st_mode & 0o777) == 0o600
    # Only stdio, and the descriptor of the directory listing itself, may be open: none of the shim's pipes.
    assert not [fd for fd, target in fds.items() if "pipe:" in target and int(fd) > 2], fds
    assert not any(alive(pid) for pid in json.loads(escaped.read_text()))
    assert descendants_contained(processes[0])


def test_proof_needs_the_byte_and_end_of_file():
    for written, closed, expected in [
        (b"C", True, True),
        (b"", True, False),
        (b"CC", True, False),
        (b"C", False, False),
    ]:
        read, write = os.pipe()
        os.write(write, written)
        if closed:
            os.close(write)
        try:
            assert _gemini_containment.read_proof(read, b"C") is expected
        finally:
            os.close(read)
            if not closed:
                os.close(write)


def test_shim_refuses_to_run_without_a_subreaper(tmp_path):
    # Simulate a kernel without PR_SET_CHILD_SUBREAPER: prctl fails, so agy must never start.
    marker = tmp_path / "ran"
    shim = _gemini_containment.SHIM.replace("prctl(36, 1, 0, 0, 0)", "prctl(-1, 1, 0, 0, 0)")
    go_r, go_w = os.pipe()
    ready_r, ready_w = os.pipe()
    proof_r, proof_w = os.pipe()
    child = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-c",
            shim,
            str(go_r),
            str(ready_w),
            str(proof_w),
            "1",
            "1",
            "touch",
            str(marker),
        ],
        pass_fds=(go_r, ready_w, proof_w),
    )
    for fd in (go_r, ready_w, proof_w):
        os.close(fd)
    assert os.read(ready_r, 1) == b"n"
    os.close(go_w)
    assert child.wait(10) == 125
    assert not marker.exists()
    assert not _gemini_containment.read_proof(proof_r, b"C")
    os.close(proof_r)
    os.close(ready_r)


def run_shim(argv, *, shim=_gemini_containment.SHIM, limit="5"):
    """Run `argv` under the shim as the supervisor does; return the shim's exit status and its proof pipe."""
    nonce = _gemini_containment.new_nonce()
    go_r, go_w = os.pipe()
    ready_r, ready_w = os.pipe()
    proof_r, proof_w = os.pipe()
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", shim, str(go_r), str(ready_w), str(proof_w), "1", limit, *argv],
        pass_fds=(go_r, ready_w, proof_w),
    )
    for fd in (go_r, ready_w, proof_w):
        os.close(fd)
    try:
        assert os.read(ready_r, 1) == b"x"
        os.write(go_w, b"x" + nonce)
        status = child.wait(30)
        os.set_blocking(proof_r, False)
        return status, nonce, _gemini_containment.read_result(proof_r, nonce), proof_r
    finally:
        os.close(go_w)
        os.close(ready_r)


@pytest.mark.parametrize(
    ("script", "agy_status"),
    [("exit 0", 0), ("exit 7", 7), ("kill -9 $$", 137)],
)
def test_shim_reports_agys_status_on_the_proof_pipe_and_exits_with_its_own_success_code(script, agy_status):
    status, nonce, result, proof_r = run_shim(["sh", "-c", script])
    os.close(proof_r)
    assert status == _gemini_containment.CONTAINED_EXIT
    assert result == _gemini_containment.ProofResult(True, agy_status)


def test_shim_that_ran_out_of_reap_time_exits_124_and_proves_nothing():
    status, nonce, result, proof_r = run_shim(["sh", "-c", "exit 0"], limit="-1")
    os.close(proof_r)
    assert status == 124
    assert not result.contained


@pytest.mark.parametrize("exit_status", [124, 1])
@pytest.mark.asyncio
async def test_a_shim_exit_other_than_the_contained_one_proves_nothing_even_with_the_nonce(
    tmp_path, escaped, monkeypatch, exit_status
):
    """The nonce and agy's status are in the pipe; only the shim's timeout/error exit differs."""
    shim = _gemini_containment.SHIM.replace("sys.exit(0)\n", f"sys.exit({exit_status})\n")
    assert shim != _gemini_containment.SHIM
    monkeypatch.setattr(_gemini_containment, "SHIM", shim)
    _, runtime, processes, _ = make_runtime(
        tmp_path, fake_cli(tmp_path, "setsid child", linger=False), escaped
    )
    await runtime.turn("hello")
    process = processes[0]
    assert process._proc is not None
    await process._proc.wait()
    assert process._proc.returncode == exit_status
    assert process._proof_result(process._proc).contained, "precondition: the pipe holds the proof"
    assert not descendants_contained(process)


@pytest.mark.asyncio
async def test_a_failed_agy_turn_is_still_contained_and_its_status_reaches_the_caller(tmp_path, escaped):
    cli = tmp_path / "agy"
    cli.write_text("#!/usr/bin/env python3\nimport sys\nprint('boom', file=sys.stderr)\nsys.exit(3)\n")
    cli.chmod(0o755)
    _, runtime, processes, _ = make_runtime(tmp_path, cli, escaped)
    assert await runtime.turn("hello") != _gemini_runtime.Outcome.OK
    process = processes[0]
    assert process.returncode == 3
    assert process._wait_result == 3
    assert descendants_contained(process)


# Runs in a subprocess: the deployed adapter makes its own process non-dumpable for good, which the pytest
# process must not be.
DEPLOYED_SUPERVISOR = r"""
import ctypes, os, subprocess, sys
from flyte_agent_factory import _gemini
PR_GET_DUMPABLE = 3
libc = ctypes.CDLL(None, use_errno=True)
assert libc.prctl(PR_GET_DUMPABLE, 0, 0, 0, 0) == 1, "precondition: dumpable before the adapter starts"
adapter = _gemini.GeminiAdapter(from_deploy=True, containment_proof=lambda process: True)
if sys.argv[1] == "unconfigured":
    try:
        adapter._require_authority()
    except RuntimeError as exc:
        assert "not deployed" in str(exc), exc
    print(libc.prctl(PR_GET_DUMPABLE, 0, 0, 0, 0))
    raise SystemExit
try:
    adapter._require_authority()
except Exception as exc:  # the cluster is not there; the hardening comes first
    print("after:", type(exc).__name__, file=sys.stderr)
read, write = os.pipe()
child = subprocess.run(
    [sys.executable, "-c", "import os, sys\n"
     "try:\n    os.open(f'/proc/{os.getppid()}/fd/' + sys.argv[1], os.O_RDONLY)\n"
     "except PermissionError:\n    print('denied')\n"
     "else:\n    print('opened')\n", str(read)],
    capture_output=True, text=True,
)
print(libc.prctl(PR_GET_DUMPABLE, 0, 0, 0, 0), child.stdout.strip())
"""


def run_supervisor(mode, **env):
    return subprocess.run(
        [sys.executable, "-c", DEPLOYED_SUPERVISOR, mode],
        capture_output=True,
        text=True,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("AGENT_FACTORY_GEMINI")},
            **env,
        },
        timeout=60,
    )


def test_deployed_adapter_makes_the_supervisor_non_dumpable_and_hides_its_descriptors():
    done = run_supervisor(
        "deployed",
        AGENT_FACTORY_GEMINI_ACCOUNT="account-a",
        AGENT_FACTORY_GEMINI_SECRET="agents/gemini-login/token",
    )
    assert done.returncode == 0, done.stderr
    dumpable, opened = done.stdout.split()
    assert dumpable == "0"
    if os.geteuid() != 0:  # root may always open them
        assert opened == "denied"


def test_unconfigured_gemini_leaves_the_process_dumpable():
    done = run_supervisor("unconfigured")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "1"


def test_supervisor_hardening_fails_closed_when_prctl_fails(monkeypatch):
    class NoPrctl:
        def __init__(self, *args, **kwargs):
            pass

        def prctl(self, *args):
            return -1

    monkeypatch.undo()  # the autouse fixture's no-op must not hide the real function
    monkeypatch.setattr(ctypes, "CDLL", NoPrctl)  # the module object `_gemini_containment` calls through
    with pytest.raises(RuntimeError, match="PR_SET_DUMPABLE"):
        _gemini_containment.make_supervisor_undumpable()


def test_deployed_adapter_refuses_to_start_turns_when_the_hardening_fails(monkeypatch):
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_ACCOUNT", "account-a")
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_SECRET", "agents/gemini-login/token")

    def refuse():
        raise RuntimeError("Gemini containment is unavailable: prctl failed")

    monkeypatch.setattr(_gemini_containment, "make_supervisor_undumpable", refuse)
    adapter = GeminiAdapter(from_deploy=True, containment_proof=lambda process: True)
    with pytest.raises(RuntimeError, match="prctl failed"):
        adapter._require_authority()


@pytest.mark.asyncio
async def test_the_proof_pipes_read_end_is_close_on_exec(tmp_path, escaped):
    _, _, processes, _ = make_runtime(tmp_path, fake_cli(tmp_path, "setsid child", linger=True), escaped)
    process = processes[0]
    assert await process.submit("hello")
    assert process._proc is not None
    fd = process._proofs[process._proc.pid][0]
    assert not os.get_inheritable(fd)
    await process.stop(grace=0)
    await wait_terminated(process)
