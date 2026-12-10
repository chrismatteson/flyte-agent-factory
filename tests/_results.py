"""The sub-agent call boundary in tests: its slot directory, and reading its result.

A result is a staging directory holding `agent-factory-workspace.tar` (unionai-oss#150), so a test that
wants the work tree unpacks it rather than reading the upload's own files.
"""

from __future__ import annotations

import tarfile
import tempfile
from pathlib import Path
from typing import Any

from flyte_agent_factory import _workspace_archive


def pin_slot(monkeypatch: Any, slot: Path) -> None:
    """Pin the sub-agent's scratch directory to `slot`, leaving every other temporary directory real.

    `_subagent_workspace` is the one caller that must land on `slot`. Pinning `mkdtemp` outright would
    also catch `_workspace_archive.upload`, which stages the result's tar in a directory of its own.
    """
    real_mkdtemp = tempfile.mkdtemp

    def mkdtemp(suffix: Any = None, prefix: Any = None, dir: Any = None) -> str:
        if prefix == "subagent-":
            slot.mkdir(parents=True, exist_ok=True)  # as `mkdtemp` leaves it
            return str(slot)
        # str(): `mkdtemp` is overloaded on its argument types, so with `Any` ones it returns `Any`.
        return str(real_mkdtemp(suffix, prefix, dir))

    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp)


def collected_result(output: Any, dest: Path) -> Path:
    """Unpack the work tree of a returned result whose staging directory is `output.path`."""
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(Path(output.path) / _workspace_archive.WORKSPACE_ARCHIVE) as archive:
        # "tar", as `_workspace_archive.download`: a workspace .venv links to the interpreter by
        # absolute path, which the "data" filter refuses.
        archive.extractall(dest, filter="tar")
    return dest
