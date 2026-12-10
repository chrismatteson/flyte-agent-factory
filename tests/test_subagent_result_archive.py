"""A sub-agent's result travels as one tar, minus the trees that are reinstalled rather than written.

A result shipped file by file wrote one object per file: a work tree carrying `node_modules` and a
`.venv` is ~8,850 objects, and the write operations, not the bytes, dominated the bucket's bill
(unionai-oss#150). One tar is one object, and keeps the POSIX modes object storage drops.

The seal record stays beside the tar as plain files: `_seal_role.fetch_bundle` reads only that part of
a reviewer's result, and a reviewer's work tree is never downloaded at all.
"""

from __future__ import annotations

import shutil
import tarfile
from pathlib import Path

import pytest

from flyte_agent_factory import _seal_record, _seal_subagent, _workspace_archive


class _FakeFile:
    def __init__(self, path: Path, source: Path) -> None:
        self.path, self._source = path, source

    async def download(self, dest: str) -> None:
        shutil.copy2(self._source, dest)


class _FakeDir:
    """A returned `Dir` backed by a local copy of what was uploaded."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self.path = f"s3://bucket/{root.name}"

    async def download(self, target: str) -> str:
        shutil.copytree(self._root, target, dirs_exist_ok=True, symlinks=True)
        return target

    async def walk(self, recursive: bool = False):
        for path in sorted(self._root.rglob("*")):
            if path.is_file():
                yield _FakeFile(Path("s3://bucket/out") / path.relative_to(self._root), path)


@pytest.fixture
def uploads(monkeypatch, tmp_path):
    """Capture `Dir.from_local`: the staging directory is copied, as object storage would take it."""
    held = tmp_path / "uploaded"
    held.mkdir()
    taken: list[_FakeDir] = []

    async def from_local(path):
        root = held / f"upload-{len(taken)}"
        shutil.copytree(path, root, symlinks=True)
        taken.append(_FakeDir(root))
        return taken[-1]

    import flyte.io

    monkeypatch.setattr(flyte.io.Dir, "from_local", from_local)
    return taken


def _work_tree(root: Path) -> Path:
    """A sub-agent work tree: sources, a tracked `dist/`, and the trees a result should leave out."""
    work = root / "workspace"
    (work / "repo" / "src").mkdir(parents=True)
    (work / "repo" / "src" / "main.py").write_text("print('hi')\n")
    (work / "repo" / "checks.sh").write_text("#!/bin/sh\nexit 0\n")
    (work / "repo" / "checks.sh").chmod(0o755)
    (work / "repo" / "link.py").symlink_to("src/main.py")
    # Tracked build output: a generic name, so a result must not drop it or the worker's diff
    # would read as a deletion of every file in it.
    (work / "repo" / "dist").mkdir()
    (work / "repo" / "dist" / "bundle.js").write_text("//built\n")
    for junk in (".venv/bin", "node_modules/left-pad", "__pycache__", ".mypy_cache", ".ruff_cache"):
        (work / "repo" / junk).mkdir(parents=True)
        (work / "repo" / junk / "payload.bin").write_bytes(b"x" * 64)
    (work / "repo" / ".venv" / "bin" / "python").write_text("#!/bin/sh\n")
    (work / "repo" / ".venv" / "bin" / "python").chmod(0o755)
    return work


def _members(upload: _FakeDir) -> list[str]:
    archive = Path(upload._root) / _workspace_archive.WORKSPACE_ARCHIVE
    with tarfile.open(archive) as tar:
        return tar.getnames()


@pytest.mark.asyncio
async def test_a_subagent_result_is_one_archive_not_a_file_per_object(uploads, tmp_path):
    """The result is a single tar: one object written, whatever the tree holds."""
    work = _work_tree(tmp_path)

    await _seal_subagent.result_dir(None, work)

    assert len(uploads) == 1
    uploaded = sorted(p.relative_to(uploads[0]._root) for p in uploads[0]._root.rglob("*") if p.is_file())
    assert uploaded == [Path(_workspace_archive.WORKSPACE_ARCHIVE)]


@pytest.mark.asyncio
async def test_a_subagent_result_round_trips_files_modes_and_symlinks(uploads, tmp_path):
    """What the worker wrote comes back: contents, the executable bit, and symlinks as links."""
    work = _work_tree(tmp_path)

    result = await _seal_subagent.result_dir(None, work)
    restored = tmp_path / "result"
    await _workspace_archive.download(result, restored)

    assert (restored / "repo" / "src" / "main.py").read_text() == "print('hi')\n"
    assert (restored / "repo" / "checks.sh").stat().st_mode & 0o111, "lost the executable bit"
    assert (restored / "repo" / "link.py").is_symlink()
    # The tar is unpacked and removed: a caller reads a work tree, not an archive.
    assert not (restored / _workspace_archive.WORKSPACE_ARCHIVE).exists()


@pytest.mark.asyncio
async def test_regenerable_trees_are_left_out_of_a_subagent_result(uploads, tmp_path):
    """`node_modules`, `.venv` and the caches are reinstalled, so a result does not carry them."""
    work = _work_tree(tmp_path)

    await _seal_subagent.result_dir(None, work)
    names = _members(uploads[0])

    for excluded in (".venv", "node_modules", "__pycache__", ".mypy_cache", ".ruff_cache"):
        assert not [n for n in names if excluded in Path(n).parts], f"{excluded} is still shipped"
    assert "./repo/src/main.py" in names
    # A generic name that projects track: dropping it would turn the worker's diff into a deletion.
    assert "./repo/dist/bundle.js" in names


@pytest.mark.asyncio
async def test_the_plain_arms_whole_result_stays_a_plain_work_dir(uploads, tmp_path):
    """`whole=True` is a documented output: its caller downloads the `Dir` and reads a work dir.

    docs/sealed-runs.md, "A plain (baseline) arm, sealed": the `Dir` holds the task repo, `model.patch`
    and `.seal-record/`, and the caller passes `<dir>/.seal-record` to the audit. Repacking it as a tar
    would break every caller of the deployed `sealed_plain` task. The plain arm also runs occasionally,
    so it is not where the write operations pile up.
    """
    from tests._seal_fakes import SPEC

    work = _work_tree(tmp_path)
    base = work.parent
    (base / "seal-record").mkdir()
    (base / "seal-record" / "manifest.json").write_text("{}\n")
    (work / _seal_record.BUNDLE_DIR).mkdir()

    seal = _seal_subagent.SubagentSeal(SPEC, "plain-1", base, work)
    await seal.result_dir(whole=True)

    root = uploads[0]._root
    assert not (root / _workspace_archive.WORKSPACE_ARCHIVE).exists(), "the plain arm was repacked"
    assert (root / "repo" / "src" / "main.py").is_file()
    assert (root / _seal_record.BUNDLE_DIR / "manifest.json").is_file()


@pytest.mark.asyncio
async def test_a_sealed_result_keeps_the_seal_record_fetchable(uploads, tmp_path, monkeypatch):
    """`fetch_bundle` reads only `.seal-record/`, so it stays plain files beside the tar."""
    from flyte_agent_factory import _seal_role

    work = _work_tree(tmp_path)
    # What `SubagentSeal.result_dir` leaves in the work tree before it uploads.
    role = work / _seal_record.BUNDLE_DIR / "roles" / "claude-1"
    role.mkdir(parents=True)
    (role / "end.json").write_text('{"ok": true}\n')

    result = await _workspace_archive.upload(
        work,
        _workspace_archive.skip_dirs({*_workspace_archive.REGENERABLE, _seal_record.BUNDLE_DIR}),
        alongside=work / _seal_record.BUNDLE_DIR,
    )

    # Fetchable one file at a time, without pulling the work tree.
    fetched = tmp_path / "bundle"
    await _seal_role.fetch_bundle(result, fetched)
    assert (fetched / _seal_record.BUNDLE_DIR / "roles" / "claude-1" / "end.json").is_file()
    # And not duplicated inside the tar.
    assert not [n for n in _members(uploads[0]) if _seal_record.BUNDLE_DIR in Path(n).parts]
