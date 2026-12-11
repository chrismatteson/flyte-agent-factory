"""Timed-out gate commands must be allowed to clean up their child actions."""

import sys
import time

import pytest

from flyte_agent_factory import _gate_base, _gate_tests, _load_clock, _supervise_support, _timeline


@pytest.mark.parametrize("stubborn", [False, True])
@pytest.mark.parametrize("supervisor", [False, True])
async def test_timeout_terminates_then_kills_the_process_group(tmp_path, monkeypatch, stubborn, supervisor):
    ready = tmp_path / "ready"
    stopped = tmp_path / "stopped"
    script = tmp_path / "worker.py"
    script.write_text(
        "import signal, sys, time\n"
        "from pathlib import Path\n"
        "def stop(*args):\n"
        f"    Path({str(stopped)!r}).write_text('term')\n"
        + ("    time.sleep(60)\n" if stubborn else "    sys.exit(0)\n")
        + "signal.signal(signal.SIGTERM, stop)\n"
        + f"Path({str(ready)!r}).touch()\n"
        + "time.sleep(60)\n"
    )

    class Clock:
        def __init__(self, *args):
            pass

        def poll(self):
            return ready.exists()

        def attribution(self):
            return "test clock"

        def summary(self):
            return "test clock"

    monkeypatch.setattr(_load_clock, "LoadClock", Clock)
    monkeypatch.setattr(_gate_base, "_TERM_GRACE_S", 0.3, raising=False)
    start = time.monotonic()
    if supervisor:
        checks = tmp_path / "checks.sh"
        checks.write_text(f'exec "{sys.executable}" "{script}"\n')
        timeline = _timeline._Timeline()
        result = await _supervise_support._run_declared_checks(tmp_path, timeline, script="checks.sh")
        assert "exit code 124" in result and "timed out" in result
        assert timeline.checks is not None
        assert timeline.checks["timed_out"] == "test clock"
    else:
        code, result = _gate_base._run([sys.executable, str(script)], tmp_path, timeout=10)
        assert code == 124 and "command timed out after 10 seconds (test clock)" in result
    assert stopped.read_text() == "term"
    assert time.monotonic() - start < 5


@pytest.mark.parametrize("supervisor", [False, True])
async def test_group_leader_exit_does_not_interrupt_child_cleanup(tmp_path, monkeypatch, supervisor):
    ready = tmp_path / "ready"
    stopped = tmp_path / "stopped"
    script = tmp_path / "worker.py"
    script.write_text(
        "import os, signal, sys, time\n"
        "from pathlib import Path\n"
        "if os.fork() == 0:\n"
        "    def stop(*args):\n"
        "        time.sleep(0.15)\n"
        f"        Path({str(stopped)!r}).touch()\n"
        "        os._exit(0)\n"
        "    signal.signal(signal.SIGTERM, stop)\n"
        f"    Path({str(ready)!r}).touch()\n"
        "    time.sleep(60)\n"
        "else:\n"
        "    os.wait()\n"
    )

    class Clock:
        def __init__(self, *args):
            pass

        def poll(self):
            return ready.exists()

        def attribution(self):
            return "test clock"

        def summary(self):
            return "test clock"

    monkeypatch.setattr(_load_clock, "LoadClock", Clock)
    monkeypatch.setattr(_gate_base, "_TERM_GRACE_S", 0.5)
    if supervisor:
        (tmp_path / "checks.sh").write_text(f'exec "{sys.executable}" "{script}"\n')
        result = await _supervise_support._run_declared_checks(
            tmp_path, _timeline._Timeline(), script="checks.sh"
        )
        assert "exit code 124" in result
    else:
        assert _gate_base._run([sys.executable, str(script)], tmp_path, timeout=10)[0] == 124
    assert stopped.exists()


def test_supervisor_sigterm_cleans_up_checks_group(tmp_path):
    import signal
    import subprocess

    ready = tmp_path / "ready"
    stopped = tmp_path / "stopped"
    (tmp_path / "checks.sh").write_text(
        f'{sys.executable} -c "import signal,time,pathlib; '
        f"signal.signal(signal.SIGTERM, lambda *a: pathlib.Path('{stopped}').touch()); "
        f"pathlib.Path('{ready}').touch(); time.sleep(60)\"\n"
    )
    parent = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import asyncio,sys; from pathlib import Path; "
                "from flyte_agent_factory import _supervise_support, _timeline, _gate_base; "
                "_gate_base._TERM_GRACE_S = 0.3; "
                "asyncio.run(_supervise_support._run_declared_checks(Path(sys.argv[1]), "
                "_timeline._Timeline(), script='checks.sh'))"
            ),
            str(tmp_path),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 20
        while not ready.exists() and time.monotonic() < deadline and parent.poll() is None:
            time.sleep(0.05)
        assert ready.exists()
        parent.send_signal(signal.SIGTERM)
        parent.wait(timeout=15)
        assert stopped.exists()
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()


async def test_checks_clock_counts_setup_time(tmp_path, monkeypatch):
    limits = []

    class Clock:
        def __init__(self, limit, pid):
            limits.append(limit)

        def poll(self):
            return False

        def summary(self):
            return "test clock"

    def lookup(*args):
        time.sleep(0.2)
        return None

    monkeypatch.setattr(_load_clock, "LoadClock", Clock)
    monkeypatch.setattr(_gate_tests, "_run_image", lookup)
    monkeypatch.setattr(_supervise_support, "_CHECKS_TIMEOUT_S", 10)
    (tmp_path / "checks.sh").write_text("exit 0\n")
    await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), tmp_path / "junit", script="checks.sh", request_id="test-request"
    )
    assert 0 < limits[0] < 9.9


def test_supervisor_sigterm_allows_launcher_cleanup(tmp_path):
    import os
    import signal
    import subprocess

    ready = tmp_path / "ready"
    cleaned = tmp_path / "cleaned"
    launcher = tmp_path / "launcher.py"
    launcher.write_text(
        "import asyncio, sys\n"
        "from pathlib import Path\n"
        "from flyte_agent_factory import _slow_lane\n"
        "import os\n"
        "async def run(*args):\n"
        f"    Path({str(ready)!r}).write_text(str(os.getpid()))\n"
        "    try:\n"
        "        await asyncio.Event().wait()\n"
        "    finally:\n"
        f"        Path({str(cleaned)!r}).touch()\n"
        "_slow_lane._run_lane = run\n"
        "sys.exit(_slow_lane._run_remote(None, []))\n"
    )
    (tmp_path / "checks.sh").write_text(f'exec "{sys.executable}" "{launcher}"\n')
    parent = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import asyncio,sys; from pathlib import Path; "
                "from flyte_agent_factory import _supervise_support, _timeline, _gate_base; "
                "_gate_base._TERM_GRACE_S = 2; "
                "asyncio.run(_supervise_support._run_declared_checks(Path(sys.argv[1]), "
                "_timeline._Timeline(), script='checks.sh'))"
            ),
            str(tmp_path),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # Both the supervisor and launcher import Flyte before readiness; CPU contention can delay startup.
        deadline = time.monotonic() + 120
        while not ready.exists() and time.monotonic() < deadline and parent.poll() is None:
            time.sleep(0.05)
        assert ready.exists()
        parent.send_signal(signal.SIGTERM)
        parent.wait(timeout=10)
        assert cleaned.exists()
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()
        # A failed run must not leave its launcher behind for the next one.
        if ready.exists() and not cleaned.exists():
            try:
                os.kill(int(ready.read_text()), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass
