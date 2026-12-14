"""What an image is made of, one entry per input, so two builds of an image can be compared by name.

Flyte tags an image with a hash of everything that goes into it (`Image._final_tag`), so that tag is the
identity: the same inputs give the same URI, on any machine. The tag says nothing about *which* input changed.
`inputs_of` lists each layer's own digest, taken from the layer's own `update_hash` (the function the tag is
built from), so a change to an input changes its entry exactly when it changes the tag. The deployer records
the list after a deploy, and when an image it needs is missing it diffs the list against the record to say
what changed (`diff`).

The package's own `.py` files are not image inputs: the code ships as a code bundle (see `_images`).
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import flyte
from flyte import _image
from flyte._utils import filehash_update

#: One input: a readable label, and the digest of what is behind it.
Input = tuple[str, str]

_LABEL_WIDTH = 100
_PACKAGE = Path(__file__).resolve().parent


def _digest(layer: _image.Layer) -> str:
    hasher = hashlib.md5(usedforsecurity=False)
    layer.update_hash(hasher)
    return hasher.hexdigest()


def _text_digest(text: str) -> str:
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()


def _file_digest(path: Path) -> str:
    hasher = hashlib.md5(usedforsecurity=False)
    filehash_update(path, hasher)
    return hasher.hexdigest()


def _shorten(text: str) -> str:
    return text if len(text) <= _LABEL_WIDTH else text[: _LABEL_WIDTH - 3] + "..."


def _shown(path: Path) -> str:
    """Return `path` as the package knows it (`_assets/browser`), else by its own name."""
    try:
        return path.resolve().relative_to(_PACKAGE).as_posix()
    except ValueError:
        return path.name


def _source_inputs(layer: _image.CopyConfig) -> list[Input]:
    """One input per file of a copied folder (the SDK hashes the same files and their relative paths)."""
    where = _shown(layer.src)
    destination = (f"destination: {layer.dst} <- {where}", _text_digest(layer.dst))
    if layer.src.is_file():
        return [(f"source: {where}", _file_digest(layer.src)), destination]
    # The SDK drops what the folder's own .dockerignore names; so does this.
    from flyte._code_bundle._ignore import DockerfileIgnore

    ignore = DockerfileIgnore(layer.src)
    found: list[Input] = []
    for root, dirs, files in os.walk(layer.src):
        dirs[:] = sorted(d for d in dirs if not ignore.is_ignored(Path(root, d)))
        for name in sorted(files):
            path = Path(root, name)
            if path.exists() and not ignore.is_ignored(path):
                found.append(
                    (f"source: {where}/{path.relative_to(layer.src).as_posix()}", _file_digest(path))
                )
    return [*found, destination]


def _label(layer: _image.Layer) -> str:
    match layer:
        case _image.PipPackages():
            return "pip: " + " ".join(layer.packages or ())
        case _image.AptPackages():
            return "apt: " + " ".join(layer.packages)
        case _image.Commands():
            return "commands: " + "; ".join(layer.commands)
        case _image.Env():
            return "env: " + " ".join(f"{k}={v}" for k, v in layer.env_vars)
        case _image.WorkDir():
            return f"workdir: {layer.workdir}"
        case _:
            return f"{type(layer).__name__}: {layer}"


def inputs_of(image: flyte.Image) -> list[Input]:
    """Return the inputs of `image`, in layer order: the base image, then one entry per layer.

    A folder copied into the image is one entry per file. A label that repeats (two layers that say the same)
    gets ` (#2)`, so a label names one input. The digests are those of the layers' own `update_hash`, without
    a `.dockerignore` of the project root, which the SDK also applies to the tag: a root that has one can
    make a tag move without an entry moving, and the URI is the identity, not this list.
    """
    found: list[Input] = []
    if image.base_image:
        found.append((f"base: {image.base_image}", _text_digest(image.base_image)))
    if image.dockerfile:
        found.append((f"dockerfile: {image.dockerfile.name}", _file_digest(image.dockerfile)))
    for layer in image._layers:
        if isinstance(layer, _image.CopyConfig):
            found.extend(_source_inputs(layer))
        else:
            found.append((_shorten(_label(layer)), _digest(layer)))
    seen: dict[str, int] = {}
    unique: list[Input] = []
    for label, digest in found:
        seen[label] = seen.get(label, 0) + 1
        unique.append((label if seen[label] == 1 else f"{label} (#{seen[label]})", digest))
    return unique


@dataclass(frozen=True)
class InputDiff:
    """Which labels `diff` found added, removed or changed (same label, other digest)."""

    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.added or self.removed or self.changed)

    def describe(self) -> str:
        parts = [f"{kind} {label}" for kind, labels in self._by_kind() for label in labels]
        return "; ".join(parts) or "no input differs"

    def _by_kind(self) -> list[tuple[str, tuple[str, ...]]]:
        return [("added", self.added), ("removed", self.removed), ("changed", self.changed)]


def diff(old: Sequence[Input], new: Sequence[Input]) -> InputDiff:
    """Return what `new` has added to, removed from or changed in `old`, each by label, in `new`'s order."""
    before, after = dict(old), dict(new)
    return InputDiff(
        added=tuple(label for label in after if label not in before),
        removed=tuple(label for label in before if label not in after),
        changed=tuple(label for label in after if label in before and before[label] != after[label]),
    )
