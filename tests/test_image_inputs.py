"""Image identity and the per-input breakdown (`_image_inputs`): a change shows in the URI and by label."""

from __future__ import annotations

import shutil
from pathlib import Path

import flyte
import pytest

from flyte_agent_factory import _image_inputs, _images

PACKAGE = Path(_images.__file__).resolve().parent


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A copy of the package's `_assets` that the images read, with one package module beside it."""
    shutil.copytree(PACKAGE / "_assets", tmp_path / "_assets")
    (tmp_path / "_deployer.py").write_text("VALUE = 1\n")
    monkeypatch.setattr(_images, "_ASSETS", tmp_path / "_assets")
    monkeypatch.setattr(_image_inputs, "_PACKAGE", tmp_path)
    return tmp_path


def _snapshot(**images: flyte.Image) -> dict[str, tuple[str, list[tuple[str, str]]]]:
    """Each image's URI and inputs now: the URI is computed on first use, so it is taken before any edit."""
    return {name: (image.uri, _image_inputs.inputs_of(image)) for name, image in images.items()}


def _images_now() -> dict[str, tuple[str, list[tuple[str, str]]]]:
    return _snapshot(
        agent=_images.agent_image(),
        agent_browser=_images.agent_image(browser=True),
        browser=_images.browser_image(),
    )


def _uris() -> dict[str, str]:
    return {name: uri for name, (uri, _) in _images_now().items()}


def _changed(before, after) -> dict[str, str]:
    """Return, for each image whose URI moved, what the breakdown diff says."""
    return {
        name: _image_inputs.diff(before[name][1], after[name][1]).describe()
        for name in before
        if before[name][0] != after[name][0]
    }


def test_the_same_tree_gives_the_same_uris(tree):
    assert _uris() == _uris()
    assert len(set(_uris().values())) == 3


def test_every_image_is_tagged_by_the_content_hash_of_its_inputs(tree):
    """No image the deploy uses is tagged `latest`, a date or a commit: its tag hashes its layers."""
    images = (
        _images.agent_image(),
        _images.agent_image(browser=True),
        _images.agent_image(tailscale=True),
        _images.browser_image(),
    )
    for image in images:
        _, _, tag = image.uri.rpartition(":")
        assert tag == image._final_tag != "latest", image.uri
        assert len(tag) == 32 and int(tag, 16) >= 0, image.uri


def test_a_change_to_a_python_module_that_is_not_an_image_input_changes_no_uri(tree):
    before = _uris()
    (tree / "_deployer.py").write_text("VALUE = 2\n")
    assert _uris() == before


def test_an_agent_asset_changes_the_two_agent_images_and_names_the_file(tree):
    before = _images_now()
    (tree / "_assets/agents/build.md").write_text("a different role\n")
    assert _changed(before, _images_now()) == {
        "agent": "changed source: _assets/agents/build.md",
        "agent_browser": "changed source: _assets/agents/build.md",
    }


def test_a_browser_asset_changes_every_image_that_copies_it(tree):
    before = _images_now()
    (tree / "_assets/browser/install.sh").write_text("#!/bin/sh\necho changed\n")
    changes = _changed(before, _images_now())
    assert set(changes) == {"agent", "agent_browser", "browser"}
    assert set(changes.values()) == {"changed source: _assets/browser/install.sh"}


def test_an_added_asset_file_is_an_added_input(tree):
    before = _images_now()
    (tree / "_assets/browser/extra.sh").write_text("echo extra\n")
    assert set(_changed(before, _images_now()).values()) == {"added source: _assets/browser/extra.sh"}


def test_a_version_constant_changes_only_the_image_that_uses_it(tree, monkeypatch):
    before = _snapshot(
        agent=_images.agent_image(tailscale=True),
        agent_browser=_images.agent_image(browser=True),
        browser=_images.browser_image(),
    )
    monkeypatch.setattr(_images, "TAILSCALE_VERSION", "9.9.9")
    after = _snapshot(
        agent=_images.agent_image(tailscale=True),
        agent_browser=_images.agent_image(browser=True),
        browser=_images.browser_image(),
    )
    changes = _changed(before, after)
    assert set(changes) == {"agent"}
    assert "commands: curl -fsSL -o /tmp/tailscale.tgz" in changes["agent"]


def test_an_apt_layer_changes_only_the_images_that_have_it(tree, monkeypatch):
    before = _images_now()
    monkeypatch.setattr(_images, "PODMAN_PACKAGES", (*_images.PODMAN_PACKAGES, "extra-package"))
    changes = _changed(before, _images_now())
    assert set(changes) == {"agent", "agent_browser"}
    assert "removed apt: podman uidmap" in changes["agent"]
    assert "added apt: podman uidmap slirp4netns fuse-overlayfs extra-package" in changes["agent"]


def test_a_pip_layer_is_named_by_its_packages(tree):
    labels = [label for label, _ in _image_inputs.inputs_of(_images.agent_image())]
    assert "pip: pyjwt[crypto]>=2.8,<3" in labels
    assert labels[0].startswith("base: ")
    assert any(label.startswith("apt: git curl") for label in labels)
    assert any(label.startswith("commands: ") for label in labels)
    assert any(label.startswith("env: ") for label in labels)
    assert len(labels) == len(set(labels))


def test_a_repeated_label_is_numbered():
    image = flyte.Image.from_debian_base(name="x", python_version=(3, 12)).with_pip_packages("a")
    twice = image.with_pip_packages("a")
    labels = [label for label, _ in _image_inputs.inputs_of(twice)]
    assert labels.count("pip: a") == 1 and "pip: a (#2)" in labels


def test_diff_names_added_removed_and_changed_labels():
    old = [("a", "1"), ("b", "2"), ("c", "3")]
    new = [("a", "1"), ("b", "9"), ("d", "4")]
    found = _image_inputs.diff(old, new)
    assert (found.added, found.removed, found.changed) == (("d",), ("c",), ("b",))
    assert found.describe() == "added d; removed c; changed b"
    assert not _image_inputs.diff(old, old)
    assert _image_inputs.diff(old, old).describe() == "no input differs"
