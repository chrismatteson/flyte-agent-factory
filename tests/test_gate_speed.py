"""The gate and the pre-review run each expensive thing once: pytest, the start tree's tools, mypy's cache."""

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from flyte_agent_factory import (
    _capacity,
    _gate_base,
    _gate_tests,
    _gates,
    _lane_shards,
    _session_config,
    _slow_lane,
    _supervise_support,
    _timeline,
)

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.real_factory_gates

PYTEST_RULE = {
    "python.md": "## TESTS-1 MUST\nEnforced: tool python -m pytest\nTimeout: 120\n",
    "engineering.md": "## TESTED-1 MUST\nEnforced: check factory:fail-to-pass\n",
}


def _budget_clock(now):
    # Hold the setup interval fixed, then let the cleanup deadline advance normally.
    calls = 0
    started = time.monotonic()

    def monotonic():
        nonlocal calls
        calls += 1
        return now[0] if calls <= 2 else now[0] + time.monotonic() - started

    return SimpleNamespace(monotonic=monotonic, time=time.time)


def git(path: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}
    return subprocess.run(
        ["git", *args], cwd=path, env=env, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """A sandbox-layout repo whose project `app` changed a function and the test that describes it."""
    git(tmp_path, "init")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "user.name", "test")
    app = tmp_path / "app"
    app.mkdir()
    (app / "main.py").write_text("def answer():\n    return 1\n")
    (app / "test_main.py").write_text(
        "from main import answer\n\ndef test_answer():\n    assert answer() == 1\n"
    )
    (tmp_path / ".gitignore").write_text("__pycache__/\n")
    git(tmp_path, "add", "app", ".gitignore")
    git(tmp_path, "commit", "-m", "base")
    _gates.capture_base(tmp_path, "app")
    git(tmp_path, "config", "user.email", "app@agent-factory.localhost")
    (app / "main.py").write_text("def answer():\n    return 2\n")
    (app / "test_main.py").write_text(
        "from main import answer\n\ndef test_answer():\n    assert answer() == 2\n"
    )
    git(tmp_path, "add", "app")
    git(tmp_path, "commit", "-m", "change answer")
    return tmp_path


class Timeline:
    review_round = 0

    def row(self, *args: Any) -> None:
        pass


def gate(workspace: Path, work: _gate_tests.GateWork | None = None) -> str:
    return _gates.run(workspace, "app", "", "", "DONE", PYTEST_RULE, Timeline(), "sandbox", [], work)


@pytest.fixture
def pytest_runs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, list[str]]]:
    """Record each pytest the gate starts, as (directory it ran in, argv), and run it for real."""
    runs: list[tuple[Path, list[str]]] = []
    real = _gate_base._run

    def counting(args: list[str], cwd: Path, **kw: Any) -> tuple[int, str]:
        if "pytest" in " ".join(args):
            runs.append((cwd, args))
        return real(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", counting)
    return runs


def on_head(runs: list[tuple[Path, list[str]]], workspace: Path) -> list[list[str]]:
    return [args for cwd, args in runs if workspace in cwd.parents or cwd == workspace]


def write_junit(directory: Path, head: str, *, passed: bool = True) -> None:
    """Leave what `checks.sh` leaves: both lanes' junit files and the commit they ran on."""
    outcome = "" if passed else "<failure message='assert 0'/>"
    directory.mkdir(exist_ok=True)
    (directory / "head").write_text(head + "\n")
    (directory / "fast.xml").write_text(
        "<testsuites><testsuite name='pytest' time='3.0'>"
        f"<testcase classname='test_main' name='test_answer'>{outcome}</testcase></testsuite></testsuites>"
    )
    (directory / "slow.xml").write_text(
        "<testsuites><testsuite name='pytest' time='42.5'>"
        "<testcase classname='test_other' name='test_slow'/></testsuite></testsuites>"
    )


def test_the_head_tree_is_tested_once_for_pr_005_and_eng_004(workspace, pytest_runs):
    """A pytest rule and the fail-to-pass check read one pytest run of the head tree, not two."""
    assert gate(workspace, _gate_tests.GateWork()) == ""
    assert len(on_head(pytest_runs, workspace)) == 1
    assert "--junitxml" in " ".join(on_head(pytest_runs, workspace)[0])


def test_the_gate_reads_the_pytest_run_checks_sh_made(workspace, pytest_runs, tmp_path):
    """A junit file from checks.sh, made on this commit after the checks began, replaces the head run."""
    since = time.time() - 1
    write_junit(tmp_path / "junit", git(workspace, "rev-parse", "HEAD"))
    work = _gate_tests.GateWork(junit_dir=tmp_path / "junit", checks_started=since)
    assert gate(workspace, work) == ""
    assert on_head(pytest_runs, workspace) == []
    assert work.pytest_reused
    assert work.slow_seconds == 42.5


@pytest.mark.parametrize(
    "fault", ["older than the checks", "another commit", "slow lane missing", "failing", "harness changed"]
)
def test_a_junit_file_that_cannot_stand_in_for_a_run_is_not_used(workspace, pytest_runs, tmp_path, fault):
    """An old, foreign, partial or failing run is ignored: the gate runs the tests itself."""
    head = "0" * 40 if fault == "another commit" else git(workspace, "rev-parse", "HEAD")
    write_junit(tmp_path / "junit", head, passed=fault != "failing")
    since = time.time() + 60 if fault == "older than the checks" else time.time() - 1
    if fault == "slow lane missing":
        (tmp_path / "junit" / "slow.xml").unlink()
    refused = "tests/conftest.py" if fault == "harness changed" else ""
    work = _gate_tests.GateWork(junit_dir=tmp_path / "junit", checks_started=since, reuse_refused=refused)
    assert gate(workspace, work) == ""
    assert len(on_head(pytest_runs, workspace)) == 1
    assert not work.pytest_reused


def test_the_base_run_is_kept_for_the_next_gate(workspace, pytest_runs):
    """The fail-to-pass base run depends on the start tree and the tests only, so a second gate reads it."""
    assert gate(workspace, _gate_tests.GateWork()) == ""
    first = _gate_tests.GateWork()
    assert gate(workspace, first) == ""
    base = [args for cwd, args in pytest_runs if workspace not in cwd.parents and cwd != workspace]
    assert len(base) == 1
    assert (first.base_runs, first.base_hits) == (1, 1)


def counting_tool(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """Rules for a linter that logs the directory it ran in and fails when the tree has `findings.txt`."""
    log = tmp_path / "calls.log"
    script = tmp_path / "counting-lint"
    script.write_text(
        f'#!/bin/sh\nbasename "$PWD" >> {log}\n[ -s findings.txt ] && cat findings.txt && exit 1\nexit 0\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return {"languages/checks.md": f"## LANG-901 MUST\nEnforced: tool {script}\n"}, log


def tree(path: Path, findings: str) -> Path:
    path.mkdir(parents=True)
    (path / "findings.txt").write_text(findings)
    return path


def test_a_start_trees_tool_run_is_kept_between_gate_runs(tmp_path):
    """The same start tree is judged by one tool run, however many gates look at it."""
    rules, log = counting_tool(tmp_path)
    for attempt in ("one", "two"):
        head = tree(tmp_path / attempt / "head", "a.py:1:1: E1 bad\n")
        start = tree(tmp_path / attempt / "start", "a.py:1:1: E1 bad\n")
        (result,) = _gates.standards_results(head, rules, configs=tmp_path / "c", start=start)
        assert "pre-existing" in result.output
    assert log.read_text().split() == ["head", "start", "head"]


def test_a_changed_start_tree_is_not_read_from_the_cache(tmp_path):
    """The cache is keyed by the tree's content: other content is a new run."""
    rules, log = counting_tool(tmp_path)
    for attempt, text in (("one", "a.py:1:1: E1 bad\n"), ("two", "a.py:1:1: E1 bad\na.py:2:1: E1 bad\n")):
        head = tree(tmp_path / attempt / "head", "a.py:1:1: E1 bad\n")
        start = tree(tmp_path / attempt / "start", text)
        _gates.standards_results(head, rules, configs=tmp_path / "c", start=start)
    assert log.read_text().split() == ["head", "start", "head", "start"]


def test_a_timeout_is_not_kept(tmp_path, monkeypatch):
    """A run that timed out says nothing about the tree, so the next gate tries again."""
    calls = []

    def timed_out() -> tuple[int, str]:
        calls.append(1)
        return 124, "command timed out"

    for _ in range(2):
        _gate_tests._cached_run(tmp_path, "key", "LANG-901", ["tool"], timed_out, None)
    assert len(calls) == 2


def test_tree_key_follows_content_and_ignores_tool_caches(tmp_path):
    """Equal content has one key wherever it lives; a cache a tool leaves behind does not change it."""
    one, two = tree(tmp_path / "one", "x"), tree(tmp_path / "two", "x")
    assert _gate_tests.tree_key(one) == _gate_tests.tree_key(two)
    (one / ".mypy_cache").mkdir()
    (one / ".mypy_cache" / "data.json").write_text("{}")
    assert _gate_tests.tree_key(one) == _gate_tests.tree_key(two)
    (two / "findings.txt").write_text("y")
    assert _gate_tests.tree_key(one) != _gate_tests.tree_key(two)


def test_the_cache_lives_under_home(tmp_path, monkeypatch):
    """The cache root is derived from $HOME (the container user's only writable place), not hardcoded."""
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert _gate_tests.cache_root() == tmp_path / ".cache" / "factory-gate"


def test_mypy_keeps_an_incremental_cache_per_tree_kind(tmp_path, monkeypatch):
    """Head and start each get a persistent --cache-dir, so neither rebuilds the other's."""
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "mypy").write_text("#!/bin/sh\n")
    (tools / "mypy").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    commands = []

    def run(args, cwd, **kw):
        commands.append((cwd.name, args))
        return 1, "a.py:1: error: bad  [misc]"

    monkeypatch.setattr(_gate_base, "_run", run)
    head, start = tree(tmp_path / "head", ""), tree(tmp_path / "start", "")
    rules = {"languages/python.md": "## TYPES-1 MUST\nEnforced: tool mypy .\n"}
    _gates.standards_results(head, rules, configs=tmp_path / "c", start=start)
    root = _gate_tests.cache_root() / "mypy"
    assert [(cwd, args[1:3]) for cwd, args in commands] == [
        ("head", ["--cache-dir", str(root / "head")]),
        ("start", ["--cache-dir", str(root / "start")]),
    ]


@pytest.mark.parametrize(
    ("reused", "base_runs", "base_hits", "base_seconds", "expected"),
    [
        (
            True,
            1,
            1,
            0.1,
            "pre-review 212s: checks 140s (slow lane 95s), gate 60s (pytest reused), base cached",
        ),
        (False, 2, 1, 31.0, "pre-review 212s: checks 140s (slow lane 95s), gate 60s, base 31s"),
        (False, 0, 0, 0.0, "pre-review 212s: checks 140s (slow lane 95s), gate 60s"),
    ],
)
def test_the_pre_review_row_says_where_the_time_went(reused, base_runs, base_hits, base_seconds, expected):
    """One row: the total, then checks, the slow lane, the gate and the base runs."""
    work = _gate_tests.GateWork(
        pytest_reused=reused, base_runs=base_runs, base_hits=base_hits, slow_seconds=95.2
    )
    work.seconds.update(gate=60.4 + base_seconds, base=base_seconds)
    assert _supervise_support._pre_review_row(212.4, 140.2, work) == expected


def test_the_gate_reports_its_time_and_what_it_reused(workspace, tmp_path):
    """After a gate, the work object holds the numbers the pre-review turns into its row."""
    write_junit(tmp_path / "junit", git(workspace, "rev-parse", "HEAD"))
    work = _gate_tests.GateWork(junit_dir=tmp_path / "junit", checks_started=time.time() - 1)
    gate(workspace, work)
    assert work.seconds["gate"] > 0 and work.pytest_reused and work.base_runs == 1


def test_checks_sh_runs_both_lanes_at_once_and_leaves_their_junit(tmp_path):
    """Asked for the slow lane, checks.sh runs both lanes at once, each with its junit, then lints."""
    repo = Path(__file__).resolve().parents[1]
    log = tmp_path / "uv.log"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/bash\necho "$*" >> {log}\n')
    uv.chmod(0o755)
    junit = tmp_path / "junit"
    junit.mkdir()
    env = {
        **os.environ,
        "PATH": f"{uv.parent}{os.pathsep}{os.environ['PATH']}",
        _gate_tests.PYTEST_JUNIT_ENV: str(junit),
        "AGENT_FACTORY_RUN_SLOW": "1",
    }
    subprocess.run(["bash", str(repo / "factory-improvement/checks.sh")], cwd=repo, env=env, check=True)
    calls = log.read_text().splitlines()
    lane_calls = [c for c in calls if "-m pytest" in c]
    assert len(lane_calls) == 2
    # No launcher (AGENT_FACTORY_TEST_LANE) and no request for a child action: both lanes run here.
    assert any(f"-m not slow --junitxml {junit}/fast.xml" in c for c in lane_calls)
    assert any(f"-m slow --junitxml {junit}/slow.xml" in c for c in lane_calls)
    assert (junit / "head").read_text().strip() == git(repo, "rev-parse", "HEAD")
    ruff = ["run", "--locked", "--with", "ruff", "ruff"]
    ruff_calls = [c.split()[:6] for c in calls if "ruff" in c]
    assert ruff_calls == [[*ruff, "check"], [*ruff, "format"]], ruff_calls  # locked (finding b)


def test_checks_sh_ends_with_each_lanes_verdict_whichever_lane_finished_last(tmp_path):
    """A failed fast lane's reason is in the last 12 KB (all the supervisor keeps) after a long slow lane."""
    repo = Path(__file__).resolve().parents[1]
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(
        "#!/bin/bash\n"
        'if [[ "$*" == *"not slow"* ]]; then\n'
        "  echo 'FAILED tests/test_a.py::t - AssertionError'\n"
        "  echo '=== 1 failed, 9 passed in 2.00s ==='; exit 1\n"
        "fi\n"
        'if [[ "$*" == *pytest* ]]; then\n'
        "  sleep 1; head -c 40000 /dev/zero | tr '\\0' x; echo; echo '=== 7 passed in 9.00s ==='\n"
        "fi\n"
    )
    uv.chmod(0o755)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("AGENT_FACTORY_SLOW_LANE", _gate_tests.PYTEST_JUNIT_ENV)
    }
    env.update(PATH=f"{uv.parent}{os.pathsep}{os.environ['PATH']}", AGENT_FACTORY_RUN_SLOW="1")
    run = subprocess.run(
        ["bash", str(repo / "factory-improvement/checks.sh")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 1
    tail = run.stdout[-12000:]
    assert tail.index("=== factory-improvement/checks.sh: fast lane exit 1 ===") < tail.index(
        "=== factory-improvement/checks.sh: slow lane exit 0 ==="
    )
    assert "FAILED tests/test_a.py::t - AssertionError\n=== 1 failed, 9 passed in 2.00s ===" in tail
    assert tail.endswith(
        "=== factory-improvement/checks.sh: slow lane exit 0 ===\n=== 7 passed in 9.00s ===\n"
    )


def test_checks_sh_waits_for_each_lanes_tee_before_its_verdicts(tmp_path):
    """A lane's output still in its `tee` when the lane ends is out before the verdicts, not after them."""
    repo = Path(__file__).resolve().parents[1]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uv").write_text(
        "#!/bin/bash\n"
        'if [[ "$*" == *"not slow"* ]]; then echo \'=== 1 failed in 1.00s ===\'; exit 1; fi\n'
        "if [[ \"$*\" == *pytest* ]]; then echo '=== 7 passed in 9.00s ==='; fi\n"
    )
    # A `tee` that writes a second after the lane has finished: a loaded pod's, made certain.
    real_tee = shutil.which("tee")
    assert real_tee
    (bin_dir / "tee").write_text(f'#!/bin/bash\nsleep 1\nexec {real_tee} "$@"\n')
    for name in ("uv", "tee"):
        (bin_dir / name).chmod(0o755)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("AGENT_FACTORY_SLOW_LANE", _gate_tests.PYTEST_JUNIT_ENV)
    }
    env.update(PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", AGENT_FACTORY_RUN_SLOW="1")
    run = subprocess.run(
        ["bash", str(repo / "factory-improvement/checks.sh")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 1
    assert run.stdout.endswith(
        "=== factory-improvement/checks.sh: fast lane exit 1 ===\n=== 1 failed in 1.00s ===\n"
        "=== factory-improvement/checks.sh: slow lane exit 0 ===\n=== 7 passed in 9.00s ===\n"
    ), run.stdout[-2000:]


def test_checks_sh_waits_for_a_slow_tee_before_printing_the_verdict(tmp_path):
    """Each lane's `tee` is waited for: a `tee` that is slow to write still comes out before the verdicts."""
    repo = Path(__file__).resolve().parents[1]
    real_tee = shutil.which("tee")
    assert real_tee is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tee = bin_dir / "tee"
    tee.write_text(f'#!/bin/bash\nsleep 1\nexec {shlex.quote(real_tee)} "$@"\n')
    tee.chmod(0o755)
    uv = bin_dir / "uv"
    uv.write_text(
        "#!/bin/bash\n"
        'if [[ "$*" == *"not slow"* ]]; then\n'
        "  echo 'FAILED tests/test_a.py::t - AssertionError'\n"
        "  echo '=== 1 failed, 9 passed in 2.00s ==='; exit 1\n"
        "fi\n"
        "if [[ \"$*\" == *pytest* ]]; then echo '=== 7 passed in 9.00s ==='; fi\n"
    )
    uv.chmod(0o755)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("AGENT_FACTORY_SLOW_LANE", _gate_tests.PYTEST_JUNIT_ENV)
    }
    env.update(PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", AGENT_FACTORY_RUN_SLOW="1")
    run = subprocess.run(
        ["bash", str(repo / "factory-improvement/checks.sh")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 1
    assert run.stdout.endswith(
        "=== factory-improvement/checks.sh: fast lane exit 1 ===\n"
        "FAILED tests/test_a.py::t - AssertionError\n=== 1 failed, 9 passed in 2.00s ===\n"
        "=== factory-improvement/checks.sh: slow lane exit 0 ===\n=== 7 passed in 9.00s ===\n"
    )


def test_checks_sh_leaves_the_slow_lane_to_ci_unless_asked(tmp_path):
    """By default only `not slow` runs here: the benchmark lane would hold a 4-CPU pod past its limit."""
    repo = Path(__file__).resolve().parents[1]
    log = tmp_path / "uv.log"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/bash\necho "$*" >> {log}\n')
    uv.chmod(0o755)
    env = {
        k: v for k, v in os.environ.items() if k not in ("AGENT_FACTORY_RUN_SLOW", "AGENT_FACTORY_SLOW_LANE")
    }
    env["PATH"] = f"{uv.parent}{os.pathsep}{os.environ['PATH']}"
    run = subprocess.run(
        ["bash", str(repo / "factory-improvement/checks.sh")],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    lane_calls = [c for c in log.read_text().splitlines() if "pytest" in c or "_slow_lane" in c]
    assert len(lane_calls) == 1 and "-m not slow" in lane_calls[0]
    assert "CI's slow job runs it" in run.stderr


def test_checks_sh_in_a_workspace_project_lends_the_launcher_the_root_run_context(tmp_path):
    """In a workspace subdirectory both lanes get the root's run context, and the link is gone after."""
    repo = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "workspace"
    project = workspace / "projects" / "one"
    (project / "factory-improvement").mkdir(parents=True)
    checks = repo / "factory-improvement/checks.sh"
    (project / "factory-improvement/checks.sh").write_bytes(checks.read_bytes())
    git(workspace, "init", "-q")
    (workspace / ".flyte").mkdir()
    (workspace / ".flyte/run_context.json").write_text("{}")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "lane.log"
    for name, body in {
        "uv": "exit 0",
        "test-lane": f'echo "$(cat .flyte/run_context.json) $*" >> {log}',
    }.items():
        (bin_dir / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_dir / name).chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "AGENT_FACTORY_SLOW_LANE": "child",
        "AGENT_FACTORY_TEST_LANE": str(bin_dir / "test-lane"),
    }
    subprocess.run(["bash", str(project / "factory-improvement/checks.sh")], cwd=project, env=env, check=True)
    lanes = sorted(log.read_text().splitlines())
    assert lanes == ["{} ", "{} --on-demand --no-local -m not slow"]
    assert not (project / ".flyte").exists() and not (project / ".flyte").is_symlink()


def test_checks_sh_with_arguments_narrows_the_run_and_leaves_no_junit(tmp_path):
    """Extra pytest arguments mean the run is not the whole suite, so the gate must not read it."""
    repo = Path(__file__).resolve().parents[1]
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/bash\necho "$*" >> {tmp_path / "uv.log"}\n')
    uv.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{uv.parent}{os.pathsep}{os.environ['PATH']}",
        _gate_tests.PYTEST_JUNIT_ENV: str(tmp_path),
    }
    subprocess.run(
        ["bash", str(repo / "factory-improvement/checks.sh"), "-k", "x"], cwd=repo, env=env, check=True
    )
    assert "--junitxml" not in (tmp_path / "uv.log").read_text()


def test_checks_sh_deselects_the_callers_host_tests_in_both_lanes_and_keeps_the_junit(tmp_path):
    """AGENT_FACTORY_CHECKS_DESELECT, one node id per line, reaches both lanes and keeps the junit record."""
    repo = Path(__file__).resolve().parents[1]
    log = tmp_path / "uv.log"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/bash\necho "$*" >> {log}\n')
    uv.chmod(0o755)
    junit = tmp_path / "junit"
    junit.mkdir()
    env = {
        **os.environ,
        "PATH": f"{uv.parent}{os.pathsep}{os.environ['PATH']}",
        _gate_tests.PYTEST_JUNIT_ENV: str(junit),
        "AGENT_FACTORY_RUN_SLOW": "1",
        "AGENT_FACTORY_CHECKS_DESELECT": "tests/test_a.py::test_one\n\ntests/test_b.py::test_two\n",
    }
    subprocess.run(["bash", str(repo / "factory-improvement/checks.sh")], cwd=repo, env=env, check=True)
    lane_calls = [c for c in log.read_text().splitlines() if "-m pytest" in c]
    assert len(lane_calls) == 2
    for lane in ("fast", "slow"):
        (call,) = [c for c in lane_calls if f"--junitxml {junit}/{lane}.xml" in c]
        assert call.endswith(" --deselect tests/test_a.py::test_one --deselect tests/test_b.py::test_two"), (
            call
        )
    assert (junit / "head").read_text().strip() == git(repo, "rev-parse", "HEAD")


async def test_the_pre_review_sends_the_slow_lane_to_a_child_action(tmp_path):
    """checks.sh gets the junit directory and asks for the slow lane in a child action."""
    checks = tmp_path / _session_config._checks_rel(_session_config._project_name)
    checks.parent.mkdir(parents=True, exist_ok=True)
    seen = tmp_path / "seen.txt"
    checks.write_text(f'echo "$AGENT_FACTORY_SLOW_LANE $AGENT_FACTORY_PYTEST_JUNIT_DIR" > {seen}')
    junit = tmp_path / "junit"
    junit.mkdir()
    await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )
    assert seen.read_text() == f"child {junit}\n"


async def test_the_pre_review_hands_checks_sh_an_interpreter_that_attaches_child_lanes(tmp_path, monkeypatch):
    """The project's venv lacks the Flyte controller: launched from it, the lanes fell back to this pod."""
    monkeypatch.delenv("AGENT_FACTORY_SLOW_LANE_PYTHON", raising=False)
    checks = tmp_path / _session_config._checks_rel(_session_config._project_name)
    checks.parent.mkdir(parents=True, exist_ok=True)
    seen = tmp_path / "seen.txt"
    checks.write_text(f'echo "$AGENT_FACTORY_SLOW_LANE_PYTHON" > {seen}')
    junit = tmp_path / "junit"
    junit.mkdir()
    await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )
    assert seen.read_text() == f"{sys.executable}\n"


def _harness_repo(tmp_path: Path) -> tuple[Path, str]:
    git(tmp_path, "init")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "user.name", "test")
    (tmp_path / "factory-improvement").mkdir()
    (tmp_path / "factory-improvement/checks.sh").write_text("pytest\n")
    (tmp_path / "app.py").write_text("x = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "base")
    return tmp_path, git(tmp_path, "rev-parse", "HEAD")


def _project_commit(repo: Path, path: str, text: str) -> None:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)
    git(repo, "add", path)
    git(
        repo,
        "-c",
        "user.email=p@agent-factory.localhost",
        "commit",
        "-m",
        "change",
        "--author",
        "p <p@agent-factory.localhost>",
    )


def test_a_round_that_leaves_the_test_harness_alone_may_reuse_checks_results(tmp_path):
    repo, base = _harness_repo(tmp_path)
    _project_commit(repo, "app.py", "x = 2\n")
    assert _gates.changed_test_harness(repo, "p", base) == []


@pytest.mark.parametrize(
    "path",
    [
        "factory-improvement/checks.sh",
        "tests/conftest.py",
        "pyproject.toml",
        "pytest.ini",
        "src/flyte_agent_factory/_slow_lane.py",
        "src/flyte_agent_factory/_lane_permit.py",
        "src/flyte_agent_factory/_policy.py",
        "src/flyte_agent_factory/_roles.py",
        "src/flyte_agent_factory/_standards_bundle.py",
        "src/flyte_agent_factory/_standards_select.py",
        "src/flyte_agent_factory/__init__.py",
        "src/flyte_agent_factory/child.py",
        "sitecustomize.py",
        "tests/usercustomize.py",
        "pytest.py",
        "lib/py.py",
        "vendor/_pytest/python.py",
        "pytest/__init__.py",
        "site/evil.pth",
        "uv.lock",
    ],
)
def test_a_round_that_changes_the_test_harness_cannot_reuse_checks_results(tmp_path, path):
    """The session writes checks.sh and conftest.py, so a junit they left is evidence only when unchanged."""
    repo, base = _harness_repo(tmp_path)
    _project_commit(repo, path, "changed\n")
    assert _gates.changed_test_harness(repo, "p", base) == [path]


def test_an_uncommitted_harness_change_also_blocks_reuse(tmp_path):
    repo, base = _harness_repo(tmp_path)
    (repo / "conftest.py").write_text("forged\n")
    assert _gates.changed_test_harness(repo, "p", base) == ["conftest.py"]


def test_every_file_checks_sh_runs_to_make_junit_is_test_harness():
    """A file checks.sh executes decides what the junit says, so changing it must disable reuse."""
    script = (ROOT / "factory-improvement/checks.sh").read_text()
    executed = {"factory-improvement/checks.sh"}
    for module in re.findall(r"-m\s+([\w.]+)", script):
        if module.split(".")[0] == "flyte_agent_factory":
            executed.add("src/" + module.replace(".", "/") + ".py")
    executed.update(re.findall(r"(?:^|\s)((?:\./)?[\w/.-]+\.(?:py|sh))\b", script, re.MULTILINE))
    # The launcher AGENT_FACTORY_TEST_LANE names runs `_slow_lane`, and a lane it cannot place runs here.
    assert _gates._TEST_HARNESS.search("src/flyte_agent_factory/_slow_lane.py")
    for path in sorted(executed):
        assert (ROOT / path.removeprefix("./")).is_file(), path
        assert _gates._TEST_HARNESS.search(path), path


def _modules_imported_by(*python_args: str) -> set[str]:
    """Return the flyte_agent_factory modules a fresh interpreter imports running `python_args`."""
    run = subprocess.run(
        [sys.executable, "-X", "importtime", *python_args],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        capture_output=True,
        text=True,
        check=True,
    )
    names = {line.rsplit("|", 1)[-1].strip() for line in run.stderr.splitlines() if "|" in line}
    return {name for name in names if name.split(".")[0] == "flyte_agent_factory"}


def test_every_package_module_the_slow_lane_launcher_imports_is_test_harness():
    """The launcher writes slow.xml, so a module it imports first can forge the junit."""
    imported = _modules_imported_by("-m", "flyte_agent_factory._slow_lane", "--help")
    # `main` imports child lazily, before it attaches to the run.
    imported |= _modules_imported_by("-c", "import flyte_agent_factory.child")
    imported |= {"flyte_agent_factory._slow_lane", "flyte_agent_factory.child"}
    assert "flyte_agent_factory" in imported
    for module in sorted(imported):
        path = Path("src", *module.split("."))
        path = path / "__init__.py" if (ROOT / path).is_dir() else path.with_suffix(".py")
        assert (ROOT / path).is_file(), path
        assert _gates._TEST_HARNESS.search(path.as_posix()), path


def test_the_slot_ships_every_package_module_the_slow_lane_launcher_imports():
    """The gate runs the launcher in the slot pod: a module it imports must ship, eagerly or in `include`."""
    from flyte_agent_factory import agent

    launcher = _modules_imported_by("-m", "flyte_agent_factory._slow_lane", "--help")
    eager = _modules_imported_by("-c", "import flyte_agent_factory.agent")
    shipped = {f"flyte_agent_factory.{Path(name).stem}" for name in agent.env.include}
    assert {"flyte_agent_factory._lane_shards", "flyte_agent_factory._slow_lane"} <= shipped
    assert {"flyte_agent_factory._state_bucket", "flyte_agent_factory._state_volume"} <= shipped
    assert "flyte_agent_factory._tick_guard" in shipped  # the scheduled ticks' guard, reached lazily
    assert launcher - eager - shipped == set()


def test_checks_sh_sends_both_lanes_through_the_launcher_when_asked_for_child_actions(tmp_path):
    """With AGENT_FACTORY_SLOW_LANE=child the fast lane is a child action too.

    Each lane has its own marker. The fast lane, the dearer one on a 4-CPU pod, is asked with --no-local, so
    that running it here when there is no run to attach to is checks.sh's decision.
    """
    repo = Path(__file__).resolve().parents[1]
    log = tmp_path / "uv.log"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/bash\necho "$*" >> {log}\n')
    uv.chmod(0o755)
    junit = tmp_path / "junit"
    junit.mkdir()
    lane = tmp_path / "test-lane"
    lane.write_text(f'#!/bin/bash\necho "lane $*" >> {log}\n')
    lane.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{uv.parent}{os.pathsep}{os.environ['PATH']}",
        _gate_tests.PYTEST_JUNIT_ENV: str(junit),
        _gate_tests.SLOW_LANE_ENV: "child",
        _gate_tests.TEST_LANE_ENV: str(lane),
    }
    subprocess.run(["bash", str(repo / "factory-improvement/checks.sh")], cwd=repo, env=env, check=True)
    lane_calls = [c for c in log.read_text().splitlines() if c.startswith("lane ")]
    assert sorted(lane_calls) == sorted(
        [
            f"lane --on-demand --no-local --junit {junit}/fast.xml -m not slow",
            f"lane --junit {junit}/slow.xml",
        ]
    )
    assert not [c for c in log.read_text().splitlines() if "-m pytest" in c], "a lane ran here"


def test_checks_sh_runs_the_slow_lane_here_when_asked_and_keeps_the_ask_from_the_suite(tmp_path):
    """AGENT_FACTORY_SLOW_LANE_HERE=1: the fast lane still goes to the launcher; the slow lane runs here.

    The variable is not passed on, so the suite's own runs of checks.sh see the default.
    """
    repo = Path(__file__).resolve().parents[1]
    log = tmp_path / "uv.log"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/bash\necho "$* here=${{AGENT_FACTORY_SLOW_LANE_HERE:-}}" >> {log}\n')
    uv.chmod(0o755)
    junit = tmp_path / "junit"
    junit.mkdir()
    lane = tmp_path / "test-lane"
    lane.write_text(f'#!/bin/bash\necho "lane $*" >> {log}\n')
    lane.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{uv.parent}{os.pathsep}{os.environ['PATH']}",
        _gate_tests.PYTEST_JUNIT_ENV: str(junit),
        _gate_tests.SLOW_LANE_ENV: "child",
        _gate_tests.TEST_LANE_ENV: str(lane),
        "AGENT_FACTORY_SLOW_LANE_HERE": "1",
    }
    subprocess.run(["bash", str(repo / "factory-improvement/checks.sh")], cwd=repo, env=env, check=True)
    calls = log.read_text().splitlines()
    assert [c for c in calls if c.startswith("lane ")] == [
        f"lane --on-demand --no-local --junit {junit}/fast.xml -m not slow"
    ]
    here = [c for c in calls if "-m pytest" in c]
    assert len(here) == 1 and f"-m slow --junitxml {junit}/slow.xml" in here[0], here
    uv_calls = [c for c in calls if not c.startswith("lane ")]
    assert uv_calls and all(c.endswith(" here=") for c in uv_calls), uv_calls


def _checks_sh_with_a_launcher_that_cannot_send_the_lane(tmp_path: Path, **env_vars: str):
    """Run checks.sh with a launcher that exits 75 for the fast lane on every attempt."""
    return _run_checks_sh_with_a_launcher(tmp_path, False, env_vars)


def _run_checks_sh_with_a_launcher_that_sends_the_lane_on_retry(tmp_path: Path, **env_vars: str):
    """Run checks.sh with a launcher that exits 75 for the fast lane once, then reports a remote pass."""
    return _run_checks_sh_with_a_launcher(tmp_path, True, env_vars)


def _run_checks_sh_with_a_launcher(tmp_path: Path, succeeds_on_retry: bool, env_vars: dict[str, str]):
    """Run checks.sh with a fake launcher and a `uv` that only logs, both writing to one call log."""
    repo = Path(__file__).resolve().parents[1]
    log = tmp_path / "uv.log"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/bash\necho "$*" >> {log}\n')
    uv.chmod(0o755)
    junit = tmp_path / "junit"
    junit.mkdir()
    lane = tmp_path / "test-lane"
    if succeeds_on_retry:
        marker = shlex.quote(str(tmp_path / "fast-attempted"))
        lane.write_text(
            f'#!/bin/bash\necho "lane $*" >> {shlex.quote(str(log))}\n'
            f'if [[ " $* " == *" --no-local "* ]] && [[ ! -e {marker} ]]; then\n'
            f"  touch {marker}\n  exit 75\nfi\n"
            "while [[ $# -gt 0 ]]; do\n"
            "  if [[ $1 == --junit ]]; then\n"
            '    echo \'<testsuite tests="1"/>\' > "$2"\n'
            '    echo \'{"completed": true, "code": 0}\' > "$2.result"\n'
            "    shift 2\n  else\n    shift\n  fi\ndone\n"
            'echo "=== lane verdict: remote success ==="\n'
        )
    else:
        lane.write_text(
            f'#!/bin/bash\necho "lane $*" >> {log}\n[[ " $* " != *" --no-local "* ]] || exit 75\n'
        )
    lane.chmod(0o755)
    env = {
        **{
            k: v
            for k, v in os.environ.items()
            if k not in {"FLYTE_INTERNAL_EXECUTION_ID", _gate_tests.RUN_HERE_ENV}
        },
        "PATH": f"{uv.parent}{os.pathsep}{os.environ['PATH']}",
        _gate_tests.PYTEST_JUNIT_ENV: str(junit),
        _gate_tests.SLOW_LANE_ENV: "child",
        _gate_tests.TEST_LANE_ENV: str(lane),
        **env_vars,
    }
    run = subprocess.run(
        ["bash", str(repo / "factory-improvement/checks.sh")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    return run, log.read_text().splitlines(), junit


def test_checks_sh_does_not_run_the_fast_lane_here_in_a_run_when_the_launcher_could_not_send_it(tmp_path):
    """In a run, exit 75 twice fails the checks without running the lane on this pod, and says why."""
    run, calls, junit = _checks_sh_with_a_launcher_that_cannot_send_the_lane(
        tmp_path, FLYTE_INTERNAL_EXECUTION_ID="run-1"
    )
    assert run.returncode == 1
    fast = f"lane --on-demand --no-local --junit {junit}/fast.xml -m not slow"
    assert [c for c in calls if c.startswith("lane ") and "-m not slow" in c] == [fast, fast]
    assert not [c for c in calls if "-m not slow" in c and "-m pytest" in c], "the fast lane ran here"
    assert "fast lane: not run here either" in run.stderr and "running here" not in run.stderr


def _assert_fast_lane_recovers_remotely(run, calls, junit):
    assert run.returncode == 0, run.stderr
    fast = f"lane --on-demand --no-local --junit {junit}/fast.xml -m not slow"
    assert [c for c in calls if c.startswith("lane ") and "-m not slow" in c] == [fast, fast]
    assert "fast lane: not sent to a child action on attempt 1" in run.stderr
    assert "=== lane verdict: remote success ===" in run.stdout
    assert (junit / "fast.xml").read_text() == '<testsuite tests="1"/>\n'
    assert json.loads((junit / "fast.xml.result").read_text()) == {"completed": True, "code": 0}
    assert not [c for c in calls if "-m pytest" in c]


def test_checks_sh_runs_the_fast_lane_here_in_a_run_when_opted_in(tmp_path):
    run, calls, junit = _checks_sh_with_a_launcher_that_cannot_send_the_lane(
        tmp_path, FLYTE_INTERNAL_EXECUTION_ID="run-1", **{_gate_tests.RUN_HERE_ENV: "1"}
    )
    assert run.returncode == 0, run.stderr
    here = [c for c in calls if "-m pytest" in c]
    assert len(here) == 1 and f"-m not slow --junitxml {junit}/fast.xml" in here[0], here
    assert "fast lane: running here, the launcher could not send it to a child action" in run.stderr


def test_checks_sh_runs_the_fast_lane_here_after_two_rounds_without_a_run_to_attach_to(tmp_path):
    """A launcher with no run to attach to (exit 75, --no-local) is asked twice; then the fast lane runs here.

    In a run, a lane without capacity exits 69 instead, and is never run here: see
    test_checks_sh_fails_without_running_here_when_the_fast_lane_finds_no_capacity.
    """
    repo = Path(__file__).resolve().parents[1]
    log = tmp_path / "uv.log"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/bash\necho "$*" >> {log}\n')
    uv.chmod(0o755)
    junit = tmp_path / "junit"
    junit.mkdir()
    lane = tmp_path / "test-lane"
    # Like the launcher: exit 75 only when told not to run the lane here; otherwise it runs it (a no-op).
    lane.write_text(f'#!/bin/bash\necho "lane $*" >> {log}\n[[ " $* " != *" --no-local "* ]] || exit 75\n')
    lane.chmod(0o755)
    env = {
        # No run: in one, a lane the launcher could not send is not run here (the test above).
        **{
            k: v
            for k, v in os.environ.items()
            if k not in {"FLYTE_INTERNAL_EXECUTION_ID", _gate_tests.RUN_HERE_ENV}
        },
        "PATH": f"{uv.parent}{os.pathsep}{os.environ['PATH']}",
        _gate_tests.PYTEST_JUNIT_ENV: str(junit),
        _gate_tests.SLOW_LANE_ENV: "child",
        _gate_tests.TEST_LANE_ENV: str(lane),
    }
    run = subprocess.run(
        ["bash", str(repo / "factory-improvement/checks.sh")],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    calls = log.read_text().splitlines()
    fast = f"lane --on-demand --no-local --junit {junit}/fast.xml -m not slow"
    assert [c for c in calls if c.startswith("lane ") and "-m not slow" in c] == [fast, fast]
    here = [c for c in calls if "-m pytest" in c]
    assert len(here) == 1 and f"-m not slow --junitxml {junit}/fast.xml" in here[0], here
    assert "fast lane: running here, the launcher could not send it to a child action" in run.stderr


def test_checks_sh_fails_when_fast_lane_remote_retries_are_exhausted(tmp_path):
    """In a run, two attempts that sent nothing (exit 75) fail the checks; the lane is not run on this pod."""
    run, calls, junit = _checks_sh_with_a_launcher_that_cannot_send_the_lane(
        tmp_path, FLYTE_INTERNAL_EXECUTION_ID="run-1"
    )
    fast = f"lane --on-demand --no-local --junit {junit}/fast.xml -m not slow"
    assert [c for c in calls if c.startswith("lane ") and "-m not slow" in c] == [fast, fast]
    assert run.returncode == 1
    assert "fast lane: not run here either: in a run" in run.stderr
    assert "AGENT_FACTORY_LANE_RUN_HERE=1 runs it here" in run.stderr and "running here" not in run.stderr
    assert not [c for c in calls if "-m not slow" in c and "-m pytest" in c], "the fast lane ran here"
    assert not (junit / "fast.xml").exists()


def test_checks_sh_fast_lane_recovers_on_the_second_remote_attempt_in_a_run_when_opted_in(tmp_path):
    run, calls, junit = _run_checks_sh_with_a_launcher_that_sends_the_lane_on_retry(
        tmp_path,
        FLYTE_INTERNAL_EXECUTION_ID="run-1",
        **{_gate_tests.RUN_HERE_ENV: "1"},
    )
    _assert_fast_lane_recovers_remotely(run, calls, junit)


def test_checks_sh_fast_lane_recovers_on_the_second_remote_attempt_without_a_run(tmp_path):
    """A transient failure outside a run recovers on the second remote attempt, before any local run."""
    run, calls, junit = _run_checks_sh_with_a_launcher_that_sends_the_lane_on_retry(tmp_path)
    _assert_fast_lane_recovers_remotely(run, calls, junit)


def test_checks_sh_fails_when_the_fast_lane_fails_in_its_child_action(tmp_path):
    """A failing lane in a child action fails the checks; it is not retried or run again here."""
    repo = Path(__file__).resolve().parents[1]
    log = tmp_path / "uv.log"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/bash\necho "$*" >> {log}\n')
    uv.chmod(0o755)
    lane = tmp_path / "test-lane"
    lane.write_text(f'#!/bin/bash\necho "lane $*" >> {log}\nexit 1\n')
    lane.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{uv.parent}{os.pathsep}{os.environ['PATH']}",
        _gate_tests.SLOW_LANE_ENV: "child",
        _gate_tests.TEST_LANE_ENV: str(lane),
    }
    run = subprocess.run(["bash", str(repo / "factory-improvement/checks.sh")], cwd=repo, env=env)
    assert run.returncode == 1
    calls = log.read_text().splitlines()
    assert len([c for c in calls if c.startswith("lane ") and "-m not slow" in c]) == 1
    assert not [c for c in calls if "-m not slow" in c and "-m pytest" in c]


def test_checks_sh_fails_without_running_here_when_the_fast_lane_finds_no_capacity(tmp_path):
    """A launcher whose shards found no room exits 69: checks fail; the lane is not retried or run here."""
    repo = Path(__file__).resolve().parents[1]
    log = tmp_path / "uv.log"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/bash\necho "$*" >> {log}\n')
    uv.chmod(0o755)
    lane = tmp_path / "test-lane"
    lane.write_text(f'#!/bin/bash\necho "lane $*" >> {log}\nexit {_capacity.LANE_NO_CAPACITY}\n')
    lane.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{uv.parent}{os.pathsep}{os.environ['PATH']}",
        _gate_tests.SLOW_LANE_ENV: "child",
        _gate_tests.TEST_LANE_ENV: str(lane),
    }
    run = subprocess.run(
        ["bash", str(repo / "factory-improvement/checks.sh")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 1
    calls = log.read_text().splitlines()
    assert len([c for c in calls if c.startswith("lane ") and "-m not slow" in c]) == 1
    assert not [c for c in calls if "-m pytest" in c], "a lane ran here"
    assert "running here" not in run.stderr


def test_checks_sh_runs_both_lanes_here_when_no_launcher_is_given(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    log = tmp_path / "uv.log"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/bash\necho "$*" >> {log}\n')
    uv.chmod(0o755)
    env = {
        **{k: v for k, v in os.environ.items() if k != _gate_tests.TEST_LANE_ENV},
        "PATH": f"{uv.parent}{os.pathsep}{os.environ['PATH']}",
        _gate_tests.SLOW_LANE_ENV: "child",
    }
    subprocess.run(["bash", str(repo / "factory-improvement/checks.sh")], cwd=repo, env=env, check=True)
    ran = log.read_text().splitlines()
    assert [c for c in ran if "-m not slow" in c] and [c for c in ran if "-m slow" in c]


def _child_lane_project(tmp_path: Path, *, lock: bool = True, tests: bool = True, slow: bool = True) -> Path:
    project = tmp_path / "proj"
    project.mkdir()
    marker = '[tool.pytest.ini_options]\nmarkers = ["slow: slow tests"]\n' if slow else ""
    (project / "pyproject.toml").write_text(marker or "[project]\nname = 'p'\n")
    if lock:
        (project / "uv.lock").write_text("")
    if tests:
        (project / "tests").mkdir()
    return project


def _junit_for(path: str, name: str) -> None:
    Path(path).write_text(
        f"<testsuites><testsuite name='pytest' time='1'><testcase classname='t' name='{name}'/>"
        "</testsuite></testsuites>"
    )


class LaneProcesses(list[dict[str, Any]]):
    """Each process the gate starts for the head run, as a dict; a launcher exits `launcher_code`."""

    launcher_code = 0
    required_s = 0
    not_run_output = "slow lane: no spot capacity within 0:02:00\n"
    #: What the run-image lookup prints and exits with; its calls are kept apart from the lanes'.
    image_lookup: tuple[int, str] = (0, "DEBUG controller noise\nimage=registry.example/agent:run-image\n")
    lookups: list[dict[str, Any]]
    #: The lanes `no_capacity_lanes` lets run; the others have no capacity.
    full: set[str]


@pytest.fixture
def lane_processes(monkeypatch: pytest.MonkeyPatch) -> LaneProcesses:
    """Fake `_gate_base._run`: launchers and local pytests both write the lane's junit, unless not run."""
    calls = LaneProcesses()
    calls.lookups = []

    def fake(args: list[str], cwd: Path, **kw: Any) -> tuple[int, str]:
        if "-c" in args:
            calls.lookups.append({"args": args, "cwd": cwd, "env": kw.get("env") or {}})
            return calls.image_lookup
        calls.append({"args": args, "cwd": cwd, "env": kw.get("env") or {}, "timeout": kw.get("timeout")})
        if "flyte_agent_factory._slow_lane" in args:
            junit = args[args.index("--junit") + 1]
            if calls.required_s and (
                int(kw["env"]["AGENT_FACTORY_LANE_BUDGET_S"]) <= calls.required_s
                or kw["timeout"] <= calls.required_s
            ):
                return 124, "simulated serial shards exceeded their deadline"
            if calls.launcher_code == _SLOW_NOT_RUN:
                return _SLOW_NOT_RUN, calls.not_run_output
            code = calls.launcher_code
            Path(args[args.index("--result") + 1]).write_text(json.dumps({"completed": True, "code": code}))
        else:
            junit = next(a.split("=", 1)[1] for a in args if a.startswith("--junitxml="))
            code = 0
        _junit_for(junit, "slow" if "slow" in args else "fast")
        return code, "ok\n"

    monkeypatch.setattr(_gate_base, "_run", fake)
    # Inside a run, which the image lookup needs; a fresh cache, so each test sees its own lookup.
    monkeypatch.setenv("FLYTE_INTERNAL_EXECUTION_ID", "run-under-test")
    monkeypatch.setenv("AGENT_FACTORY_LANE_REQUEST_ID", "test-request")
    monkeypatch.setattr(_gate_tests, "_RUN_IMAGES", {})
    return calls


_SLOW_NOT_RUN = 75


def test_child_lanes_send_both_lanes_through_the_deployed_launcher(tmp_path, lane_processes):
    import flyte_agent_factory

    project = _child_lane_project(tmp_path)

    run = _gate_tests._run_head_pytest(
        project, child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert run is not None and run.cases is not None and {c.name for c in run.cases} == {"fast", "slow"}
    assert len(lane_processes) == 2
    package_root = str(Path(flyte_agent_factory.__file__).resolve().parent.parent)
    lanes = []
    for call in lane_processes:
        args = call["args"]
        assert args[:4] == [sys.executable, "-P", "-m", "flyte_agent_factory._slow_lane"]
        assert "--no-local" in args and "--junit" in args
        assert call["cwd"] == project
        assert call["env"]["PYTHONPATH"] == package_root and str(project) not in call["env"]["PYTHONPATH"]
        assert call["env"][_gate_tests.SLOW_LANE_ENV] == "child"
        lanes.append(args[args.index("-m", 4) + 1])
    assert sorted(lanes) == ["not slow", "slow"]


def test_a_lane_the_launcher_did_not_run_fails_without_running_here_and_says_why(tmp_path, lane_processes):
    project = _child_lane_project(tmp_path)
    lane_processes.launcher_code = _SLOW_NOT_RUN

    run = _gate_tests._run_head_pytest(
        project, child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    # Changed requirement (#209): a run is attached, so a lane the launcher could not run is not run here.
    assert run is not None and run.code == _SLOW_NOT_RUN and run.cases is None and not run.capacity
    assert _local_pytests(lane_processes) == []
    assert run.output.count("child lane not run (") == 2 and "no spot capacity" in run.output
    assert run.output.count("; not run here either") == 2 and "ran here" not in run.output
    assert _gate_tests.judge_shared_run(run, run.code) is _gate_base.Status.FAIL


def test_the_reason_is_the_launchers_own_line_not_the_controller_log_ahead_of_it(tmp_path, lane_processes):
    project = _child_lane_project(tmp_path)
    lane_processes.launcher_code = _SLOW_NOT_RUN
    lane_processes.not_run_output = (
        "2026-11-07T03:47:54Z DEBUG flyte_controller_base::informer: processing\n"
        "slow lane: running locally, cannot attach to a Flyte run (no run context)\n"
        "slow lane: --no-local, so it was not run here (exit 75)\n"
    )

    run = _gate_tests._run_head_pytest(
        project, child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert run is not None and _local_pytests(lane_processes) == []
    assert run.output.count("child lane not run (slow lane: running locally, cannot attach") == 2
    # The launcher's own output is kept for the reader now that nothing runs here in its place, but the
    # reason is exactly its own first line: none of the controller's log.
    reasons = [line for line in run.output.splitlines() if line.startswith("child lane not run")]
    assert (
        reasons
        == [
            "child lane not run (slow lane: running locally, cannot attach to a Flyte run (no run context)); "
            "not run here either"
        ]
        * 2
    )


def test_child_lanes_run_on_the_runs_own_image_looked_up_once(tmp_path, lane_processes):
    """In the supervisor `FLYTE_INTERNAL_IMAGE` names the plain Flyte image, where most of a suite errors."""
    project = _child_lane_project(tmp_path)

    _gate_tests._run_head_pytest(
        project, child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert len(lane_processes.lookups) == 1
    lookup = lane_processes.lookups[0]
    assert lookup["args"][:3] == [sys.executable, "-P", "-c"] and lookup["cwd"] == project
    assert [c["env"]["FLYTE_INTERNAL_IMAGE"] for c in lane_processes] == [
        "registry.example/agent:run-image"
    ] * 2


def test_in_a_run_without_its_image_neither_lane_runs_here_and_the_run_says_why(tmp_path, lane_processes):
    project = _child_lane_project(tmp_path)
    lane_processes.image_lookup = (1, "FileNotFoundError: No run context file found\n")

    run = _gate_tests._run_head_pytest(
        project, child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    # A run is attached: running the suite on this pod is what overran its limits (#209).
    assert run is not None and run.code == _gate_tests._LANE_NOT_RUN and run.cases is None
    assert not list(lane_processes) and not run.capacity
    assert "the run's image could not be looked up); not run here either" in run.output


def test_outside_a_run_both_lanes_run_here_and_say_why(tmp_path, monkeypatch, lane_processes):
    project = _child_lane_project(tmp_path)
    monkeypatch.delenv("FLYTE_INTERNAL_EXECUTION_ID", raising=False)

    run = _gate_tests._run_head_pytest(
        project, child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert run is not None and run.code == 0
    assert lane_processes and all("flyte_agent_factory._slow_lane" not in c["args"] for c in lane_processes)
    assert not lane_processes.lookups
    assert "child lanes not used (no run to look the image up in): ran here" in run.output


def test_a_launcher_that_reports_pytests_own_result_is_used_as_is(tmp_path, lane_processes):
    project = _child_lane_project(tmp_path)
    lane_processes.launcher_code = 1

    run = _gate_tests._run_head_pytest(
        project, child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert run is not None and run.code == 1
    assert all("flyte_agent_factory._slow_lane" in c["args"] for c in lane_processes)


@pytest.mark.parametrize("missing", ["lock", "tests", "slow"])
def test_without_child_lanes_or_their_preconditions_the_lanes_run_here(tmp_path, lane_processes, missing):
    project = _child_lane_project(
        tmp_path, lock=missing != "lock", tests=missing != "tests", slow=missing != "slow"
    )

    _gate_tests._run_head_pytest(
        project, child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert lane_processes and all("flyte_agent_factory._slow_lane" not in c["args"] for c in lane_processes)


def test_child_lanes_are_off_by_default(tmp_path, lane_processes):
    _gate_tests._run_head_pytest(_child_lane_project(tmp_path))

    assert len(lane_processes) == 2
    assert all("flyte_agent_factory._slow_lane" not in c["args"] for c in lane_processes)
    assert _gate_tests.GateWork().child_lanes is False


def test_head_pytest_passes_child_lanes_on(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        _gate_tests,
        "_run_head_pytest",
        lambda project, child_lanes=False, work=None: seen.append(child_lanes),
    )

    _gate_tests.GateWork(share_pytest=True, child_lanes=True, request_id="test-request").head_pytest(tmp_path)

    assert seen == [True]


def test_the_pre_review_runs_the_gates_own_pytest_in_child_lanes():
    source = (ROOT / "src/flyte_agent_factory/_pre_review.py").read_text()
    construction = source[source.index("_gate_tests.GateWork(") :].split("\n    )", 1)[0]

    assert "child_lanes=True" in construction


@pytest.mark.parametrize(
    ("code", "output"),
    [
        (1, "No module named flyte_agent_factory._slow_lane\n"),
        (1, "Traceback (most recent call last):\nModuleNotFoundError: No module named 'dependency'\n"),
        (1, "No module named pytest\n"),
        (127, "launcher not found\n"),
        (124, "command timed out after 1200 seconds\n"),
        (-9, "launcher killed\n"),
        (70, "launcher setup failed\n"),
        (0, "launcher exited without reporting\n"),
    ],
)
def test_launcher_infrastructure_failure_fails_the_lane_without_running_it_here(
    tmp_path, monkeypatch, lane_processes, code, output
):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            return code, output
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    # Changed requirement (#209): with a run attached no lane runs on the session pod, whatever happened.
    assert result is not None and result.cases is None and not result.capacity
    assert result.code == 70 and result.uncertain
    assert _local_pytests(lane_processes) == []
    assert result.output.count("child lane uncertain; not run here either") == 2
    assert "ran here" not in result.output
    assert output.strip().splitlines()[-1] in result.output
    # Never PASS or report capacity without a valid outcome.
    assert _gate_tests.judge_shared_run(result, result.code).fails


def test_a_failed_upload_fails_the_lane_without_running_it_here(tmp_path, monkeypatch, lane_processes):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            return 74, "slow lane: upload failed: connection reset\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.cases is None and not result.capacity
    assert _local_pytests(lane_processes) == []
    assert result.uncertain and "slow lane: upload failed: connection reset" in result.output
    assert result.output.count("child lane uncertain; not run here either") == 2
    assert "exit 74: slow lane: upload failed: connection reset; missing pytest completion" in result.output


def test_a_launcher_that_exits_1_without_a_completion_file_fails_the_lane_without_running_it_here(
    tmp_path, monkeypatch, lane_processes
):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            return 1, "launcher failed\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert (
        result is not None
        and result.code == 70
        and result.uncertain
        and result.cases is None
        and not result.capacity
    )
    assert _local_pytests(lane_processes) == []
    assert "child lane uncertain" in result.output and "missing pytest completion" in result.output
    assert "not run here either" in result.output


def test_launcher_start_failure_fails_the_lane_without_running_it_here(tmp_path, monkeypatch, lane_processes):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            raise _gate_base.StartFailure("launcher cannot execute")
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    # Popen failed, so no launcher and no child: the launcher's own code, not uncertain, and not run here.
    assert result is not None and result.code == 127 and result.cases is None and not result.uncertain
    assert _local_pytests(lane_processes) == []
    assert "launcher cannot execute" in result.output and "not run here either" in result.output


@pytest.mark.parametrize("report", ["", "<broken", "<testsuites/>"])
def test_launcher_without_pytest_evidence_fails_the_lane_without_running_it_here(
    tmp_path, monkeypatch, lane_processes, report
):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            Path(args[args.index("--junit") + 1]).write_text(report)
            return 1, "launcher failed before pytest\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and result.cases is None
    assert _local_pytests(lane_processes) == []
    assert "not run here either" in result.output


@pytest.mark.parametrize("code", range(6))
def test_child_pytest_results_and_junit_are_preserved(tmp_path, monkeypatch, lane_processes, code):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            junit = Path(args[args.index("--junit") + 1])
            Path(args[args.index("--result") + 1]).write_text(json.dumps({"completed": True, "code": code}))
            failure = "<failure message='assertion failed'/>" if code == 1 else ""
            junit.write_text(
                "<testsuites><testsuite name='pytest'>"
                f"<testcase classname='tests.test_child' name='child'>{failure}</testcase>"
                "</testsuite></testsuites>"
            )
            return code, "child pytest output\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == code
    assert result.cases is not None and len(result.cases) == 2
    assert all(case.passed == (code != 1) for case in result.cases)
    assert not lane_processes
    assert "child pytest output" in result.output and "ran here" not in result.output


def test_a_failed_launchers_partial_report_is_not_evidence(tmp_path, monkeypatch, lane_processes):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            _junit_for(args[args.index("--junit") + 1], "stale child")
            return 70, "launcher infrastructure failed\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.cases is None
    assert _local_pytests(lane_processes) == []
    assert "launcher infrastructure failed" in result.output


def test_child_lane_with_no_selected_tests_preserves_empty_junit(tmp_path, monkeypatch, lane_processes):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            Path(args[args.index("--junit") + 1]).write_text(
                "<testsuites><testsuite name='pytest' tests='0'/></testsuites>"
            )
            Path(args[args.index("--result") + 1]).write_text(json.dumps({"completed": True, "code": 5}))
            return 5, "no tests selected\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 5 and result.cases == []
    assert not lane_processes
    assert "ran here" not in result.output


@pytest.mark.parametrize("code", range(6))
@pytest.mark.parametrize("launcher_code", [0, 1, 124, -9])
@pytest.mark.parametrize("report", [None, "<broken"])
def test_completed_child_without_junit_keeps_pytest_code(
    tmp_path, monkeypatch, lane_processes, code, launcher_code, report
):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            Path(args[args.index("--result") + 1]).write_text(json.dumps({"completed": True, "code": code}))
            if report is not None:
                Path(args[args.index("--junit") + 1]).write_text(report)
            return launcher_code, "pytest completed; report unavailable: No module named pytest in output\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == code and result.cases is None
    assert not lane_processes
    assert "ran here" not in result.output


@pytest.mark.parametrize(
    "record",
    [
        "",
        "{",
        "[]",
        "null",
        "{}",
        '{"completed": false, "code": 1}',
        '{"completed": true}',
        '{"completed": true, "code": true}',
        '{"completed": true, "code": "1"}',
        '{"completed": true, "code": 70}',
        '{"completed": 1, "code": 1}',
        '{"completed": true, "code": -1}',
    ],
)
def test_invalid_child_completion_fails_the_lane_even_with_junit(
    tmp_path, monkeypatch, lane_processes, record
):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            Path(args[args.index("--result") + 1]).write_text(record)
            _junit_for(args[args.index("--junit") + 1], "untrusted")
            return 1, "launcher stopped\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and result.cases is None
    assert _local_pytests(lane_processes) == []
    assert "child lane uncertain" in result.output and "invalid pytest completion" in result.output
    assert "not run here either" in result.output


@pytest.mark.parametrize(
    ("fast", "slow", "expected"), [(0, 5, 0), (5, 0, 0), (1, 5, 1), (5, 4, 4), (5, 5, 5)]
)
def test_completed_child_code5_aggregation(tmp_path, monkeypatch, lane_processes, fast, slow, expected):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            code = slow if args[-1] == "slow" else fast
            Path(args[args.index("--result") + 1]).write_text(json.dumps({"completed": True, "code": code}))
            return code, "pytest finished\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == expected and result.cases is None
    assert not lane_processes


def test_real_pytest_failure_without_junit_is_not_rerun(tmp_path, monkeypatch, lane_processes):
    from flyte_agent_factory import _slow_lane

    test_file = tmp_path / "test_fails.py"
    test_file.write_text("def test_failure():\n    assert False\n")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-o", "addopts=", str(test_file)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1 and "1 failed" in proc.stdout
    monkeypatch.setenv(_slow_lane.ENV_VAR, "child")
    monkeypatch.setattr(_slow_lane, "_attach", lambda: None)
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            code = _slow_lane.main(
                args[args.index("flyte_agent_factory._slow_lane") + 1 :],
                submit=lambda args, spot: (proc.returncode, proc.stdout, ""),
            )
            return code, proc.stdout
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 1 and result.cases is None
    assert "1 failed" in result.output and "ran here" not in result.output
    assert not lane_processes


# --- no capacity: a lane the cluster had no room for is not run here, and is not a failure ---


_LANE_NO_CAPACITY = 69
_CAPACITY_REASON = "no capacity: 2 of 5 shards (2 CPUs) not placed within 2m spot + 3m on-demand"


@pytest.fixture
def no_capacity_lanes(monkeypatch: pytest.MonkeyPatch, lane_processes: LaneProcesses) -> LaneProcesses:
    """Launchers report capacity outcomes; `lane_processes.full` names the lanes."""
    lane_processes.full = {"not slow", "slow"}
    fake = _gate_base._run

    def run(args: list[str], cwd: Path, **kw: Any) -> tuple[int, str]:
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1] if "-m" in args[4:] else "slow"
            if lane in lane_processes.full:
                lane_processes.append({"args": args, "cwd": cwd, "env": kw.get("env") or {}})
                Path(args[args.index("--result") + 1]).write_text(
                    json.dumps(
                        {"completed": False, "outcome": "capacity", "code": 69, "reason": _CAPACITY_REASON}
                    )
                )
                return _LANE_NO_CAPACITY, "slow lane: gave up\n"
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    return lane_processes


def _local_pytests(calls: LaneProcesses) -> list[dict[str, Any]]:
    return [c for c in calls if "flyte_agent_factory._slow_lane" not in c["args"]]


def test_a_lane_without_capacity_is_not_run_here(tmp_path, no_capacity_lanes):
    run = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert run is not None and _local_pytests(no_capacity_lanes) == []
    assert len(no_capacity_lanes) == 2
    assert _CAPACITY_REASON in run.capacity and run.cases is None and run.code == 0
    assert "ran here" not in run.output and "not a failure of the project's change" in run.output


def test_only_the_lane_without_capacity_is_missing_from_the_run(tmp_path, no_capacity_lanes):
    no_capacity_lanes.full = {"slow"}

    run = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert run is not None and _local_pytests(no_capacity_lanes) == []
    assert _CAPACITY_REASON in run.capacity and run.code == 0


def test_a_real_failure_in_the_other_lane_is_still_a_failure(tmp_path, no_capacity_lanes):
    no_capacity_lanes.full = {"slow"}
    no_capacity_lanes.launcher_code = 1

    run = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert run is not None and run.code == 1 and run.capacity
    assert _gate_tests.judge_shared_run(run, run.code) is _gate_base.Status.FAIL


def test_exit_69_without_a_result_is_uncertain(tmp_path, monkeypatch, lane_processes):
    fake = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            return 70, "launcher failed"
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and not result.capacity
    assert _local_pytests(lane_processes) == []


def test_a_reason_file_without_a_result_is_uncertain(tmp_path, monkeypatch, lane_processes):
    fake = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            Path(args[args.index("--junit") + 1] + ".capacity").write_text("")
            return 70, "launcher failed\n"
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and not result.capacity
    assert _local_pytests(lane_processes) == []


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_capacity_record_without_reason_is_uncertain(tmp_path, monkeypatch, lane_processes, reason):
    fake = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            Path(args[args.index("--result") + 1]).write_text(
                json.dumps({"completed": False, "outcome": "capacity", "code": 69, "reason": reason})
            )
            return 69, "launcher reported capacity without a reason"
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and not result.capacity
    assert _local_pytests(lane_processes) == []


def test_the_launcher_gets_a_wall_budget_below_the_test_timeout(tmp_path, lane_processes):
    _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    budgets = {c["env"]["AGENT_FACTORY_LANE_BUDGET_S"] for c in lane_processes}
    assert budgets == {str(_gate_base.TEST_TIMEOUT - 100)} and _gate_base.TEST_TIMEOUT == 1200


def test_local_pytest_is_limited_to_the_cpu_allowance(tmp_path, monkeypatch, lane_processes):
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    monkeypatch.setattr(_gate_base, "read_cpu_allowance", lambda: 4)

    _gate_tests._run_head_pytest(_child_lane_project(tmp_path))

    assert [c["env"]["PYTEST_XDIST_AUTO_NUM_WORKERS"] for c in lane_processes] == ["4", "4"]


def test_a_chosen_xdist_worker_count_is_kept(monkeypatch):
    monkeypatch.setattr(_gate_base, "read_cpu_allowance", lambda: 4)

    assert (
        _gate_base.set_xdist_env({"PYTEST_XDIST_AUTO_NUM_WORKERS": "2"})["PYTEST_XDIST_AUTO_NUM_WORKERS"]
        == "2"
    )


@pytest.mark.parametrize(
    ("cpu_max", "expected"),
    [
        ("400000 100000\n", 4),
        ("max 100000\n", None),
        ("150000 100000\n", 2),
        ("10000 100000\n", 1),
        ("x y\n", None),
    ],
)
def test_cpu_allowance_reads_the_cgroup_quota(tmp_path, monkeypatch, cpu_max, expected):
    (tmp_path / "cpu.max").write_text(cpu_max)
    monkeypatch.setattr(_gate_base, "_CPU_MAX", tmp_path / "cpu.max")
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(16)))

    assert _gate_base.read_cpu_allowance() == (expected or 16)


def test_the_gate_and_the_launcher_count_a_half_cpu_quota_alike(tmp_path, monkeypatch):
    """One reading of the quota: 2.5 CPUs is 3 workers in the gate as in the lane's own local run."""
    (tmp_path / "cpu.max").write_text("250000 100000\n")
    monkeypatch.setattr(_gate_base, "_CPU_MAX", tmp_path / "cpu.max")
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(16)))

    assert _gate_base.read_cpu_allowance() == _lane_shards.read_cpu_allowance(tmp_path / "cpu.max") == 3


def test_without_a_cgroup_file_the_affinity_set_is_the_allowance(tmp_path, monkeypatch):
    monkeypatch.setattr(_gate_base, "_CPU_MAX", tmp_path / "missing")
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0, 1, 2})

    assert _gate_base.read_cpu_allowance() == 3


def capacity_work() -> _gate_tests.GateWork:
    """A gate whose shared head run found no room for its lanes."""
    work = _gate_tests.GateWork(share_pytest=True)
    work._head = _gate_tests.HeadRun(0, _capacity.explain(_CAPACITY_REASON), None, 0.0, _CAPACITY_REASON)
    work._head_done = True
    return work


def test_pr_005_and_eng_004_report_no_capacity_and_it_blocks(workspace, pytest_runs):
    work = capacity_work()
    problem = gate(workspace, work)

    results = json.loads((workspace / ".claude-flyte/app/standards-results.json").read_text())
    by_rule = {r["rule"]: r for r in results}
    for rule in ("TESTS-1", "factory:fail-to-pass"):
        assert by_rule[rule]["status"] == "no capacity", by_rule[rule]
        assert _CAPACITY_REASON in by_rule[rule]["output"]
    assert (
        "not a failure of the project's change"
        in by_rule["TESTS-1"]["output"] + by_rule["factory:fail-to-pass"]["output"]
    )
    assert _gate_base.Status.NO_CAPACITY.blocks and not _gate_base.Status.NO_CAPACITY.fails
    head = work.head_pytest(workspace / "app")
    assert problem == "" and head is not None and head.capacity  # the supervisor reads work.capacity
    assert on_head(pytest_runs, workspace) == []  # the changed tests were not run here either


def test_gate_work_exposes_the_capacity_of_its_head_run(tmp_path, lane_processes, monkeypatch):
    work = _gate_tests.GateWork(share_pytest=True, child_lanes=True, request_id="test-request")
    monkeypatch.setattr(
        _gate_tests,
        "_run_head_pytest",
        lambda project, child_lanes=False, work=None: _gate_tests.HeadRun(0, "", None, 0.0, "no capacity: x"),
    )

    work.head_pytest(tmp_path)

    assert work.capacity == "no capacity: x"


def test_a_lane_whose_change_ran_out_is_a_failure_and_is_not_run_here(tmp_path, monkeypatch, lane_processes):
    """A shard that ran out of its own time is the change: running the suite here would only time out."""
    fake = _gate_base._run
    reason = "shard 2/5 (tests/test_b.py) ran out of its 960s in its own 2-CPU child"

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            record = {"completed": False, "outcome": "ran out", "code": 1, "reason": reason}
            Path(args[args.index("--result") + 1]).write_text(json.dumps(record))
            return 1, "slow lane: shard 2/5 ran out\n"
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 1 and not result.capacity
    assert f"child lane failed: {reason}; not run here either" in result.output
    assert "ran here" not in result.output and _local_pytests(lane_processes) == []
    assert _gate_tests.judge_shared_run(result, result.code) is _gate_base.Status.FAIL


def test_a_lane_whose_change_ran_out_of_memory_is_a_failure_and_is_not_run_here(
    tmp_path, monkeypatch, lane_processes
):
    """Whatever name a non-capacity outcome has, the record decides: the suite is not run here instead."""
    fake = _gate_base._run
    reason = "shard 2/5 (tests/test_b.py) ran out of its 5Gi memory in its own 2-CPU child"

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            record = {"completed": False, "outcome": "out of memory", "code": 1, "reason": reason}
            Path(args[args.index("--result") + 1]).write_text(json.dumps(record))
            return 1, "slow lane: shard 2/5 ran out of memory\n"
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 1 and not result.capacity
    assert f"child lane failed: {reason}; not run here either" in result.output
    assert "ran here" not in result.output and _local_pytests(lane_processes) == []
    assert _gate_tests.judge_shared_run(result, result.code) is _gate_base.Status.FAIL


def _checks_script(tmp_path: Path, text: str) -> Path:
    checks = tmp_path / _session_config._checks_rel(_session_config._project_name)
    checks.parent.mkdir(parents=True, exist_ok=True)
    checks.write_text(text)
    junit = tmp_path / "junit"
    junit.mkdir()
    return junit


async def test_a_lane_that_ran_out_beside_a_capacity_file_makes_the_checks_a_failure(tmp_path):
    """One lane ran out of its own time (the change), the other found no room: the change wins."""
    record = '{"completed": false, "outcome": "ran out", "code": 1, "reason": "shard 1/2 ran out"}'
    junit = _checks_script(
        tmp_path,
        f'echo "{_CAPACITY_REASON}" > "$AGENT_FACTORY_PYTEST_JUNIT_DIR/fast.xml.capacity"\n'
        f"echo '{record}' > \"$AGENT_FACTORY_PYTEST_JUNIT_DIR/slow.xml.result\"; exit 1\n",
    )

    problem = await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )

    assert not isinstance(problem, _capacity.ChecksNoCapacity) and "failed with exit code 1" in problem


async def test_a_lane_that_completed_with_failures_but_no_junit_makes_the_checks_a_failure(tmp_path):
    """pytest's code is the evidence when its report is missing: failed tests are not capacity."""
    junit = _checks_script(
        tmp_path,
        f'echo "{_CAPACITY_REASON}" > "$AGENT_FACTORY_PYTEST_JUNIT_DIR/fast.xml.capacity"\n'
        'echo \'{"completed": true, "code": 1}\' > "$AGENT_FACTORY_PYTEST_JUNIT_DIR/slow.xml.result"\n'
        "exit 1\n",
    )

    problem = await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )

    assert not isinstance(problem, _capacity.ChecksNoCapacity) and "failed with exit code 1" in problem


async def test_a_passing_lane_beside_a_lane_with_no_capacity_is_still_capacity(tmp_path):
    passed = '{"completed": true, "code": 0}'
    nothing = '{"completed": false, "outcome": "capacity", "code": 69, "reason": "none"}'
    junit = _checks_script(
        tmp_path,
        f'echo "{_CAPACITY_REASON}" > "$AGENT_FACTORY_PYTEST_JUNIT_DIR/slow.xml.capacity"\n'
        f"echo '{nothing}' > \"$AGENT_FACTORY_PYTEST_JUNIT_DIR/slow.xml.result\"\n"
        f"echo '{passed}' > \"$AGENT_FACTORY_PYTEST_JUNIT_DIR/fast.xml.result\"; exit 1\n",
    )

    problem = await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )

    assert isinstance(problem, _capacity.ChecksNoCapacity)
    assert problem.capacity == f"slow lane: {_CAPACITY_REASON}"


async def test_a_failing_checks_script_that_left_a_capacity_file_is_no_capacity(tmp_path):
    checks = tmp_path / _session_config._checks_rel(_session_config._project_name)
    checks.parent.mkdir(parents=True, exist_ok=True)
    junit = tmp_path / "junit"
    junit.mkdir()
    checks.write_text(
        f'echo "{_CAPACITY_REASON}" > "$AGENT_FACTORY_PYTEST_JUNIT_DIR/slow.xml.capacity"; exit 1\n'
    )

    problem = await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )
    capacity = getattr(problem, "capacity", "")

    assert capacity == f"slow lane: {_CAPACITY_REASON}"
    assert "no capacity" in problem and "not a failure of the project's change" in problem


async def test_a_lane_that_ran_and_failed_beside_a_capacity_file_is_an_ordinary_failure(tmp_path):
    """A failing test in the lane that did run is the project's failure, whatever the other lane found."""
    checks = tmp_path / _session_config._checks_rel(_session_config._project_name)
    checks.parent.mkdir(parents=True, exist_ok=True)
    junit = tmp_path / "junit"
    junit.mkdir()
    failing = '<testsuite><testcase classname="tests.test_x" name="test_y"><failure/></testcase></testsuite>'
    checks.write_text(
        f'echo "{_CAPACITY_REASON}" > "$AGENT_FACTORY_PYTEST_JUNIT_DIR/slow.xml.capacity"\n'
        f"echo '{failing}' > \"$AGENT_FACTORY_PYTEST_JUNIT_DIR/fast.xml\"; exit 1\n"
    )

    problem = await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )

    assert getattr(problem, "capacity", "") == "" and "failed with exit code 1" in problem


async def test_a_failing_checks_script_without_a_capacity_file_is_an_ordinary_failure(tmp_path):
    checks = tmp_path / _session_config._checks_rel(_session_config._project_name)
    checks.parent.mkdir(parents=True, exist_ok=True)
    junit = tmp_path / "junit"
    junit.mkdir()
    checks.write_text("exit 1\n")

    problem = await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )
    capacity = getattr(problem, "capacity", "")

    assert capacity == "" and "failed with exit code 1" in problem and "no capacity" not in problem


async def test_a_timed_out_checks_script_with_a_capacity_file_is_no_capacity(tmp_path, monkeypatch):
    monkeypatch.setattr(_supervise_support, "_CHECKS_TIMEOUT_S", 1)
    checks = tmp_path / _session_config._checks_rel(_session_config._project_name)
    checks.parent.mkdir(parents=True, exist_ok=True)
    junit = tmp_path / "junit"
    junit.mkdir()
    checks.write_text(
        'echo "no capacity: late" > "$AGENT_FACTORY_PYTEST_JUNIT_DIR/fast.xml.capacity"; sleep 30\n'
    )

    problem = await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )
    capacity = getattr(problem, "capacity", "")

    assert capacity == "fast lane: no capacity: late" and "timed out" in problem


@pytest.mark.parametrize("elapsed", [0, 5])
async def test_checks_sh_gets_the_lane_budget_and_the_xdist_worker_count(tmp_path, monkeypatch, elapsed):
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    monkeypatch.setattr(_gate_base, "read_cpu_allowance", lambda: 4)
    now = [100.0]
    monkeypatch.setattr(_supervise_support, "time", _budget_clock(now))

    def lookup(*args):
        now[0] += elapsed
        return None

    monkeypatch.setattr(_gate_tests, "_run_image", lookup)
    checks = tmp_path / _session_config._checks_rel(_session_config._project_name)
    checks.parent.mkdir(parents=True, exist_ok=True)
    seen = tmp_path / "seen.txt"
    checks.write_text(f'echo "$AGENT_FACTORY_LANE_BUDGET_S $PYTEST_XDIST_AUTO_NUM_WORKERS" > {seen}')
    junit = tmp_path / "junit"
    junit.mkdir()

    await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )

    assert seen.read_text() == f"{_supervise_support._CHECKS_TIMEOUT_S - 120 - elapsed} 4\n"


@pytest.mark.parametrize("elapsed", [0.01, 5.2, 779.5])
async def test_checks_lane_budget_accounts_for_fractional_setup_time(tmp_path, monkeypatch, elapsed):
    now = [100.0]
    monkeypatch.setattr(_supervise_support, "time", _budget_clock(now))

    def lookup(*args):
        now[0] += elapsed
        return None

    monkeypatch.setattr(_gate_tests, "_run_image", lookup)
    checks = tmp_path / _session_config._checks_rel(_session_config._project_name)
    checks.parent.mkdir(parents=True, exist_ok=True)
    seen = tmp_path / "budget"
    checks.write_text(f'echo "$AGENT_FACTORY_LANE_BUDGET_S" > {seen}')
    junit = tmp_path / "junit"
    junit.mkdir()

    await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )

    budget = int(seen.read_text())
    remaining = _supervise_support._CHECKS_TIMEOUT_S - elapsed
    assert remaining - 120 <= budget < remaining - 119


def test_the_pre_review_row_mentions_no_capacity():
    work = _gate_tests.GateWork(capacity=_CAPACITY_REASON)

    assert _supervise_support._pre_review_row(10, 5, work).endswith(", no capacity")


def test_a_capacity_reason_names_its_lane_and_says_no_capacity_once(tmp_path, monkeypatch, lane_processes):
    fake = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args and "not slow" in args:
            Path(args[args.index("--result") + 1]).write_text(
                json.dumps(
                    {
                        "completed": False,
                        "outcome": "capacity",
                        "code": 69,
                        "reason": "no capacity: 1 of 1 shards",
                    }
                )
            )
            return 69, ""
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.capacity == "fast lane: no capacity: 1 of 1 shards"
    assert _capacity.explain(result.capacity).count("no capacity") == 1


def test_a_lane_whose_children_could_not_set_up_fails_says_so_and_is_not_run_here(
    tmp_path, monkeypatch, lane_processes
):
    # The children were placed and ran but could not build the lane (an image without git): running the whole
    # suite here instead is what overran the limits, and it is neither capacity nor the change.
    fake = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            return 78, (
                "slow lane: 12 test files, about 300s, in 2 shards of 2 CPUs (budget 1100s)\n"
                "slow lane: setup failed: 2 of 2 shards could not set up the lane in their child action, "
                "even on a retry on-demand (git: command not found); the lane did not run, "
                "and is not run here\n"
            )
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code != 0 and not result.capacity
    assert _local_pytests(lane_processes) == []
    assert "slow lane: setup failed: 2 of 2 shards" in result.output and "ran here" not in result.output
    assert _gate_tests.judge_shared_run(result, result.code) == _gate_base.Status.FAIL


def test_the_reason_a_lane_ran_here_is_not_the_launchers_plan(tmp_path, monkeypatch, lane_processes):
    fake = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            return 74, (
                "slow lane: 12 test files, about 300s, in 2 shards of 2 CPUs (budget 1100s)\n"
                "slow lane: the tree could not be uploaded (timeout)\n"
            )
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and "slow lane: the tree could not be uploaded" in result.output
    assert (
        "exit 74: slow lane: the tree could not be uploaded (timeout); missing pytest completion"
        in result.output
    )


async def test_checks_sh_lanes_get_the_runs_own_image(tmp_path, monkeypatch):
    # The supervisor's FLYTE_INTERNAL_IMAGE is the plain Flyte image, without git: every shard's setup failed.
    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "plain-flyte:1")
    monkeypatch.setenv("FLYTE_INTERNAL_EXECUTION_ID", "run-1")
    monkeypatch.setattr(_gate_tests, "_run_image", lambda project, env: "run-image:7")
    checks = tmp_path / _session_config._checks_rel(_session_config._project_name)
    checks.parent.mkdir(parents=True, exist_ok=True)
    seen = tmp_path / "seen.txt"
    checks.write_text(f'echo "$AGENT_FACTORY_TEST_LANE" > {seen}')
    junit = tmp_path / "junit"
    junit.mkdir()

    await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )

    # The lanes get it through the launcher (#202), which the child is started from.
    assert seen.read_text().strip() == str(junit / "lane" / "test-lane")
    assert "FLYTE_INTERNAL_IMAGE=run-image:7" in (junit / "lane" / "test-lane").read_text()


async def test_checks_sh_lanes_do_not_run_here_when_the_runs_image_cannot_be_looked_up(tmp_path, monkeypatch):
    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "plain-flyte:1")
    monkeypatch.setenv("FLYTE_INTERNAL_EXECUTION_ID", "run-1")
    monkeypatch.setattr(_gate_tests, "_run_image", lambda project, env: "")
    checks = tmp_path / _session_config._checks_rel(_session_config._project_name)
    checks.parent.mkdir(parents=True, exist_ok=True)
    seen = tmp_path / "seen.txt"
    checks.write_text(f'"$AGENT_FACTORY_TEST_LANE" -- bash -c \'echo "$FLYTE_INTERNAL_IMAGE"\' > {seen} 2>&1')
    junit = tmp_path / "junit"
    junit.mkdir()

    await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )

    # No child is offered the plain image (its setup fails there), and a run is attached: the lane is not
    # run here either (#209), and says so.
    said = seen.read_text()
    assert "plain-flyte:1" not in said
    assert "could not be looked up, so this lane is not run in a child action, nor here" in said


# Opting into local execution permits fallback only when no child could have been launched.
@pytest.fixture
def run_here(monkeypatch):
    monkeypatch.setenv(_gate_tests.RUN_HERE_ENV, "1")


def test_unreported_lane_does_not_run_here_even_when_opted_in(
    run_here, tmp_path, monkeypatch, lane_processes
):
    """An attempt that may have submitted (exit 1, no record) is not cleared by a later exit 75.

    Owner direction 2026-12-06: fail-closed where a child may still be running: the first attempt ran, so a
    child may exist, even though the second sent nothing.
    """
    fake_run = _gate_base._run
    calls: dict[str, int] = {}

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            calls[lane] = calls.get(lane, 0) + 1
            if calls[lane] == 1:
                return 1, "launcher stopped after submitting\n"
            return _SLOW_NOT_RUN, "slow lane: no spot capacity\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and result.cases is None
    assert _local_pytests(lane_processes) == []
    assert calls == {"not slow": 2, "slow": 2}
    assert result.output.count("child lane uncertain; not run here either") == 2
    assert "ran here" not in result.output


def test_exit_75_on_both_attempts_runs_the_lane_here_when_opted_in(run_here, tmp_path, lane_processes):
    """Exit 75 with no record or capacity reason is `_slow_lane.main` before any upload or submit."""
    project = _child_lane_project(tmp_path)
    lane_processes.launcher_code = _SLOW_NOT_RUN
    run = _gate_tests._run_head_pytest(project, child_lanes=True, work=_gate_tests.GateWork(request_id="r"))
    assert run is not None and run.code == 0 and run.cases is not None and len(run.cases) == 2
    assert not run.uncertain and run.output.count("ran here") == 2


def test_without_the_runs_image_both_lanes_run_here_and_say_why(run_here, tmp_path, lane_processes):
    project = _child_lane_project(tmp_path)
    lane_processes.image_lookup = (1, "FileNotFoundError: No run context file found\n")

    run = _gate_tests._run_head_pytest(
        project, child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    # No image means no launcher was offered a child: opted in, the lanes run here and say why.
    assert run is not None and run.code == 0
    assert lane_processes and all("flyte_agent_factory._slow_lane" not in c["args"] for c in lane_processes)
    assert "child lanes not used (the run's image could not be looked up)" in run.output


@pytest.mark.parametrize(
    ("code", "output"),
    [
        (1, "No module named flyte_agent_factory._slow_lane\n"),
        (1, "Traceback (most recent call last):\nModuleNotFoundError: No module named 'dependency'\n"),
        (1, "No module named pytest\n"),
        (127, "launcher not found\n"),
        (124, "command timed out after 1200 seconds\n"),
        (-9, "launcher killed\n"),
        (70, "launcher setup failed\n"),
        (0, "launcher exited without reporting\n"),
    ],
)
def test_unreported_launcher_failure_does_not_run_here_even_when_opted_in(
    run_here, tmp_path, monkeypatch, lane_processes, code, output
):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            return code, output
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70
    assert result.uncertain and result.cases is None
    assert _local_pytests(lane_processes) == []
    assert result.output.count("child lane uncertain; not run here either") == 2
    assert output.strip().splitlines()[-1] in result.output


def test_launcher_os_error_runs_local_pytest_start_failure(run_here, tmp_path, monkeypatch, lane_processes):
    """A launcher that cannot even start launched no child, so the opted-in lane runs here."""
    fake_run = _gate_base._run
    started = []

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            started.append(args[args.index("-m", 4) + 1])
            raise _gate_base.StartFailure("launcher cannot execute")
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 0 and result.cases is not None
    assert len(lane_processes) == 2
    assert not result.uncertain
    # Each lane tried its launcher twice before it fell back.
    assert sorted(started) == ["not slow"] * 2 + ["slow"] * 2
    assert "launcher cannot execute" in result.output


@pytest.mark.parametrize("report", ["", "<broken", "<testsuites/>"])
def test_missing_pytest_evidence_does_not_run_here_even_when_opted_in(
    run_here, tmp_path, monkeypatch, lane_processes, report
):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            Path(args[args.index("--junit") + 1]).write_text(report)
            return 1, "launcher failed before pytest\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and result.cases is None
    assert _local_pytests(lane_processes) == []


@pytest.mark.parametrize("code", [0, 1, 5])
def test_local_fallback_uses_only_its_own_result_and_report_start_failure(
    run_here, tmp_path, monkeypatch, lane_processes, code
):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            _junit_for(args[args.index("--junit") + 1], "stale child")
            raise _gate_base.StartFailure("launcher infrastructure failed")
        if "pytest" in args:
            return code, "local pytest output\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == code
    assert result.cases is None
    assert "local pytest output" in result.output and "launcher infrastructure failed" in result.output


@pytest.mark.parametrize(
    "record",
    [
        "",
        "{",
        "[]",
        "null",
        "{}",
        '{"completed": false, "code": 1}',
        '{"completed": true}',
        '{"completed": true, "code": true}',
        '{"completed": true, "code": "1"}',
        '{"completed": true, "code": 70}',
        '{"completed": 1, "code": 1}',
        '{"completed": true, "code": -1}',
    ],
)
def test_invalid_child_completion_does_not_fall_back_even_when_opted_in(
    run_here, tmp_path, monkeypatch, lane_processes, record
):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            Path(args[args.index("--result") + 1]).write_text(record)
            _junit_for(args[args.index("--junit") + 1], "untrusted")
            return 1, "launcher stopped\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and result.cases is None
    assert _local_pytests(lane_processes) == []
    assert "child lane uncertain" in result.output and "invalid pytest completion" in result.output


async def test_checks_sh_keeps_its_image_when_the_runs_cannot_be_looked_up(tmp_path, monkeypatch, run_here):
    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "plain-flyte:1")
    monkeypatch.setenv("FLYTE_INTERNAL_EXECUTION_ID", "run-1")
    monkeypatch.setattr(_gate_tests, "_run_image", lambda project, env: "")
    checks = tmp_path / _session_config._checks_rel(_session_config._project_name)
    checks.parent.mkdir(parents=True, exist_ok=True)
    seen = tmp_path / "seen.txt"
    checks.write_text(f'"$AGENT_FACTORY_TEST_LANE" -- bash -c \'echo "$FLYTE_INTERNAL_IMAGE"\' > {seen} 2>&1')
    junit = tmp_path / "junit"
    junit.mkdir()

    await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )

    # No child is offered the plain image (its setup fails there); the lane runs here, and says so.
    said = seen.read_text()
    assert "plain-flyte:1" in said
    assert "the run's image could not be looked up, so this lane runs here" in said


def test_the_runs_image_is_looked_up_once_for_checks_and_gate(tmp_path, lane_processes):
    project = _child_lane_project(tmp_path)
    work = _gate_tests.GateWork(share_pytest=True, child_lanes=True, request_id="test-request")

    assert work.run_image(project, {}) == "registry.example/agent:run-image"
    work.head_pytest(project)

    assert len(lane_processes.lookups) == 1
    assert [c["env"]["FLYTE_INTERNAL_IMAGE"] for c in lane_processes] == [
        "registry.example/agent:run-image"
    ] * 2


def test_capped_child_lanes_have_time_for_serial_shards(tmp_path, monkeypatch, lane_processes):
    monkeypatch.setenv("AGENT_FACTORY_LANE_CONCURRENCY", "1")
    project = _child_lane_project(tmp_path)
    (project / "tests/test_one.py").write_text("def test_one(): pass\n")
    (project / "tests/lane_durations.json").write_text(
        json.dumps({"not slow": {"tests/test_one.py": 1800}, "slow": {"tests/test_one.py": 1200}})
    )
    lane_processes.required_s = 3000
    run = _gate_tests._run_head_pytest(
        project, child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )
    assert run is not None and run.code == 0
    for call in lane_processes:
        budget = int(call["env"]["AGENT_FACTORY_LANE_BUDGET_S"])
        # The fake backend completes 3000 seconds of serial work without waiting on wall time.
        assert 3000 < budget < call["timeout"]


async def test_capped_pre_review_scales_parent_and_launcher_together(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_FACTORY_LANE_CONCURRENCY", "1")
    monkeypatch.setattr(_supervise_support, "time", _budget_clock([100.0]))
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_one.py").write_text("def test_one(): pass\n")
    (tests / "lane_durations.json").write_text(
        json.dumps({"not slow": {"tests/test_one.py": 1800}, "slow": {"tests/test_one.py": 1200}})
    )
    checks = tmp_path / "checks.sh"
    checks.write_text('echo "$AGENT_FACTORY_LANE_BUDGET_S" > budget\n')
    junit = tmp_path / "junit"
    junit.mkdir()
    timeline = _timeline._Timeline()
    assert (
        await _supervise_support._run_declared_checks(
            tmp_path, timeline, junit, script="checks.sh", request_id="test-request"
        )
        == ""
    )
    budget = int((tmp_path / "budget").read_text())
    assert budget >= 3000
    assert timeline._activity is not None
    assert f"{budget + 120}s limit" in timeline._activity


def test_launcher_that_cannot_start_can_run_locally(run_here, tmp_path, lane_processes, monkeypatch):
    """Opted in, a lane whose launcher never started runs here once its one retry has also not started."""
    fake_run = _gate_base._run
    calls: dict[str, int] = {}

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            calls[lane] = calls.get(lane, 0) + 1
            assert kw["env"]["AGENT_FACTORY_LANE_REQUEST_ID"] == "test-request"
            raise _gate_base.StartFailure("launcher cannot start")
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )
    assert result is not None and result.code == 0 and result.cases is not None
    assert {case.name for case in result.cases} == {"fast", "slow"}
    assert not result.capacity and not result.uncertain
    assert len(_local_pytests(lane_processes)) == 2
    assert calls == {"not slow": 2, "slow": 2}
    assert "ran here" in result.output


def test_launcher_record_write_failure_never_runs_tests_locally(tmp_path, lane_processes, monkeypatch):
    project = _child_lane_project(tmp_path)
    (project / "tests/test_new.py").write_text("def test_new():\n    assert True\n")
    monkeypatch.setenv(_gate_tests.RUN_HERE_ENV, "1")
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            return 1, "RuntimeError: record write failed; child may still run\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    work = _gate_tests.GateWork(share_pytest=True, child_lanes=True, request_id="test-request")
    code, output = _gate_tests.fail_to_pass(
        project, ".", "", ["tests/test_new.py"], "", "", "", start=project, layout="root", work=work
    )
    assert code == 1
    assert "child lane uncertain" in output and "record write failed" in output
    assert _local_pytests(lane_processes) == []


def test_uncertain_launcher_never_runs_here_even_without_result(tmp_path, lane_processes, monkeypatch):
    project = _child_lane_project(tmp_path)
    lane_processes.launcher_code = 76
    monkeypatch.setenv(_gate_tests.RUN_HERE_ENV, "1")
    run = _gate_tests._run_head_pytest(
        project, child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )
    assert run is not None and run.code == 70 and not run.capacity
    assert _local_pytests(lane_processes) == []
    assert _gate_tests.judge_shared_run(run, run.code) is _gate_base.Status.FAIL


@pytest.mark.parametrize("code", [-9, -15, 137, 143])
@pytest.mark.parametrize("record", [None, "{", '{"completed": true, "code": 70}'])
@pytest.mark.parametrize("opt_in", [False, True])
def test_signalled_launcher_without_valid_completion_never_runs_here(
    tmp_path, monkeypatch, lane_processes, code, record, opt_in
):
    if opt_in:
        monkeypatch.setenv(_gate_tests.RUN_HERE_ENV, "1")
    else:
        monkeypatch.delenv(_gate_tests.RUN_HERE_ENV, raising=False)
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            if record is not None:
                Path(args[args.index("--result") + 1]).write_text(record)
            Path(args[args.index("--junit") + 1] + ".capacity").write_text("stale capacity")
            return code, "launcher interrupted\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and not result.capacity
    assert _gate_tests.judge_shared_run(result, result.code) is _gate_base.Status.FAIL
    assert _local_pytests(lane_processes) == []
    assert "not run here" in result.output and "launcher interrupted" in result.output


def test_signalled_lane_fails_when_other_lane_completes(run_here, tmp_path, monkeypatch, lane_processes):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            if "not slow" in args:
                return -9, "launcher killed\n"
            Path(args[args.index("--result") + 1]).write_text('{"completed": true, "code": 0}')
            return 0, "completed\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and not result.capacity
    assert _local_pytests(lane_processes) == []
    assert _gate_tests.judge_shared_run(result, result.code) is _gate_base.Status.FAIL


@pytest.mark.parametrize("capacity_reason", [False, True])
def test_timed_out_launcher_never_runs_here(run_here, tmp_path, monkeypatch, lane_processes, capacity_reason):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            if capacity_reason:
                Path(args[args.index("--junit") + 1] + ".capacity").write_text("no spot capacity")
            return 124, "command timed out after 1200 seconds\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and not result.capacity
    assert _local_pytests(lane_processes) == []
    assert "command timed out after 1200 seconds" in result.output
    assert "not run here" in result.output


@pytest.mark.parametrize("launcher_code", [-9, 124, 76, 143])
@pytest.mark.parametrize("cases", [None, "other", "failed"])
def test_fail_to_pass_does_not_rerun_uncertain_changed_tests(
    tmp_path, monkeypatch, lane_processes, launcher_code, cases
):
    project = _child_lane_project(tmp_path)
    (project / "tests/test_new.py").write_text("def test_new():\n    assert True\n")
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            if cases is not None:
                classname = "other" if cases == "other" else "tests.test_new"
                failure = '<failure message="failed"/>' if cases == "failed" else ""
                Path(args[args.index("--junit") + 1]).write_text(
                    f'<testsuite><testcase classname="{classname}" name="test_new">{failure}'
                    "</testcase></testsuite>"
                )
            return launcher_code, "launcher interrupted\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    work = _gate_tests.GateWork(share_pytest=True, child_lanes=True, request_id="test-request")
    code, output = _gate_tests.fail_to_pass(
        project, ".", "", ["tests/test_new.py"], "", "", "", start=project, layout="root", work=work
    )

    assert code == 1
    assert "child lane uncertain" in output and "launcher interrupted" in output
    assert _local_pytests(lane_processes) == []


@pytest.mark.parametrize("launcher_code", [0, 76])
@pytest.mark.parametrize("opt_in", [False, True])
def test_fail_to_pass_does_not_rerun_recorded_uncertain_lane(
    tmp_path, monkeypatch, lane_processes, launcher_code, opt_in
):
    project = _child_lane_project(tmp_path)
    (project / "tests/test_new.py").write_text("def test_new():\n    assert True\n")
    if opt_in:
        monkeypatch.setenv(_gate_tests.RUN_HERE_ENV, "1")
    else:
        monkeypatch.delenv(_gate_tests.RUN_HERE_ENV, raising=False)
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            result = Path(args[args.index("--result") + 1])
            _slow_lane._settle_lane(
                [_slow_lane.ShardEnd(1, problem="uncertain", tail="child may still be running")],
                [["tests/test_new.py"]],
                None,
                result,
                _slow_lane.Knobs(2, 1, 300, 1100),
            )
            return launcher_code, "launcher output\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    work = _gate_tests.GateWork(share_pytest=True, child_lanes=True, request_id="test-request")
    code, output = _gate_tests.fail_to_pass(
        project, ".", "", ["tests/test_new.py"], "", "", "", start=project, layout="root", work=work
    )

    assert code == 1
    assert "child may still be running" in output
    assert _local_pytests(lane_processes) == []


@pytest.mark.parametrize(
    "record",
    [
        {"completed": False, "outcome": outcome, "code": code}
        for outcome in ("uncertain", "ran out", "out of memory", "setup", "upload", "capacity")
        for code in (None, True, 0, 5, 69, 99)
        if not (outcome == "capacity" and code == 69 and type(code) is int)
    ]
    + [
        {"completed": False, "outcome": outcome}
        for outcome in ("uncertain", "ran out", "out of memory", "setup", "upload", "capacity")
    ],
)
def test_invalid_noncompletion_beside_passing_lane_fails_closed(
    tmp_path, monkeypatch, lane_processes, record
):
    monkeypatch.setenv(_gate_tests.RUN_HERE_ENV, "1")
    fake = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args and args[-1] == "slow":
            Path(args[args.index("--result") + 1]).write_text(json.dumps(record))
            _junit_for(args[args.index("--junit") + 1], "untrusted")
            return 0, "malformed result"
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )
    assert result is not None and result.code != 0 and result.uncertain and result.cases is None
    assert _local_pytests(lane_processes) == []
    assert _gate_tests.judge_shared_run(result, result.code) is _gate_base.Status.FAIL


def test_post_start_oserror_is_uncertain_beside_passing_lane(tmp_path, monkeypatch, lane_processes):
    monkeypatch.setenv(_gate_tests.RUN_HERE_ENV, "1")
    fake = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args and args[-1] == "slow":
            _junit_for(args[args.index("--junit") + 1], "untrusted")
            raise OSError("output read failed after start")
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )
    assert result is not None and result.code != 0 and result.uncertain and result.cases is None
    assert _local_pytests(lane_processes) == []
    assert "output read failed after start" in result.output


def test_run_distinguishes_popen_start_failure(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("Popen failed")

    monkeypatch.setattr(subprocess, "Popen", fail)
    with pytest.raises(_gate_base.StartFailure, match="Popen failed"):
        _gate_base._run(["launcher"], tmp_path, raise_on_start_error=True)
    assert _gate_base._run(["launcher"], tmp_path)[0] == 126


def test_launcher_os_error_fails_the_lane_without_running_it_here(tmp_path, monkeypatch, lane_processes):
    fake_run = _gate_base._run
    launcher_calls = []

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            launcher_calls.append(args[args.index("-m", 4) + 1])
            raise PermissionError("launcher cannot execute")
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 127 and result.cases is None
    assert not result.uncertain and not result.capacity
    assert _local_pytests(lane_processes) == []
    assert "launcher cannot execute" in result.output and "not run here either" in result.output
    assert sorted(launcher_calls) == ["not slow"] * 2 + ["slow"] * 2


def test_a_lane_the_launcher_did_not_run_runs_here_and_says_why(run_here, tmp_path, lane_processes):
    project = _child_lane_project(tmp_path)
    lane_processes.launcher_code = _SLOW_NOT_RUN

    run = _gate_tests._run_head_pytest(
        project, child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert run is not None and run.code == 0 and run.cases is not None and len(run.cases) == 2
    local = [c["args"] for c in lane_processes if "flyte_agent_factory._slow_lane" not in c["args"]]
    assert len(local) == 2 and all(a[1:3] == ["-m", "pytest"] for a in local)
    assert run.output.count("child lane not run (") == 2 and "no spot capacity" in run.output


@pytest.mark.parametrize(
    ("code", "output"),
    [
        (1, "No module named flyte_agent_factory._slow_lane\n"),
        (1, "Traceback (most recent call last):\nModuleNotFoundError: No module named 'dependency'\n"),
        (1, "No module named pytest\n"),
        (127, "launcher not found\n"),
        (124, "command timed out after 1200 seconds\n"),
        (-9, "launcher killed\n"),
        (70, "launcher setup failed\n"),
        (0, "launcher exited without reporting\n"),
    ],
)
def test_launcher_infrastructure_failure_runs_local_pytest(
    run_here, tmp_path, monkeypatch, lane_processes, code, output
):
    """Owner direction 2026-12-06: fail-closed where a child may still be running.

    This launcher ran, so a child may exist.
    """
    fake_run = _gate_base._run
    calls: dict[str, int] = {}

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            calls[lane] = calls.get(lane, 0) + 1
            return code, output
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and result.cases is None
    assert not result.capacity
    assert _local_pytests(lane_processes) == []
    assert calls == {"not slow": 2, "slow": 2}
    assert result.output.count("child lane uncertain; not run here either") == 2
    assert "ran here" not in result.output
    assert output.strip().splitlines()[-1] in result.output


def test_launcher_os_error_runs_local_pytest(run_here, tmp_path, monkeypatch, lane_processes):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            raise PermissionError("launcher cannot execute")
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 0 and result.cases is not None
    assert len(lane_processes) == 2
    assert "launcher cannot execute" in result.output


@pytest.mark.parametrize("report", ["", "<broken", "<testsuites/>"])
def test_launcher_without_pytest_evidence_runs_here(run_here, tmp_path, monkeypatch, lane_processes, report):
    """Owner direction 2026-12-06: fail-closed where a child may still be running.

    This launcher ran, so a child may exist.
    """
    fake_run = _gate_base._run
    calls: dict[str, int] = {}

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            calls[lane] = calls.get(lane, 0) + 1
            Path(args[args.index("--junit") + 1]).write_text(report)
            return 1, "launcher failed before pytest\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and result.cases is None
    assert not result.capacity
    assert _local_pytests(lane_processes) == []
    assert calls == {"not slow": 2, "slow": 2}
    assert "missing pytest completion" in result.output


@pytest.mark.parametrize("code", [0, 1, 5])
def test_local_fallback_uses_only_its_own_result_and_report(
    run_here, tmp_path, monkeypatch, lane_processes, code
):
    """Owner direction 2026-12-06: fail-closed where a child may still be running.

    This launcher ran, so a child may exist.
    """
    fake_run = _gate_base._run
    calls: dict[str, int] = {}

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            calls[lane] = calls.get(lane, 0) + 1
            _junit_for(args[args.index("--junit") + 1], "stale child")
            return 70, "launcher infrastructure failed\n"
        if "pytest" in args:
            return code, "local pytest output\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    # The stale child's report is not taken as this run's, and no local pytest stands in for it.
    assert result is not None and result.code == 70 and result.uncertain and result.cases is None
    assert _local_pytests(lane_processes) == []
    assert calls == {"not slow": 2, "slow": 2}
    assert "local pytest output" not in result.output and "launcher infrastructure failed" in result.output


@pytest.mark.parametrize(
    "record",
    [
        "",
        "{",
        "[]",
        "null",
        "{}",
        '{"completed": false, "code": 1}',
        '{"completed": true}',
        '{"completed": true, "code": true}',
        '{"completed": true, "code": "1"}',
        '{"completed": true, "code": 70}',
        '{"completed": 1, "code": 1}',
        '{"completed": true, "code": -1}',
    ],
)
def test_invalid_child_completion_falls_back_even_with_junit(
    run_here, tmp_path, monkeypatch, lane_processes, record
):
    """Owner direction 2026-12-06: fail-closed where a child may still be running.

    This launcher ran, so a child may exist.
    """
    fake_run = _gate_base._run
    calls: dict[str, int] = {}

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            calls[lane] = calls.get(lane, 0) + 1
            Path(args[args.index("--result") + 1]).write_text(record)
            _junit_for(args[args.index("--junit") + 1], "untrusted")
            return 1, "launcher stopped\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and result.cases is None
    assert _local_pytests(lane_processes) == []
    assert calls == {"not slow": 2, "slow": 2}
    assert "child lane uncertain" in result.output and "invalid pytest completion" in result.output


def test_a_lane_not_sent_on_the_first_attempt_recovers_remotely_without_running_here(
    run_here, tmp_path, lane_processes
):
    """Exit 75 on the first attempt only: the second remote attempt passes, and nothing runs here."""
    fake_run = _gate_base._run
    calls: dict[str, int] = {}

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            calls[lane] = calls.get(lane, 0) + 1
            assert kw["env"]["AGENT_FACTORY_LANE_REQUEST_ID"] == "test-request"
            if calls[lane] == 1:
                return _SLOW_NOT_RUN, "slow lane: no spot capacity\n"
        return fake_run(args, cwd, **kw)

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(_gate_base, "_run", run)
        result = _gate_tests._run_head_pytest(
            _child_lane_project(tmp_path),
            child_lanes=True,
            work=_gate_tests.GateWork(request_id="test-request"),
        )

    assert result is not None and result.code == 0 and result.cases is not None
    assert {case.name for case in result.cases} == {"fast", "slow"}
    assert not result.capacity and not result.uncertain
    assert _local_pytests(lane_processes) == []
    assert calls == {"not slow": 2, "slow": 2}


@pytest.mark.parametrize(
    ("code", "output"),
    [
        (1, "No module named flyte_agent_factory._slow_lane\n"),
        (1, "Traceback (most recent call last):\nModuleNotFoundError: No module named 'dependency'\n"),
        (1, "No module named pytest\n"),
        (127, "launcher not found\n"),
        (124, "command timed out after 1200 seconds\n"),
        (-9, "launcher killed\n"),
        (70, "launcher setup failed\n"),
        (0, "launcher exited without reporting\n"),
    ],
)
def test_launcher_infrastructure_failure_recovers_on_the_second_remote_attempt(
    run_here, tmp_path, monkeypatch, lane_processes, code, output
):
    """A launcher failure on the first attempt only: the second remote attempt recovers; nothing runs here."""
    fake_run = _gate_base._run
    calls: dict[str, int] = {}

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            calls[lane] = calls.get(lane, 0) + 1
            assert kw["env"]["AGENT_FACTORY_LANE_REQUEST_ID"] == "test-request"
            if calls[lane] == 1:
                return code, output
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )
    assert result is not None and result.code == 0 and result.cases is not None
    assert {case.name for case in result.cases} == {"fast", "slow"}
    assert not result.capacity and not result.uncertain
    assert _local_pytests(lane_processes) == []
    assert calls == {"not slow": 2, "slow": 2}


def test_launcher_os_error_after_start_recovers_on_the_second_remote_attempt(
    run_here, tmp_path, monkeypatch, lane_processes
):
    """A launcher failure on the first attempt only: the second remote attempt recovers; nothing runs here."""
    fake_run = _gate_base._run
    calls: dict[str, int] = {}

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            calls[lane] = calls.get(lane, 0) + 1
            assert kw["env"]["AGENT_FACTORY_LANE_REQUEST_ID"] == "test-request"
            if calls[lane] == 1:
                raise PermissionError("launcher cannot execute")
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )
    assert result is not None and result.code == 0 and result.cases is not None
    assert {case.name for case in result.cases} == {"fast", "slow"}
    assert not result.capacity and not result.uncertain
    assert _local_pytests(lane_processes) == []
    assert calls == {"not slow": 2, "slow": 2}


@pytest.mark.parametrize("report", ["", "<broken", "<testsuites/>"])
def test_launcher_without_pytest_evidence_recovers_on_the_second_remote_attempt(
    run_here, tmp_path, monkeypatch, lane_processes, report
):
    """A launcher failure on the first attempt only: the second remote attempt recovers; nothing runs here."""
    fake_run = _gate_base._run
    calls: dict[str, int] = {}

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            calls[lane] = calls.get(lane, 0) + 1
            assert kw["env"]["AGENT_FACTORY_LANE_REQUEST_ID"] == "test-request"
            if calls[lane] == 1:
                Path(args[args.index("--junit") + 1]).write_text(report)
                return 1, "launcher failed before pytest\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )
    assert result is not None and result.code == 0 and result.cases is not None
    assert {case.name for case in result.cases} == {"fast", "slow"}
    assert not result.capacity and not result.uncertain
    assert _local_pytests(lane_processes) == []
    assert calls == {"not slow": 2, "slow": 2}


@pytest.mark.parametrize("code", [0, 1, 5])
def test_stale_child_report_is_dropped_when_the_second_remote_attempt_recovers(
    run_here, tmp_path, monkeypatch, lane_processes, code
):
    """A launcher failure on the first attempt only: the second remote attempt recovers; nothing runs here."""
    fake_run = _gate_base._run
    lane_processes.launcher_code = code
    calls: dict[str, int] = {}

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            calls[lane] = calls.get(lane, 0) + 1
            assert kw["env"]["AGENT_FACTORY_LANE_REQUEST_ID"] == "test-request"
            if calls[lane] == 1:
                _junit_for(args[args.index("--junit") + 1], "stale child")
                return 70, f"launcher infrastructure failed; local code {code}\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )
    assert result is not None and result.code == code and result.cases is not None
    assert {case.name for case in result.cases} == {"fast", "slow"}
    assert not result.capacity and not result.uncertain
    assert _local_pytests(lane_processes) == []
    assert calls == {"not slow": 2, "slow": 2}


@pytest.mark.parametrize(
    "record",
    [
        "",
        "{",
        "[]",
        "null",
        "{}",
        '{"completed": false, "code": 1}',
        '{"completed": true}',
        '{"completed": true, "code": true}',
        '{"completed": true, "code": "1"}',
        '{"completed": true, "code": 70}',
        '{"completed": 1, "code": 1}',
        '{"completed": true, "code": -1}',
    ],
)
def test_invalid_child_completion_recovers_on_the_second_remote_attempt(
    run_here, tmp_path, monkeypatch, lane_processes, record
):
    """An invalid completion record recovers by a remote relaunch of the same durable request (which
    reattaches to or reads its shards by name), not by a local run, and still ends in a pass."""
    fake_run = _gate_base._run

    launcher_calls = []

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            launcher_calls.append((lane, kw["env"]["AGENT_FACTORY_LANE_REQUEST_ID"]))
            if sum(1 for called, _ in launcher_calls if called == lane) == 1:
                Path(args[args.index("--result") + 1]).write_text(record)
                _junit_for(args[args.index("--junit") + 1], "untrusted")
                return 1, "launcher stopped\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 0 and result.cases is not None
    assert {case.name for case in result.cases} == {"fast", "slow"}
    assert "untrusted" not in {case.name for case in result.cases}
    assert not result.capacity and not result.uncertain
    assert _local_pytests(lane_processes) == []
    assert sorted(launcher_calls) == [("not slow", "test-request")] * 2 + [("slow", "test-request")] * 2
    assert "invalid pytest completion" in result.output


@pytest.fixture
def lane_processes_original(monkeypatch: pytest.MonkeyPatch) -> LaneProcesses:
    """Fake `_gate_base._run`: launchers and local pytests both write the lane's junit, unless not run."""
    calls = LaneProcesses()
    calls.lookups = []

    def fake(args: list[str], cwd: Path, **kw: Any) -> tuple[int, str]:
        if "-c" in args:
            calls.lookups.append({"args": args, "cwd": cwd, "env": kw.get("env") or {}})
            return calls.image_lookup
        calls.append({"args": args, "cwd": cwd, "env": kw.get("env") or {}})
        if "flyte_agent_factory._slow_lane" in args:
            junit = args[args.index("--junit") + 1]
            if calls.launcher_code == _SLOW_NOT_RUN:
                return _SLOW_NOT_RUN, calls.not_run_output
            code = calls.launcher_code
            Path(args[args.index("--result") + 1]).write_text(json.dumps({"completed": True, "code": code}))
        else:
            junit = next(a.split("=", 1)[1] for a in args if a.startswith("--junitxml="))
            code = 0
        _junit_for(junit, "slow" if "slow" in args else "fast")
        return code, "ok\n"

    monkeypatch.setattr(_gate_base, "_run", fake)
    # Inside a run, which the image lookup needs; a fresh cache, so each test sees its own lookup.
    monkeypatch.setenv("FLYTE_INTERNAL_EXECUTION_ID", "run-under-test")
    monkeypatch.setattr(_gate_tests, "_RUN_IMAGES", {})
    return calls


@pytest.mark.parametrize(
    "path",
    [
        "factory-improvement/checks.sh",
        "tests/conftest.py",
        "pyproject.toml",
        "pytest.ini",
        "src/flyte_agent_factory/_slow_lane.py",
        "src/flyte_agent_factory/__init__.py",
        "src/flyte_agent_factory/child.py",
        "sitecustomize.py",
        "tests/usercustomize.py",
        "pytest.py",
        "lib/py.py",
        "vendor/_pytest/python.py",
        "pytest/__init__.py",
        "site/evil.pth",
        "uv.lock",
    ],
)
def test_a_round_that_changes_the_test_harness_cannot_reuse_checks_results_original(tmp_path, path):
    """The session writes checks.sh and conftest.py, so a junit they left is evidence only when unchanged."""
    repo, base = _harness_repo(tmp_path)
    _project_commit(repo, path, "changed\n")
    assert _gates.changed_test_harness(repo, "p", base) == [path]


def test_a_lane_the_launcher_did_not_run_fails_without_running_here_and_says_why_original(
    tmp_path, lane_processes_original
):
    project = _child_lane_project(tmp_path)
    lane_processes_original.launcher_code = _SLOW_NOT_RUN

    run = _gate_tests._run_head_pytest(
        project, child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    # Exit 75 twice, with no record or capacity reason: nothing was sent, so this is not uncertain.
    assert run is not None and run.code == _SLOW_NOT_RUN and not run.uncertain and run.cases is None
    assert not run.capacity
    assert _local_pytests(lane_processes_original) == []
    assert _gate_tests.judge_shared_run(run, run.code, classify_uncertain=True) is _gate_base.Status.FAIL
    assert len(lane_processes_original) == 4
    assert all(
        call["env"]["AGENT_FACTORY_LANE_REQUEST_ID"] == "test-request" for call in lane_processes_original
    )
    assert "no spot capacity" in run.output and "not run here either" in run.output


def test_the_reason_is_the_launchers_own_line_not_the_controller_log_ahead_of_it_original(
    tmp_path, lane_processes_original
):
    project = _child_lane_project(tmp_path)
    lane_processes_original.launcher_code = _SLOW_NOT_RUN
    lane_processes_original.not_run_output = (
        "2026-11-07T03:47:54Z DEBUG flyte_controller_base::informer: processing\n"
        "slow lane: running locally, cannot attach to a Flyte run (no run context)\n"
        "slow lane: --no-local, so it was not run here (exit 75)\n"
    )

    run = _gate_tests._run_head_pytest(
        project, child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert run is not None and run.code == _SLOW_NOT_RUN and not run.uncertain and run.cases is None
    assert _local_pytests(lane_processes_original) == []
    reasons = [line for line in run.output.splitlines() if line.startswith("child lane not run")]
    assert (
        reasons
        == [
            "child lane not run (slow lane: running locally, cannot attach to a Flyte run (no run context)); "
            "not run here either"
        ]
        * 2
    )
    assert lane_processes_original.not_run_output in run.output


@pytest.mark.parametrize(
    ("code", "output"),
    [
        (1, "No module named flyte_agent_factory._slow_lane\n"),
        (1, "Traceback (most recent call last):\nModuleNotFoundError: No module named 'dependency'\n"),
        (1, "No module named pytest\n"),
        (127, "launcher not found\n"),
        (124, "command timed out after 1200 seconds\n"),
        (-9, "launcher killed\n"),
        (70, "launcher setup failed\n"),
        (0, "launcher exited without reporting\n"),
    ],
)
def test_launcher_infrastructure_failure_fails_the_lane_without_running_it_here_original(
    tmp_path, monkeypatch, lane_processes_original, code, output
):
    fake_run = _gate_base._run

    launcher_calls = []

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            launcher_calls.append((args[args.index("-m", 4) + 1], kw["env"]["AGENT_FACTORY_LANE_REQUEST_ID"]))
            return code, output
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    # Changed requirement (#209): with a run attached no lane runs on the session pod, whatever happened.
    assert result is not None and result.code == 70 and result.uncertain and result.cases is None
    assert not result.capacity
    assert _local_pytests(lane_processes_original) == []
    assert (
        _gate_tests.judge_shared_run(result, result.code, classify_uncertain=True)
        is _gate_base.Status.HARNESS_FAULT
    )
    assert sorted(launcher_calls) == [("not slow", "test-request")] * 2 + [("slow", "test-request")] * 2
    assert output.strip().splitlines()[-1] in result.output and "not run here either" in result.output


def test_a_failed_upload_fails_the_lane_without_running_it_here_original(
    tmp_path, monkeypatch, lane_processes_original
):
    fake_run = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            return 74, "slow lane: upload failed: connection reset\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.cases is None and not result.capacity
    assert _local_pytests(lane_processes_original) == []
    assert "(exit 74: slow lane: upload failed: connection reset" in result.output
    assert result.output.count("; not run here either") == 2


def test_a_launcher_that_exits_1_without_a_completion_file_fails_the_lane_without_running_it_here_original(
    tmp_path, monkeypatch, lane_processes_original
):
    fake_run = _gate_base._run

    launcher_calls = []

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            launcher_calls.append((args[args.index("-m", 4) + 1], kw["env"]["AGENT_FACTORY_LANE_REQUEST_ID"]))
            return 1, "launcher failed\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and result.cases is None
    assert not result.capacity
    assert _local_pytests(lane_processes_original) == []
    assert (
        _gate_tests.judge_shared_run(result, result.code, classify_uncertain=True)
        is _gate_base.Status.HARNESS_FAULT
    )
    assert sorted(launcher_calls) == [("not slow", "test-request")] * 2 + [("slow", "test-request")] * 2
    assert "missing pytest completion" in result.output and "not run here either" in result.output


@pytest.mark.parametrize("report", ["", "<broken", "<testsuites/>"])
def test_launcher_without_pytest_evidence_fails_the_lane_without_running_it_here_original(
    tmp_path, monkeypatch, lane_processes_original, report
):
    fake_run = _gate_base._run

    launcher_calls = []

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            launcher_calls.append((args[args.index("-m", 4) + 1], kw["env"]["AGENT_FACTORY_LANE_REQUEST_ID"]))
            Path(args[args.index("--junit") + 1]).write_text(report)
            return 1, "launcher failed before pytest\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and result.cases is None
    assert not result.capacity
    assert _local_pytests(lane_processes_original) == []
    assert (
        _gate_tests.judge_shared_run(result, result.code, classify_uncertain=True)
        is _gate_base.Status.HARNESS_FAULT
    )
    assert sorted(launcher_calls) == [("not slow", "test-request")] * 2 + [("slow", "test-request")] * 2
    assert "launcher failed before pytest" in result.output and "not run here either" in result.output


@pytest.mark.parametrize(
    "record",
    [
        "",
        "{",
        "[]",
        "null",
        "{}",
        '{"completed": false, "code": 1}',
        '{"completed": true}',
        '{"completed": true, "code": true}',
        '{"completed": true, "code": "1"}',
        '{"completed": true, "code": 70}',
        '{"completed": 1, "code": 1}',
        '{"completed": true, "code": -1}',
    ],
)
def test_invalid_child_completion_fails_the_lane_even_with_junit_original(
    tmp_path, monkeypatch, lane_processes_original, record
):
    fake_run = _gate_base._run

    launcher_calls = []

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            launcher_calls.append((args[args.index("-m", 4) + 1], kw["env"]["AGENT_FACTORY_LANE_REQUEST_ID"]))
            Path(args[args.index("--result") + 1]).write_text(record)
            _junit_for(args[args.index("--junit") + 1], "untrusted")
            return 1, "launcher stopped\n"
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.code == 70 and result.uncertain and result.cases is None
    assert not result.capacity
    assert _local_pytests(lane_processes_original) == []
    assert (
        _gate_tests.judge_shared_run(result, result.code, classify_uncertain=True)
        is _gate_base.Status.HARNESS_FAULT
    )
    # One bounded remote relaunch per lane, then an infrastructure outcome: never a pass or a local run.
    assert sorted(launcher_calls) == [("not slow", "test-request")] * 2 + [("slow", "test-request")] * 2
    assert "invalid pytest completion" in result.output and "not run here either" in result.output


def test_exit_69_without_a_reason_file_is_still_no_capacity(tmp_path, monkeypatch, lane_processes):
    fake = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            return _LANE_NO_CAPACITY, ""
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(_child_lane_project(tmp_path), child_lanes=True)

    assert result is not None and "exited 69" in result.capacity and _local_pytests(lane_processes) == []


def test_a_reason_file_without_a_result_is_no_capacity_whatever_the_exit(
    tmp_path, monkeypatch, lane_processes
):
    fake = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            Path(args[args.index("--junit") + 1] + ".capacity").write_text("no capacity: none\n")
            return 1, "killed\n"
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(_child_lane_project(tmp_path), child_lanes=True)

    assert result is not None and "no capacity: none" in result.capacity
    assert _local_pytests(lane_processes) == []


async def test_checks_sh_gets_the_lane_budget_and_the_xdist_worker_count_original(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    monkeypatch.setattr(_gate_base, "read_cpu_allowance", lambda: 4)
    checks = tmp_path / _session_config._checks_rel(_session_config._project_name)
    checks.parent.mkdir(parents=True, exist_ok=True)
    seen = tmp_path / "seen.txt"
    checks.write_text(f'echo "$AGENT_FACTORY_LANE_BUDGET_S $PYTEST_XDIST_AUTO_NUM_WORKERS" > {seen}')
    junit = tmp_path / "junit"
    junit.mkdir()

    await _supervise_support._run_declared_checks(
        tmp_path, _timeline._Timeline(), junit, request_id="test-request"
    )

    assert seen.read_text() == f"{_supervise_support._CHECKS_TIMEOUT_S - 120} 4\n"


def test_a_capacity_reason_names_its_lane_and_says_no_capacity_once_original(
    tmp_path, monkeypatch, lane_processes_original
):
    fake = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args and "not slow" in args:
            Path(args[args.index("--junit") + 1] + ".capacity").write_text("no capacity: 1 of 1 shards\n")
            return 69, ""
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and result.capacity == "fast lane: no capacity: 1 of 1 shards"
    assert _capacity.explain(result.capacity).count("no capacity") == 1


def test_the_reason_a_lane_ran_here_is_not_the_launchers_plan_original(
    tmp_path, monkeypatch, lane_processes_original
):
    fake = _gate_base._run

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            return 74, (
                "slow lane: 12 test files, about 300s, in 2 shards of 2 CPUs (budget 1100s)\n"
                "slow lane: the tree could not be uploaded (timeout)\n"
            )
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert result is not None and "exit 74: slow lane: the tree could not be uploaded" in result.output


@pytest.fixture
def no_capacity_lanes_original(
    monkeypatch: pytest.MonkeyPatch, lane_processes_original: LaneProcesses
) -> LaneProcesses:
    """Launchers exit 69 with a `.capacity` reason and no result; `lane_processes.full` names the lanes."""
    lane_processes_original.full = {"not slow", "slow"}
    fake = _gate_base._run

    def run(args: list[str], cwd: Path, **kw: Any) -> tuple[int, str]:
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1] if "-m" in args[4:] else "slow"
            if lane in lane_processes_original.full:
                lane_processes_original.append({"args": args, "cwd": cwd, "env": kw.get("env") or {}})
                junit = args[args.index("--junit") + 1]
                Path(junit + ".capacity").write_text(_CAPACITY_REASON + "\n")
                return _LANE_NO_CAPACITY, "slow lane: gave up\n"
        return fake(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    return lane_processes_original


def test_a_lane_without_capacity_is_not_run_here_original(tmp_path, no_capacity_lanes_original):
    run = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert run is not None and _local_pytests(no_capacity_lanes_original) == []
    assert len(no_capacity_lanes_original) == 2
    assert _CAPACITY_REASON in run.capacity and run.cases is None and run.code == 0
    assert "ran here" not in run.output and "not a failure of the project's change" in run.output


def test_only_the_lane_without_capacity_is_missing_from_the_run_original(
    tmp_path, no_capacity_lanes_original
):
    no_capacity_lanes_original.full = {"slow"}

    run = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert run is not None and _local_pytests(no_capacity_lanes_original) == []
    assert _CAPACITY_REASON in run.capacity and run.code == 0


def test_a_real_failure_in_the_other_lane_is_still_a_failure_original(tmp_path, no_capacity_lanes_original):
    no_capacity_lanes_original.full = {"slow"}
    no_capacity_lanes_original.launcher_code = 1

    run = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )

    assert run is not None and run.code == 1 and run.capacity
    assert _gate_tests.judge_shared_run(run, run.code) is _gate_base.Status.FAIL


def test_gate_binds_launcher_completions_to_request_and_head(tmp_path, lane_processes, monkeypatch):
    project = _child_lane_project(tmp_path)
    calls = []

    def fake(args, cwd, **kw):
        if "-c" in args:
            return lane_processes.image_lookup
        env = kw["env"]
        calls.append(env)
        junit = args[args.index("--junit") + 1]
        _junit_for(junit, "case")
        result = Path(args[args.index("--result") + 1])
        result.write_text(json.dumps({"completed": True, "code": 0, "request_id": "other"}))
        return 0, "ok"

    monkeypatch.setattr(_gate_base, "_run", fake)
    work = _gate_tests.GateWork(request_id="request-1", head_sha="a" * 40)
    result = _gate_tests._run_head_pytest(project, child_lanes=True, work=work)
    assert result is not None and result.uncertain
    assert all(env["AGENT_FACTORY_LANE_REQUEST_ID"] == "request-1" for env in calls)
    assert all(env["AGENT_FACTORY_LANE_HEAD"] == "a" * 40 for env in calls)


def test_gate_accepts_completion_for_its_request_and_head(tmp_path, lane_processes, monkeypatch):
    project = _child_lane_project(tmp_path)

    def fake(args, cwd, **kw):
        if "-c" in args:
            return lane_processes.image_lookup
        env = kw["env"]
        _junit_for(args[args.index("--junit") + 1], "case")
        Path(args[args.index("--result") + 1]).write_text(
            json.dumps(
                {
                    "completed": True,
                    "code": 0,
                    "request_id": env["AGENT_FACTORY_LANE_REQUEST_ID"],
                    "head": env["AGENT_FACTORY_LANE_HEAD"],
                }
            )
        )
        return 0, "ok"

    monkeypatch.setattr(_gate_base, "_run", fake)
    work = _gate_tests.GateWork(request_id="request-1", head_sha="a" * 40)
    result = _gate_tests._run_head_pytest(project, child_lanes=True, work=work)
    assert result is not None and result.code == 0 and not result.uncertain


def test_durable_launcher_state_and_configuration_modules_are_test_harness():
    imported = _modules_imported_by(
        "-c", "from flyte_agent_factory import _lane_launcher, _profile, _state_bucket, _state_volume"
    )
    for module in sorted(imported - {"flyte_agent_factory"}):
        path = Path("src", *module.split(".")).with_suffix(".py")
        assert _gates._TEST_HARNESS.search(path.as_posix()), path


def test_gate_reuses_request_after_restart_and_rejects_missing_identity(
    tmp_path, lane_processes, monkeypatch
):
    project = _child_lane_project(tmp_path)
    calls = []

    def fake(args, cwd, **kw):
        if "-c" in args:
            return lane_processes.image_lookup
        calls.append(kw["env"]["AGENT_FACTORY_LANE_REQUEST_ID"])
        _junit_for(args[args.index("--junit") + 1], "case")
        Path(args[args.index("--result") + 1]).write_text(json.dumps({"completed": True, "code": 0}))
        return 0, "ok"

    monkeypatch.setattr(_gate_base, "_run", fake)
    for request_id in ("first", "first", "second"):
        _gate_tests._run_head_pytest(
            project, child_lanes=True, work=_gate_tests.GateWork(request_id=request_id)
        )
    assert calls[:2] == calls[2:4] == ["first", "first"]
    assert calls[4:] == ["second", "second"]
    monkeypatch.delenv("AGENT_FACTORY_LANE_REQUEST_ID")
    with pytest.raises(ValueError, match="request identity"):
        _gate_tests._run_head_pytest(project, child_lanes=True)
    assert len(calls) == 6


def test_launcher_start_failure_retries_remote_without_local_fallback(tmp_path, monkeypatch, lane_processes):
    """A transient process start failure retries each remote lane with the same request."""
    monkeypatch.setenv(_gate_tests.RUN_HERE_ENV, "1")
    fake_run = _gate_base._run
    calls: dict[str, list[str]] = {"slow": [], "not slow": []}

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            lane = args[args.index("-m", 4) + 1]
            calls[lane].append(kw["env"]["AGENT_FACTORY_LANE_REQUEST_ID"])
            if len(calls[lane]) == 1:
                raise _gate_base.StartFailure("transient start failure")
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )
    assert result is not None and result.code == 0 and result.cases is not None
    assert calls == {"slow": ["test-request", "test-request"], "not slow": ["test-request", "test-request"]}
    assert _local_pytests(lane_processes) == []


def test_launcher_start_failure_retry_is_bounded(tmp_path, monkeypatch, lane_processes):
    # Not opted in: a launcher that cannot start fails its lane closed, after one retry each.
    monkeypatch.delenv(_gate_tests.RUN_HERE_ENV, raising=False)
    fake_run = _gate_base._run
    calls: list[str] = []

    def run(args, cwd, **kw):
        if "flyte_agent_factory._slow_lane" in args:
            calls.append(kw["env"]["AGENT_FACTORY_LANE_REQUEST_ID"])
            raise _gate_base.StartFailure("cannot start")
        return fake_run(args, cwd, **kw)

    monkeypatch.setattr(_gate_base, "_run", run)
    result = _gate_tests._run_head_pytest(
        _child_lane_project(tmp_path), child_lanes=True, work=_gate_tests.GateWork(request_id="test-request")
    )
    assert result is not None and result.code == 127 and result.cases is None and not result.uncertain
    assert calls == ["test-request"] * 4
    assert _local_pytests(lane_processes) == []
    assert "cannot start" in result.output
