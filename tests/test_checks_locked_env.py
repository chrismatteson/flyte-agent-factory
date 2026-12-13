"""The check scripts run every `uv run` (pytest, ruff, mypy, the skill zips) in the locked environment.

`uv run` already ignores an ambient `VIRTUAL_ENV` and syncs the project's `.venv`; without `--locked` it
silently re-resolves a stale `uv.lock` and installs whatever that resolution picks. With `--locked` a stale
lock fails the check instead, so mypy and the rest run exactly the locked versions. (`UV_PYTHON` still picks
the interpreter either way.)
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = [ROOT / "factory-improvement" / "checks.sh", ROOT / "checks.sh"]
_UV_RUN = re.compile(r"\buv run\b(?P<rest>.*)")


def _uv_runs(script: Path) -> list[str]:
    lines = [line for line in script.read_text().splitlines() if not line.lstrip().startswith("#")]
    return [m.group("rest") for line in lines if (m := _UV_RUN.search(line))]


# Root checks.sh is a harness file that a delivery leaves out (`_delivery.HARNESS_NAMES`); there only the
# full-suite script is checked.
@pytest.mark.parametrize(
    "script", [s for s in SCRIPTS if s.is_file()], ids=lambda p: p.relative_to(ROOT).as_posix()
)
def test_every_uv_run_is_locked(script):
    for rest in _uv_runs(script):
        assert rest.split()[:1] == ["--locked"], f"{script.relative_to(ROOT).as_posix()}: uv run{rest}"


def test_mypy_runs_in_the_locked_environment():
    runs = _uv_runs(ROOT / "factory-improvement" / "checks.sh")
    assert any(rest.split()[:2] == ["--locked", "mypy"] for rest in runs), runs


def test_the_lane_pytest_runs_are_locked():
    """Both pytest runs #175 starts through `run_lane_command env PYTHONPATH=src uv run ...` are locked."""
    script = ROOT / "factory-improvement" / "checks.sh"
    lane_runs = [line for line in script.read_text().splitlines() if "run_lane_command env" in line]
    assert len(lane_runs) == 2, lane_runs
    for line in lane_runs:
        assert "run_lane_command env PYTHONPATH=src uv run --locked python -m pytest " in line, line
