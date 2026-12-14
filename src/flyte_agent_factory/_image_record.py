"""What the images were made of at the last successful deploy, so a missing image can be explained.

The deployer writes `{image name: {uri, breakdown}}` after a deploy succeeds, and reads it when a later
deploy finds an image missing, to say which inputs changed (`_image_reuse.refusal`). It lives in the factory
state store, under `KEY` (see docs/state-store.md). Losing it only makes that message plainer, so nothing
here may fail a deploy: a record that cannot be read is empty, and one that cannot be written is reported.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from typing import TYPE_CHECKING, Protocol

from flyte_agent_factory import _state_store

if TYPE_CHECKING:
    from flyte_agent_factory import _image_reuse, _profile

KEY = "deployer-images.json"


class RecordStore(Protocol):
    """What the record needs of a state store (`_state_store.Store`): one key read and written."""

    def read(self, key: str, *, fresh: bool = False) -> bytes | None: ...
    def write(self, changes: Mapping[str, bytes | None], message: str) -> bool: ...


def open_store(profile: _profile.Profile) -> _state_store.Store:
    """Return the store the deployer's lease uses: the `[repo] project` state branch, whatever the backend.

    The deploy key is mounted for every profile, so this works on all of them, and the record adds nothing to
    an object store or a volume (`_deployer._open_lease_store` has the owner's rule for the lease).
    """
    branch = profile.state.branch or _state_store.default_branch(
        profile.backend.project, profile.backend.domain
    )
    return _state_store.git_store(profile.repo, branch)


def read(store: RecordStore) -> dict[str, dict[str, object]]:
    """Return the last record, empty when there is none or it cannot be read."""
    try:
        raw = store.read(KEY, fresh=True)
        images = json.loads(raw)["images"] if raw else {}
    except (_state_store.StateError, OSError, ValueError, KeyError, TypeError):
        return {}
    return images if isinstance(images, dict) else {}


def write(store: RecordStore, planned: list[_image_reuse.PlannedImage]) -> None:
    """Record `planned` as deployed. An image name used by several environments keeps the last one's."""
    images = {image.name: {"uri": image.uri, "breakdown": image.breakdown} for image in planned}
    try:
        store.write(
            {KEY: json.dumps({"images": images}, indent=1).encode()}, "deployer: images of the last deploy"
        )
    except (_state_store.StateError, OSError) as exc:
        print(
            f"image record not written ({type(exc).__name__}); the deploy itself succeeded", file=sys.stderr
        )
