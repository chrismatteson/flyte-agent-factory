"""The Gemini author's restored turn journal and conversation: checked before an author session starts.

Split from `_author` to keep it under the module size limit. A nonempty `gemini-pending.json` means a turn may
have run without a recorded result; it blocks startup until the operator acknowledges it (docs/engines.md).
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid

from flyte_agent_factory import _session_config
from flyte_agent_factory._bridge import _write_atomic


def _resume_gemini_conversation(resumed: bool) -> bool:
    if not resumed:
        return False
    root = _session_config.STATE_ROOT
    try:
        owner = json.loads((root / "author-conversation.json").read_text())
    except FileNotFoundError:
        owner = {}
    if owner and (owner.get("engine") != "gemini" or owner.get("fresh")):
        return False
    try:
        conversation = json.loads((root / "gemini-pending.json-conversation").read_text())
    except FileNotFoundError:
        return False
    return isinstance(conversation, str) and bool(conversation)


def _check_gemini_pending() -> None:
    pending = _session_config.STATE_ROOT / "gemini-pending.json"
    try:
        original = pending.read_bytes()
        queued = json.loads(original)
    except FileNotFoundError:
        queued = []
    if not isinstance(queued, list) or not all(isinstance(item, str) for item in queued):
        raise RuntimeError(
            "Invalid Gemini journal in gemini-pending.json; preserve and inspect it before restarting"
        )
    if queued:
        resolution = _session_config.STATE_ROOT / "gemini-recovery.json"
        try:
            decision = json.loads(resolution.read_text())
        except (FileNotFoundError, ValueError):
            decision = None
        if (
            not isinstance(decision, dict)
            or decision.get("sha256") != hashlib.sha256(original).hexdigest()
            or not isinstance(decision.get("reason"), str)
            or not decision["reason"].strip()
            or not isinstance(decision.get("operator"), str)
            or not decision["operator"].strip()
        ):
            raise RuntimeError(
                "An interrupted Gemini turn remains in gemini-pending.json; "
                "see docs/engines.md for operator recovery"
            )
        archive = _session_config.STATE_ROOT / "gemini-recovery" / f"{uuid.uuid4()}.json"
        archive.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(
            archive,
            {
                "sha256": decision["sha256"],
                "operator": decision["operator"],
                "reason": decision["reason"],
                "pending": queued,
            },
        )
        # Atomic rename alone does not make the archive durable across a crash.
        with archive.open("rb") as handle:
            os.fsync(handle.fileno())
        for directory in (archive.parent, archive.parent.parent):
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        # Consume the decision first: a crash may require another decision, never a stale approval.
        resolution.unlink()
        fd = os.open(resolution.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        pending.unlink()


def _prepare_gemini_conversation(resume: bool) -> None:
    root = _session_config.STATE_ROOT
    _check_gemini_pending()
    if not resume:
        # A previous engine may have worked since this conversation was last used.
        (root / "gemini-pending.json-conversation").unlink(missing_ok=True)
        owner_file = root / "author-conversation.json"
        if owner_file.is_file():
            owner = json.loads(owner_file.read_text())
            if owner.get("engine") == "gemini" and owner.pop("fresh", None):
                _write_atomic(owner_file, owner)
