r"""Run `ops/lane_evidence.py` as the phase-2 live suites did, keeping the checks log and junit.

    AGENT_FACTORY_LANE_CONCURRENCY=4 python3 -I evidence/run_lane_evidence.py \
        <path to ops/lane_evidence.py> <keep dir> checks-2cpu --commit <sha> --out <keep dir>

The upstream ops tool predates two things the engine now needs, and this wrapper supplies them:

- the durable request id `_run_declared_checks` requires for child lanes (`request_id=evidence-<hex>`);
- this project's name and the workspace layout, as the supervisor sets them, so the checks limit is scaled
  for this project rather than for the clone root.

It also copies the checks log, the junit files and the lane pipes into `<keep dir>`, because the tool deletes
its scratch clone.
"""

from __future__ import annotations

import functools
import importlib
import importlib.util
import secrets
import shutil
import sys
from pathlib import Path
from typing import Any

PROJECT = "lane-image-digest"


def _load(path: str) -> Any:
    spec = importlib.util.spec_from_file_location("lane_evidence", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _keep(ss: Any, clone: Path, scratch: Path, keep: Path) -> None:
    keep.mkdir(parents=True, exist_ok=True)
    log = clone / ss._checks_log_rel("")
    if log.exists():
        shutil.copy(log, keep / "checks.log")
    junit = scratch / "junit"
    if junit.exists():
        shutil.copytree(junit, keep / "junit", dirs_exist_ok=True)
    for pipe in clone.rglob("*.pipe"):
        shutil.copy(pipe, keep / pipe.name)


def main() -> int:
    """Wrap the tool's `_run_checks` and run its `main` with the remaining arguments."""
    tool, keep = _load(sys.argv[1]), Path(sys.argv[2])
    request_id = "evidence-" + secrets.token_hex(8)
    print("request id:", request_id, flush=True)
    original = tool._run_checks

    def run_checks(clone: Path, project: Path, scratch: Path) -> Any:
        ss: Any = importlib.import_module("flyte_agent_factory._supervise_support")
        sc: Any = importlib.import_module("flyte_agent_factory._session_config")
        sc._project_name = PROJECT
        sc._layout = lambda: "workspace"
        ss._run_declared_checks = functools.partial(ss._run_declared_checks, request_id=request_id)
        try:
            return original(clone, project, scratch)
        finally:
            _keep(ss, clone, scratch, keep)

    tool._run_checks = run_checks
    return int(tool.main(sys.argv[3:]) or 0)


if __name__ == "__main__":
    sys.exit(main())
