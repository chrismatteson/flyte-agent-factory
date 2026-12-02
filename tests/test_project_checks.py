"""The workspace entry point must run both test lanes."""

import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("child", [False, True])
@pytest.mark.parametrize("failure", ["", "fast", "slow"])
def test_project_checks_runs_both_lanes(tmp_path, child, failure):
    project = Path(__file__).resolve().parents[1]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$*" == *"python -m pytest"* ]]; then\n'
        '  lane=slow; [[ "$*" != *"not slow"* ]] || lane=fast\n'
        '  printf "%s\\n" "$@" > "$CHECK_LOG/$lane"\n'
        '  [[ "$FAIL_LANE" != "$lane" ]]\n'
        "fi\n"
    )
    uv.chmod(0o755)
    launcher = bin_dir / "launcher"
    launcher.write_text(
        "#!/usr/bin/env bash\n"
        'lane=slow; [[ "$*" != *"not slow"* ]] || lane=fast\n'
        'printf "%s\\n" "$@" > "$CHECK_LOG/$lane"\n'
        '[[ "$FAIL_LANE" != "$lane" ]]\n'
    )
    launcher.chmod(0o755)
    drop = {
        "AGENT_FACTORY_RUN_SLOW",
        "AGENT_FACTORY_SLOW_LANE",
        "AGENT_FACTORY_SLOW_LANE_HERE",
        "AGENT_FACTORY_TEST_LANE",
        "AGENT_FACTORY_PYTEST_JUNIT_DIR",
        "FLYTE_INTERNAL_EXECUTION_ID",
    }
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(PATH=f"{bin_dir}{os.pathsep}{env['PATH']}", CHECK_LOG=str(tmp_path), FAIL_LANE=failure)
    if child:
        env.update(AGENT_FACTORY_SLOW_LANE="child", AGENT_FACTORY_TEST_LANE=str(launcher))

    result = subprocess.run(
        ["bash", str(project / "checks.sh"), "-k", "some expression"],
        cwd=project.parent.parent,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == (1 if failure else 0), result.stdout + result.stderr
    for lane in ("fast", "slow"):
        args = (tmp_path / lane).read_text().splitlines()
        assert args[-2:] == ["-k", "some expression"]
        if child:
            assert ("--on-demand" in args) == (lane == "fast")
        else:
            assert args[args.index("-m", args.index("pytest")) + 1] == (
                "not slow" if lane == "fast" else "slow"
            )
