"""Audited recovery of an ambiguous author handoff."""

import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Any

from flyte_agent_factory._bridge import _write_atomic


def recover_author_handoff(
    owner_file: Path, original: bytes, owner: dict[str, Any], engine: str
) -> dict[str, Any]:
    """Consume an operator's review before clearing an ambiguous handoff."""
    root = owner_file.parent
    resolution = root / "author-handoff-recovery.json"
    pending_file = root / "author-pending.json"
    try:
        pending_bytes = pending_file.read_bytes()
        pending = json.loads(pending_bytes)
        decision_bytes = resolution.read_bytes()
        decision = json.loads(decision_bytes)
    except (FileNotFoundError, ValueError, UnicodeError):
        pending, decision = None, None
    batch = owner.get("handoff_pending")
    if (
        not isinstance(owner.get("handoff_required"), dict)
        or not owner["handoff_required"]
        or owner.get("engine") not in ("claude", "codex", "gemini")
        or owner.get("engine") != engine
        or not isinstance(batch, list)
        or not batch
        or not all(isinstance(item, str) and item for item in batch)
        or not isinstance(pending, list)
        or not all(isinstance(item, str) for item in pending)
        or (
            any(item in pending for item in batch)
            and not (
                owner.get("handoff_delivery") == "accepted"
                and isinstance(owner.get("handoff_batch_id"), str)
                and owner["handoff_batch_id"]
                and owner.get("handoff_queue_removed") == owner["handoff_batch_id"]
            )
        )
        or not isinstance(decision, dict)
        or decision.get("sha256") != hashlib.sha256(original).hexdigest()
        or decision.get("pending_sha256") != hashlib.sha256(pending_bytes).hexdigest()
        or not isinstance(decision.get("operator"), str)
        or not decision["operator"].strip()
        or not isinstance(decision.get("reason"), str)
        or not decision["reason"].strip()
    ):
        raise RuntimeError("An author handoff has an ambiguous execution; see docs/engines.md for recovery")

    archive = root / "author-handoff-recovery" / f"{uuid.uuid4()}.json"
    archive.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(
        archive,
        {
            **decision,
            "owner": owner,
            "owner_bytes": original.decode("utf-8"),
            "pending": pending,
            "pending_bytes": pending_bytes.decode("utf-8"),
        },
    )
    with archive.open("rb") as handle:
        os.fsync(handle.fileno())
    for directory in (archive.parent, root):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    # The review applies to the exact journals, including while the archive was written.
    try:
        unchanged = (
            owner_file.read_bytes() == original
            and pending_file.read_bytes() == pending_bytes
            and resolution.read_bytes() == decision_bytes
        )
    except FileNotFoundError:
        unchanged = False
    if not unchanged:
        raise RuntimeError("An author handoff has an ambiguous execution; see docs/engines.md for recovery")
    # Consume the approval before changing the owner: a crash must never reuse it.
    resolution.unlink()
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    for key in (
        "handoff_required",
        "handoff_delivery",
        "handoff_pending",
        "handoff_prompt",
        "handoff_batch_id",
        "handoff_queue_removed",
        "handoff_destination",
        "handoff_text",
    ):
        owner.pop(key, None)
    owner["handoff_reconciled"] = True
    _write_atomic(owner_file, owner)
    return owner
