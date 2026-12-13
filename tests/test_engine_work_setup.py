"""Shared preparation for delegated engine sessions."""

import subprocess

from flyte_agent_factory import _session_config, _subagent_run


def test_delegated_work_preparation_replaces_stale_brief(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    brief = tmp_path / _session_config._BRIEF_FILE
    brief.parent.mkdir(parents=True)
    brief.write_text("old brief\n")

    _subagent_run._prepare_work(tmp_path, "  new brief  ")

    assert brief.read_text() == "new brief\n"
    assert ".claude-flyte" in (tmp_path / ".git" / "info" / "exclude").read_text()
