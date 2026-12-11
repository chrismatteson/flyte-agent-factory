"""Coverage reporting for changed target files."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any


def _is_test_file(relative: str) -> bool:
    """Whether a project-relative path is a test module: coverage configs commonly omit those."""
    path = PurePosixPath(relative)
    return (
        path.name == "conftest.py"
        or path.name.startswith("test_")
        or path.name.endswith("_test.py")
        or bool({"test", "tests"} & set(path.parts[:-1]))
    )


def uncovered_changed_lines(report: dict[str, Any], checkout: Path, changed: dict[str, set[int]]) -> set[str]:
    """`path:line` of changed lines coverage.py's JSON report says did not run or left a branch untaken.

    A changed Python file that is not a test and is not in the report at all was never imported, so
    nothing ran in it: all its changed lines are uncovered.
    """
    uncovered: set[str] = set()
    # A file outside the checkout (imported from a PYTHONPATH directory or site-packages) is not the change.
    files = {
        str(path.relative_to(checkout) if path.is_absolute() else path): data
        for name, data in report.get("files", {}).items()
        if not (path := Path(name)).is_absolute() or path.is_relative_to(checkout)
    }
    reported = set(files)
    for relative, lines in changed.items():
        if relative.endswith(".py") and relative not in reported and not _is_test_file(relative):
            uncovered.update(f"{relative}:{n}" for n in lines)
    for relative, data in files.items():
        lines = changed.get(relative, set())
        missing = set(data.get("missing_lines", []))
        uncovered.update(f"{relative}:{n}" for n in missing & lines)
        # A branch into a line that never ran is already reported as that line.
        uncovered.update(
            f"{relative}:{src}"
            for src, dest in data.get("missing_branches", [])
            if src in lines and dest not in missing
        )
    return uncovered
