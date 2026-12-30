"""`_workspace_archive.extract(untrusted=True)`: what a sealed role returns never lands outside the tree."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import pytest

from flyte_agent_factory import _workspace_archive as wa


def make_tar(path: Path, *members: tuple[tarfile.TarInfo, bytes | None]) -> Path:
    with tarfile.open(path, "w") as archive:
        for info, data in members:
            archive.addfile(info, io.BytesIO(data) if data is not None else None)
    return path


def file_member(name: str, data: bytes = b"x") -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    return info, data


def special(name: str, kind: bytes, linkname: str = "") -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, linkname
    return info, None


def test_a_clean_tar_extracts_under_the_untrusted_extractor(tmp_path: Path) -> None:
    tar = make_tar(
        tmp_path / "a.tar", file_member("w/a.txt", b"hi"), special("w/ln", tarfile.SYMTYPE, "a.txt")
    )
    wa.extract(tar, tmp_path / "out", untrusted=True, within=["w"])
    assert (tmp_path / "out/w/a.txt").read_bytes() == b"hi"
    assert (tmp_path / "out/w/ln").is_symlink()


@pytest.mark.parametrize(
    "bad",
    [
        special("w/escape", tarfile.SYMTYPE, "../../../etc/passwd"),
        special("w/abs", tarfile.SYMTYPE, "/etc/passwd"),
        special("w/hard", tarfile.LNKTYPE, "../../outside"),
        special("w/dev", tarfile.CHRTYPE),
        special("w/blk", tarfile.BLKTYPE),
        special("w/pipe", tarfile.FIFOTYPE),
        file_member("/etc/evil"),
        file_member("w/../../evil"),
    ],
    ids=[
        "symlink-out",
        "symlink-abs",
        "hardlink-out",
        "chardev",
        "blockdev",
        "fifo",
        "abs-name",
        "dotdot-name",
    ],
)
def test_an_unsafe_member_is_refused_and_nothing_lands(
    tmp_path: Path, bad: tuple[tarfile.TarInfo, bytes | None]
) -> None:
    tar = make_tar(tmp_path / "a.tar", file_member("w/first.txt"), bad)
    out = tmp_path / "out"
    with pytest.raises((wa.UnsafeArchive, tarfile.TarError)):
        wa.extract(tar, out, untrusted=True)
    assert not (out / "w/first.txt").exists()
    assert not (tmp_path / "evil").exists()


def test_a_member_outside_the_requested_roots_is_refused(tmp_path: Path) -> None:
    tar = make_tar(tmp_path / "a.tar", file_member("w/a.txt"), file_member("other/b.txt"))
    with pytest.raises(wa.UnsafeArchive, match="outside"):
        wa.extract(tar, tmp_path / "out", untrusted=True, within=["w"])
    assert not (tmp_path / "out/w/a.txt").exists()


def test_a_symlink_that_a_later_member_writes_through_does_not_escape(tmp_path: Path) -> None:
    # The classic: a link inside the tree pointing out, then a file written "through" it.
    tar = make_tar(
        tmp_path / "a.tar", special("w/l", tarfile.SYMTYPE, str(tmp_path / "victim")), file_member("w/l/f")
    )
    (tmp_path / "victim").mkdir()
    with pytest.raises((wa.UnsafeArchive, tarfile.TarError)):
        wa.extract(tar, tmp_path / "out", untrusted=True)
    assert not (tmp_path / "victim/f").exists()


def test_the_trusted_extractor_still_allows_an_absolute_link_inside_a_workspace(tmp_path: Path) -> None:
    tar = make_tar(tmp_path / "a.tar", special(".venv/bin/python", tarfile.SYMTYPE, "/usr/bin/python3"))
    wa.extract(tar, tmp_path / "out")
    assert (tmp_path / "out/.venv/bin/python").is_symlink()


def test_a_relative_link_that_leaves_its_root_is_refused_though_it_stays_in_staging(tmp_path: Path) -> None:
    # `w/escape -> ../..` ends inside the staging dir, so the `data` filter lets it be; once `w` is swapped
    # into place elsewhere it points out of the root.
    tar = make_tar(tmp_path / "a.tar", special("w/escape", tarfile.SYMTYPE, "../.."), file_member("w/a"))
    with pytest.raises(wa.UnsafeLink):
        wa.extract(tar, tmp_path / "deep/er/out", untrusted=True, within=["w"])
    assert not (tmp_path / "deep/er/out/w/a").exists()


@pytest.mark.parametrize(
    "link",
    [
        special("w/escape", tarfile.SYMTYPE, "../../../../../.."),
        special("w/sibling", tarfile.SYMTYPE, "../other/file"),
        special("w/hard", tarfile.LNKTYPE, "other/file"),
        special("w/abs", tarfile.SYMTYPE, "/usr/bin/python3"),
    ],
    ids=["deep-dotdot", "sibling-root", "hardlink-out", "absolute"],
)
def test_an_unsafe_link_is_dropped_and_listed_while_the_rest_lands(
    tmp_path: Path, link: tuple[tarfile.TarInfo, None]
) -> None:
    tar = make_tar(
        tmp_path / "a.tar",
        file_member("w/a.txt", b"hi"),
        link,
        special("w/ok", tarfile.SYMTYPE, "a.txt"),
        file_member("other/file"),
    )
    out = tmp_path / "out"
    dropped: list[str] = []
    wa.extract(tar, out, untrusted=True, within=["w", "other"], dropped=dropped)
    assert dropped == [link[0].name]
    assert not (out / link[0].name).is_symlink() and not (out / link[0].name).exists()
    assert (out / "w/a.txt").read_bytes() == b"hi" and (out / "w/ok").is_symlink()


def test_a_dotdot_through_a_link_of_the_archive_is_not_taken_for_lexical(tmp_path: Path) -> None:
    # `d/l -> ..` is the root itself; `l2 -> d/l/..` looks like `d` but really reaches the root's parent.
    tar = make_tar(
        tmp_path / "a.tar",
        special("w/d/l", tarfile.SYMTYPE, ".."),
        special("w/l2", tarfile.SYMTYPE, "d/l/.."),
        file_member("w/a"),
    )
    dropped: list[str] = []
    wa.extract(tar, tmp_path / "out", untrusted=True, within=["w"], dropped=dropped)
    assert dropped == ["w/l2"] and (tmp_path / "out/w/a").exists()


def test_a_device_or_dotdot_name_is_refused_even_when_links_are_dropped(tmp_path: Path) -> None:
    for bad in (special("w/dev", tarfile.CHRTYPE), file_member("w/../../evil")):
        tar = make_tar(tmp_path / "a.tar", file_member("w/first"), bad)
        with pytest.raises(wa.UnsafeArchive):
            wa.extract(tar, tmp_path / "out", untrusted=True, within=["w"], dropped=[])
        assert not (tmp_path / "out/w/first").exists()
