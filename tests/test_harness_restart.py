"""The harness re-seeding `DESIGN.md` after a pod restart is never reported as uncommitted work."""

import asyncio
import hashlib
import os
import subprocess

import pytest

from flyte_agent_factory import _design_seed, _gate_base, _gates, _session_config, _session_setup, _timeline

SEED = _design_seed.SEED
OLD_SEED = "# Design guidance\n\nAn older harness version's seed text.\n"


@pytest.fixture
def repo(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, env=env, capture_output=True, text=True, check=True
        ).stdout.strip()

    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "test")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/lib.py").write_text("x = 1\n")
    git("add", ".")
    git("commit", "-m", "base")
    _gates.capture_base(tmp_path, "proj")
    git("config", "user.email", "proj@agent-factory.localhost")
    return tmp_path, (tmp_path / ".claude-flyte/proj/base-commit").read_text(), git


def _scope(workspace, base):
    rows = {}
    _gates._judge_project(
        workspace,
        "proj",
        base,
        "May edit: src",
        "",
        "DONE",
        [],
        lambda r, c, o: rows.update({r: (c, o)}),
        "root",
    )
    return rows["scope"]


def _uncommitted(workspace):
    return _gates._uncommitted(workspace, "proj", "root")


def test_untracked_seeded_design_is_not_reported_or_judged(repo):
    workspace, base, git = repo
    (workspace / "DESIGN.md").write_text(SEED)
    assert _uncommitted(workspace) == []
    (workspace / "src/lib.py").write_text("x = 2\n")
    git("add", ".")
    git("commit", "-m", "work")
    status, output = _scope(workspace, base)
    assert status is _gate_base.Status.PASS, output


def test_committing_the_seed_anyway_does_not_fail_scope(repo):
    workspace, base, git = repo
    (workspace / "DESIGN.md").write_text(SEED)
    (workspace / "src/lib.py").write_text("x = 2\n")
    git("add", "-A")
    git("commit", "-m", "work")
    status, output = _scope(workspace, base)
    assert status is _gate_base.Status.PASS, output


def test_untracked_edited_design_is_reported(repo):
    workspace, _, _ = repo
    (workspace / "DESIGN.md").write_text(SEED + "\nMy own rule.\n")
    assert _uncommitted(workspace) == ["DESIGN.md"]


def test_tracked_design_with_edits_is_reported(repo):
    workspace, _, git = repo
    (workspace / "DESIGN.md").write_text("# Mine\n")
    git("add", "DESIGN.md")
    git("commit", "-m", "design")
    (workspace / "DESIGN.md").write_text(SEED)  # even byte-identical to the seed: it is tracked
    assert _uncommitted(workspace) == ["DESIGN.md"]


def test_old_seed_recorded_by_hash_is_not_reported(repo):
    workspace, _, _ = repo
    (workspace / "DESIGN.md").write_text(OLD_SEED)
    assert _uncommitted(workspace) == ["DESIGN.md"]  # unknown text is the project's
    hashes = workspace / _design_seed.HASHES_FILE
    hashes.parent.mkdir(parents=True, exist_ok=True)
    hashes.write_text(hashlib.sha256(OLD_SEED.encode()).hexdigest() + "\n")
    assert _uncommitted(workspace) == []


def test_a_seed_from_before_hashes_were_recorded_is_not_reported(repo, monkeypatch):
    # Seeded 2026-10-13..11-04 by a harness that kept no hashes file; a restart never re-seeds it.
    workspace, _, _ = repo
    monkeypatch.setattr(
        _design_seed, "EARLIER_SEEDS", frozenset({hashlib.sha256(OLD_SEED.encode()).hexdigest()})
    )
    (workspace / "DESIGN.md").write_text(OLD_SEED)
    assert not (workspace / _design_seed.HASHES_FILE).exists()
    assert _uncommitted(workspace) == []
    (workspace / "DESIGN.md").write_text(OLD_SEED + "mine\n")
    assert _uncommitted(workspace) == ["DESIGN.md"]


def test_seeding_records_the_hash_once_and_keeps_older_ones(tmp_path):
    hashes = tmp_path / _design_seed.HASHES_FILE
    hashes.parent.mkdir(parents=True)
    hashes.write_text("abc\n")
    for _ in range(2):
        (tmp_path / "DESIGN.md").write_text(SEED)
        _session_setup._seed_team(tmp_path)
    assert hashes.read_text().split() == ["abc", hashlib.sha256(SEED.encode()).hexdigest()]


def test_an_edited_design_is_not_recorded(tmp_path):
    (tmp_path / "DESIGN.md").write_text(SEED + "mine\n")
    _session_setup._seed_team(tmp_path)
    assert not (tmp_path / _design_seed.HASHES_FILE).exists()


def _prepare(monkeypatch, workspace, resuming):
    monkeypatch.setattr(_session_config, "WORKSPACE", workspace)
    asyncio.run(
        _session_setup._prepare_workspace(
            brief="Do the work", repo="", branch="", resuming=resuming, timeline=_timeline._Timeline()
        )
    )


def test_restart_then_done_reports_no_harness_file(repo, monkeypatch):
    workspace, base, git = repo
    _prepare(monkeypatch, workspace, resuming=False)
    (workspace / "src/lib.py").write_text("x = 2\n")
    git("add", "src")
    git("commit", "-m", "work")
    assert _uncommitted(workspace) == []

    (workspace / "DESIGN.md").unlink()  # the pod restarted from a checkpoint without it
    _prepare(monkeypatch, workspace, resuming=True)

    assert (workspace / "DESIGN.md").read_text() == SEED
    assert _uncommitted(workspace) == []
    status, output = _scope(workspace, base)
    assert status is _gate_base.Status.PASS, output
    _, porcelain = _gate_base._run(["git", "status", "--porcelain", "--untracked-files=no"], workspace)
    assert porcelain == ""


def test_restart_never_overwrites_a_tracked_design(repo, monkeypatch):
    workspace, _, git = repo
    (workspace / "DESIGN.md").write_text("# Project's own\n")
    git("add", "DESIGN.md")
    git("commit", "-m", "design")
    _prepare(monkeypatch, workspace, resuming=True)
    assert (workspace / "DESIGN.md").read_text() == "# Project's own\n"
    assert _uncommitted(workspace) == []


def test_old_default_seed_migrates_on_restart_only_when_untracked(repo):
    workspace, _, git = repo
    old = SEED.replace(
        "how to get a new one on this cluster is in CLAUDE.md.",
        "use `flyte.sandbox.create(packages=[...])` when you genuinely need a\n  new one built.",
    ).replace(
        "follow CLAUDE.md's guidance for this cluster: retry\n"
        "  if a fallback is declared, otherwise ask the owner. A job with no queue bound\n"
        "  waits forever and that is not a failure.",
        "fall back -- spot first, then on-demand with the\n"
        "  timeout cleared. A job with no queue bound waits forever and that is not a\n  failure.",
    )
    assert (
        hashlib.sha256(old.encode()).hexdigest()
        == "10ac08d7bd3afa40982f2f8d08caf5d86ff9dd5320422d954b7f0e8d8d7dab20"
    )
    design = workspace / "DESIGN.md"
    design.write_text(old)
    _session_setup._seed_team(workspace)
    assert design.read_text() == SEED
    _session_setup._seed_team(workspace)
    assert design.read_text() == SEED
    design.write_text(old + "edit\n")
    _session_setup._seed_team(workspace)
    assert design.read_text() == old + "edit\n"
    design.write_text(old)
    git("add", "DESIGN.md")
    _session_setup._seed_team(workspace)
    assert design.read_text() == old


def test_previous_default_seed_migrates_on_restart_when_untracked(repo):
    workspace, _, _ = repo
    old = SEED.replace(
        "follow CLAUDE.md's guidance for this cluster: retry\n"
        "  if a fallback is declared, otherwise ask the owner. A job with no queue bound\n"
        "  waits forever and that is not a failure.",
        "fall back as CLAUDE.md's pattern for this\n"
        "  cluster says. A job with no queue bound waits forever and that is not a\n  failure.",
    )
    assert hashlib.sha256(old.encode()).hexdigest() == (
        "1d6e7a211274f6a51ff1a2c3ab112b25f99d5031fd4fb38b5f5b27b11639ecaa"
    )
    design = workspace / "DESIGN.md"
    design.write_text(old)
    _session_setup._seed_team(workspace)
    assert design.read_text() == SEED


def _previous_seed():
    return SEED.replace(
        "follow CLAUDE.md's guidance for this cluster: retry\n"
        "  if a fallback is declared, otherwise ask the owner. A job with no queue bound\n"
        "  waits forever and that is not a failure.",
        "fall back as CLAUDE.md's pattern for this\n"
        "  cluster says. A job with no queue bound waits forever and that is not a\n  failure.",
    )


@pytest.mark.parametrize("dangling", [False, True])
def test_seed_preserves_design_symlink(repo, dangling):
    workspace, _, _ = repo
    target = workspace / "target"
    if not dangling:
        target.write_text(_previous_seed())
    design = workspace / "DESIGN.md"
    design.symlink_to(target)
    _session_setup._seed_team(workspace)
    assert design.is_symlink()
    assert not target.exists() if dangling else target.read_text() == _previous_seed()


def test_seed_preserves_head_design_staged_for_removal(repo):
    workspace, _, git = repo
    design = workspace / "DESIGN.md"
    design.write_text(_previous_seed())
    git("add", "DESIGN.md")
    git("commit", "-m", "design")
    git("rm", "--cached", "DESIGN.md")
    _session_setup._seed_team(workspace)
    assert design.read_text() == _previous_seed()


def test_seed_migrates_unchanged_default_without_git(tmp_path):
    design = tmp_path / "DESIGN.md"
    design.write_text(_previous_seed())
    _session_setup._seed_team(tmp_path)
    assert design.read_text() == SEED
    _session_setup._seed_team(tmp_path)
    assert design.read_text() == SEED
    design.write_text(_previous_seed() + "edit\n")
    _session_setup._seed_team(tmp_path)
    assert design.read_text() == _previous_seed() + "edit\n"


@pytest.mark.parametrize("failure", [OSError("git missing"), subprocess.TimeoutExpired("git", 10)])
def test_seed_preserves_default_on_git_failure(repo, monkeypatch, failure):
    workspace, _, _ = repo
    design = workspace / "DESIGN.md"
    design.write_text(_previous_seed())

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(subprocess, "run", fail)
    _session_setup._seed_team(workspace)
    assert design.read_text() == _previous_seed()


@pytest.mark.parametrize("ownership", ["index", "head", "staged_deletion"])
def test_missing_owned_design_is_not_reseeded(repo, ownership):
    workspace, _, git = repo
    design = workspace / "DESIGN.md"
    design.write_text("Project guidance\n")
    git("add", "DESIGN.md")
    if ownership != "index":
        git("commit", "-m", "own design")
    if ownership == "staged_deletion":
        git("rm", "DESIGN.md")
    else:
        design.unlink()
    _session_setup._seed_team(workspace)
    assert not design.exists()


@pytest.mark.parametrize("link_parent", [False, True])
def test_record_does_not_follow_hash_symlinks(tmp_path, link_parent):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "design-seed.sha256"
    target.write_text("original\n")
    harness = workspace / ".claude-flyte"
    if link_parent:
        harness.symlink_to(outside, target_is_directory=True)
    else:
        harness.mkdir()
        (harness / "design-seed.sha256").symlink_to(target)
    _design_seed.record(workspace)
    assert target.read_text() == "original\n"


def test_unchanged_default_migrates_in_unborn_repository(tmp_path):
    subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True, check=True, timeout=10)
    design = tmp_path / "DESIGN.md"
    design.write_text(_previous_seed())
    _session_setup._seed_team(tmp_path)
    assert design.read_text() == SEED


def test_unborn_repository_preserves_default_on_ambiguous_head_error(tmp_path, monkeypatch):
    subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True, check=True, timeout=10)
    design = tmp_path / "DESIGN.md"
    design.write_text(_previous_seed())
    run = subprocess.run

    def fail_tree(args, **kwargs):
        if args[1] == "ls-tree":
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: I/O error\n")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_tree)
    _session_setup._seed_team(tmp_path)
    assert design.read_text() == _previous_seed()


def test_record_does_not_modify_a_hard_link(tmp_path):
    target = tmp_path / "target"
    target.write_text("existing guidance\n")
    hashes = tmp_path / _design_seed.HASHES_FILE
    hashes.parent.mkdir()
    os.link(target, hashes)
    _design_seed.record(tmp_path)
    assert target.read_text() == "existing guidance\n"
    assert hashes.read_text() == "existing guidance\n"


@pytest.mark.parametrize("link_directory", [False, True])
def test_hash_symlinks_cannot_classify_user_guidance(tmp_path, link_directory):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "design-seed.sha256").write_text(hashlib.sha256(OLD_SEED.encode()).hexdigest())
    harness = tmp_path / ".claude-flyte"
    if link_directory:
        harness.symlink_to(outside, target_is_directory=True)
    else:
        harness.mkdir()
        (harness / "design-seed.sha256").symlink_to(outside / "design-seed.sha256")
    assert not _design_seed.is_untouched_seed(tmp_path, "DESIGN.md", OLD_SEED.encode(), None)


def test_invalid_utf8_hashes_fail_closed(tmp_path):
    hashes = tmp_path / _design_seed.HASHES_FILE
    hashes.parent.mkdir()
    hashes.write_bytes(b"\xff")
    assert not _design_seed.is_untouched_seed(tmp_path, "DESIGN.md", OLD_SEED.encode(), None)


def test_recorded_seed_in_search_only_harness_directory(tmp_path):
    assert hasattr(os, "O_PATH")
    hashes = tmp_path / _design_seed.HASHES_FILE
    hashes.parent.mkdir()
    hashes.write_text(hashlib.sha256(OLD_SEED.encode()).hexdigest())
    hashes.parent.chmod(0o111)
    try:
        assert not os.access(hashes.parent, os.R_OK)
        assert _design_seed.is_untouched_seed(tmp_path, "DESIGN.md", OLD_SEED.encode(), None)
    finally:
        hashes.parent.chmod(0o700)


def test_hash_hard_link_cannot_classify_user_guidance(tmp_path):
    target = tmp_path / "target"
    target.write_text(hashlib.sha256(OLD_SEED.encode()).hexdigest())
    hashes = tmp_path / _design_seed.HASHES_FILE
    hashes.parent.mkdir()
    os.link(target, hashes)
    assert not _design_seed.is_untouched_seed(tmp_path, "DESIGN.md", OLD_SEED.encode(), None)
