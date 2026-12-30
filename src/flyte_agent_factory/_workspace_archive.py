"""A workspace carried as one tar inside a `Dir`, so object storage cannot drop its POSIX modes.

Object storage uploads file by file and keeps bytes, not modes: a workspace shipped as plain files
comes back with `.venv/bin/python` and every script non-executable. One tar keeps the modes, and the
upload stays a single native `Dir` upload. Used by the project's published workspace (`_state`), the
factory's recreate path and the sub-agent snapshots (`_checkpoint`).
"""

from __future__ import annotations

import asyncio
import shutil
import tarfile
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from flyte.io import Dir

WORKSPACE_ARCHIVE = "agent-factory-workspace.tar"
#: What an engine from before the rename wrote; still restored, for a workspace uploaded by one still running.
LEGACY_WORKSPACE_ARCHIVE = "claude-flyte-workspace.tar"

Filter = Callable[[tarfile.TarInfo], tarfile.TarInfo | None]

#: Trees a result does not need to carry: reinstalled or rebuilt from the sources beside them. Together
#: ~78% of the objects a file-by-file sub-agent result wrote, and ~60% of its bytes (unionai-oss#150).
#: Generic names a project may track -- `dist`, `build`, `target` -- are deliberately absent: a caller
#: diffs the returned tree, so dropping a tracked directory would read as a deletion of every file in it.
#: They are also negligible: 0.02% of the objects measured.
REGENERABLE = frozenset(
    {
        ".venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".expo",
        ".next",
        ".turbo",
    }
)


def skip_dirs(names: Iterable[str]) -> Filter:
    """Return a `pack` filter that drops every member inside any directory named in `names`."""
    unwanted = frozenset(names)

    def member_filter(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
        return None if unwanted.intersection(PurePosixPath(member.name).parts) else member

    return member_filter


def pack(workspace: Path, target: Path, member_filter: Filter | None = None) -> None:
    """Write `workspace` into `target / WORKSPACE_ARCHIVE`, modes included."""
    # Git's index alone cannot restore executable bits on uncommitted files or preserve mode-only changes.
    with tarfile.open(target / WORKSPACE_ARCHIVE, "w") as archive:
        archive.add(workspace, arcname=".", filter=member_filter)


async def upload(workspace: Path, member_filter: Filter | None = None, alongside: Path | None = None) -> Dir:
    """One native `Dir` upload holding the workspace as a single tar.

    `alongside` is copied in beside the tar as plain files, for a part of the tree a caller reads on its
    own without the rest: `_seal_role.fetch_bundle` walks the returned `Dir` for `.seal-record/` and
    downloads those files one by one, which a tar would make it pull the whole work tree to reach.
    """
    from flyte.io import Dir

    with tempfile.TemporaryDirectory() as staging:
        staged = Path(staging)
        await asyncio.to_thread(pack, workspace, staged, member_filter)
        if alongside is not None and alongside.is_dir():
            await asyncio.to_thread(shutil.copytree, alongside, staged / alongside.name, dirs_exist_ok=True)
        return await Dir.from_local(str(staged))


async def download(workdir: Dir, workspace: Path) -> None:
    """One native `Dir` download, unpacked into `workspace`.

    Accepts a plain directory too: older snapshots and published workspaces were file by file.
    """
    await workdir.download(str(workspace))
    archive_path = next(
        (p for p in (workspace / WORKSPACE_ARCHIVE, workspace / LEGACY_WORKSPACE_ARCHIVE) if p.is_file()),
        None,
    )
    if archive_path is not None:

        def unpack() -> None:
            extract(archive_path, workspace)
            archive_path.unlink()

        await asyncio.to_thread(unpack)


class UnsafeArchive(ValueError):
    """An archive from a sealed role holds a member that must not be extracted."""


def extract(
    archive_path: Path,
    destination: Path,
    *,
    untrusted: bool = False,
    within: Iterable[str] = (),
    dropped: list[str] | None = None,
) -> None:
    """Unpack the tar at `archive_path` into `destination`.

    The default is for archives we wrote ourselves: filter "tar" keeps members inside the workspace but
    allows a `.venv` link to the image's interpreter by absolute path, which "data" refuses.

    `untrusted=True` is for a tar a sealed role produced. Nothing is extracted unless every member is safe
    (a first pass checks them all, so a bad archive leaves nothing behind), then extraction uses "data":
    no link that leaves the tree, no device or pipe, no setuid bits. Absolute and `..` names are refused
    outright: "data" would merely strip them, and an archive that has them is not one we asked for. When
    `within` is given, every member must also lie under one of those relative POSIX paths (the roots we asked
    the role to send back), so a role cannot return a file we did not request.

    A link is judged against its own root (the `within` root holding it, else the archive's top): "data"
    only checks against `destination`, but a root is later moved elsewhere, where a link that was fine in
    staging points out. A link, symbolic or hard, that is absolute, whose target leaves that root, or that
    passes `..` through another link of the archive is unsafe. By default it refuses the whole archive.
    With `dropped` it is not extracted instead (nor anything below it) and its name is appended to
    `dropped`, so one such link -- a venv's absolute interpreter -- does not lose the rest of the tree.
    Devices, pipes, absolute names and `..` names are refused either way: no well-behaved role makes them.
    """
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "r:") as archive:
        if not untrusted:
            archive.extractall(destination, filter="tar")
            return
        roots = [PurePosixPath(w) for w in within]
        members = archive.getmembers()
        links = {PurePosixPath(m.name) for m in members if m.issym() or m.islnk()}
        refused: set[PurePosixPath] = set()
        wanted: list[tarfile.TarInfo] = []
        for member in members:
            path = PurePosixPath(member.name)
            if refused.intersection(path.parents):  # below a link we dropped: nothing to put it in
                continue
            try:
                _check_untrusted_member(member, roots, links, destination)
            except UnsafeLink:
                if dropped is None:
                    raise
                refused.add(path)
                dropped.append(member.name)
                continue
            wanted.append(member)
        archive.extractall(destination, members=wanted, filter="data")


class UnsafeLink(UnsafeArchive):
    """A link member that is absolute or leaves its root; the one kind of member `extract` can drop."""


def _link_leaves_root(member: tarfile.TarInfo, roots: list[PurePosixPath], links: set[PurePosixPath]) -> bool:
    """Whether `member`'s target, resolved lexically from its own directory, is not inside its root."""
    path = PurePosixPath(member.name)
    target = PurePosixPath(member.linkname)
    if target.is_absolute():
        return True
    # A hard link's target is a member name: relative to the archive, not to the link's directory.
    walk = [] if member.islnk() else list(path.parent.parts)
    for part in target.parts:
        if part == "..":
            # Through a link of the archive `..` is not lexical: it is the parent of where the link points.
            if not walk or PurePosixPath(*walk) in links:
                return True
            walk.pop()
        elif part != ".":
            walk.append(part)
    resolved = PurePosixPath(*walk)
    root = next((r for r in roots if path == r or r in path.parents), None)
    return root is not None and not (resolved == root or root in resolved.parents)


def _check_untrusted_member(
    member: tarfile.TarInfo, roots: list[PurePosixPath], links: set[PurePosixPath], destination: Path
) -> None:
    """Raise `UnsafeArchive` when `member` is not something we would extract from a sealed role."""
    path = PurePosixPath(member.name)
    if path.is_absolute() or ".." in path.parts:
        raise UnsafeArchive(f"member {member.name!r} is absolute or leaves the tree")
    if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
        raise UnsafeArchive(f"member {member.name!r} is a device or pipe")
    if roots and not any(path == root or root in path.parents for root in roots):
        raise UnsafeArchive(f"member {member.name!r} is outside the requested roots")
    # A file written "through" a link the same archive planted would land where the link points.
    if links.intersection(path.parents):
        raise UnsafeArchive(f"member {member.name!r} lies below a link in the archive")
    is_link = member.issym() or member.islnk()
    if is_link and _link_leaves_root(member, roots, links):
        raise UnsafeLink(f"link {member.name!r} -> {member.linkname!r} leaves its root")
    try:
        tarfile.data_filter(member, str(destination.resolve()))  # the links that leave the tree
    except tarfile.FilterError as exc:
        raise (UnsafeLink if is_link else UnsafeArchive)(str(exc)) from exc
