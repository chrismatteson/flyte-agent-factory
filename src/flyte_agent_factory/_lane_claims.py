"""Write-once submission claims shared by launchers in a Flyte namespace."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping

from flyte_agent_factory import _state_store


class StateClaims:
    """Store permanent claims using the configured state's compare-and-swap transaction."""

    def __init__(self, store: _state_store.Store, org: str, project: str, domain: str) -> None:
        if not isinstance(org, str) or not project or not domain:
            raise ValueError("a Flyte namespace is required")
        self.store = store
        self.namespace = (org, project, domain)

    def _build_claim_key(self, name: str) -> str:
        if not isinstance(name, str) or not name:
            raise ValueError("a run name is required")
        identity = json.dumps([*self.namespace, name], ensure_ascii=True, separators=(",", ":"))
        return "lane-claims/" + hashlib.sha256(identity.encode()).hexdigest() + ".json"

    async def read(self, name: str, *, fresh: bool = True) -> str | None:
        # A claim is write-once: one present in the local snapshot is final, so `fresh=False` is safe
        # whenever the caller re-reads fresh before acting on an absent or different value.
        body = await asyncio.to_thread(self.store.read, self._build_claim_key(name), fresh=fresh)
        return None if body is None else body.decode("utf-8")

    async def claim(self, name: str, binding: str) -> bool:
        if not isinstance(binding, str) or not binding:
            raise ValueError("a submission binding is required")
        key = self._build_claim_key(name)

        def decide(snap: _state_store.SnapshotView) -> tuple[Mapping[str, bytes | None], bool]:
            if snap.read(key) is not None:
                return {}, False
            return {key: binding.encode("utf-8")}, True

        return await asyncio.to_thread(self.store.transact, decide, "claim lane submission")
