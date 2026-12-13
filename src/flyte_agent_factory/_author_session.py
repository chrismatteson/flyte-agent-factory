"""Keep the author's paused inbox durable across usage limits and pod restarts."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Callable, Protocol, cast

from ._bridge import _write_atomic


def _write_durable(path: Path, payload: Any) -> None:
    # The shared atomic writer prevents torn JSON, but does not persist a rename across a crash.
    _write_atomic(path, payload)
    with path.open("rb") as handle:
        os.fsync(handle.fileno())
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def recover_handoff_queue(pending_file: Path) -> None:
    # The journal brackets the queue replacement, so either side of a crash is recognizable
    # even when later messages have the same text as the batch.
    owner_file = pending_file.parent / "author-conversation.json"
    try:
        owner = json.loads(owner_file.read_text())
    except FileNotFoundError:
        return
    except (ValueError, UnicodeError) as exc:
        raise RuntimeError("Invalid author handoff record; inspect it before restarting") from exc
    if not isinstance(owner, dict):
        raise RuntimeError("Invalid author handoff record; inspect it before restarting")
    transition = owner.get("handoff_queue_transition")
    if transition is None:
        return
    if not isinstance(transition, dict):
        raise RuntimeError("Invalid author handoff queue transition")
    before, after = transition.get("before"), transition.get("after")
    delivery = transition.get("delivery")
    if (
        not isinstance(before, list)
        or not isinstance(after, list)
        or not all(isinstance(item, str) for item in before + after)
        or delivery not in ("accepted", "pending")
    ):
        raise RuntimeError("Invalid author handoff queue transition")
    try:
        pending = json.loads(pending_file.read_text())
    except FileNotFoundError:
        pending = []
    if pending == before:
        _write_durable(pending_file, after)
    elif pending != after:
        raise RuntimeError("Invalid author handoff queue transition")
    owner["handoff_delivery"] = delivery
    batch = owner.get("handoff_pending")
    batch_id = owner.get("handoff_batch_id")
    # Retain proof of this batch's removal after the transition journal is cleared;
    # later queue entries may have identical text.
    if (
        delivery == "accepted"
        and isinstance(batch_id, str)
        and batch_id
        and isinstance(batch, list)
        and batch
        and before == batch + after
    ):
        owner["handoff_queue_removed"] = batch_id
    else:
        owner.pop("handoff_queue_removed", None)
    del owner["handoff_queue_transition"]
    _write_durable(owner_file, owner)


class AuthorProcess(Protocol):
    @property
    def returncode(self) -> int | None: ...
    async def submit(self, text: str, *, label: str = "") -> bool: ...
    async def stop(self, *, grace: float = 20.0) -> None: ...


class ProcessLifecycle(Protocol):
    async def preserve_interrupted(self, session: Any, interrupted: str) -> None: ...
    async def send(self, process: Any, text: str, *, label: str = "") -> bool: ...
    async def resume(self, process: Any, text: str, *, label: str = "") -> bool: ...
    async def stop(self, process: Any, *, grace: float | None = None) -> None: ...


class AuthorSession:
    # Background tasks share the process reference and paused inbox; engine policy stays in agent.
    # Set by the supervisor, not here: declared so the assignments type-check, without defining them
    # (an attribute defined here would hide the engine process's own `retry_at` from `__getattr__`).
    retry_at: float | None
    #: Set with `retry_at`: when the router lets one call through to a limited engine, if before `retry_at`.
    probe_at: float | None
    _checkpointed_limit: tuple[str | None, float | None]
    #: Whether the session had declared DONE; the pump keeps it current for the handoff's briefing.
    declared_done: bool
    #: Set by the handoff: whether a permitted engine has a known reset ahead (not the LIMIT_RETRY_S guess).
    reset_known: bool
    #: Set by the handoff: the pin its last route ran under (the allowance pin once switches are used up).
    limit_pin: Any
    #: Set by the handoff: the resets the meters know for the engines that pin permits, read live.
    known_resets: Any
    #: Set by a `resume on <engine>` direction while paused: the supervisor re-routes at once.
    reroute_requested: bool

    def __init__(
        self, current: AuthorProcess, pending_file: Path, *, adapter: ProcessLifecycle | None = None
    ) -> None:
        self.current = current
        self.adapter = adapter
        self._pending_file = pending_file
        self._paused = False
        self._switching = False
        self._resumed_hit: float | None = None
        self._drained: list[
            str
        ] = []  # what the last resume took out of `pending`, until it is known to be accepted
        self._lock = asyncio.Lock()
        recover_handoff_queue(self._pending_file)
        try:
            self.pending: list[str] = json.loads(pending_file.read_text())
        except FileNotFoundError:
            self.pending = []

    # Engine-specific attributes are deliberately forwarded without enumerating them here.
    def __getattr__(self, name: str) -> Any:
        return getattr(self.current, name)

    @property
    def _submitted_since_limit(self) -> bool:
        return bool(cast(Any, self.current)._submitted_since_limit)

    @_submitted_since_limit.setter
    def _submitted_since_limit(self, value: bool) -> None:
        cast(Any, self.current)._submitted_since_limit = value

    def _save(self) -> None:
        self._pending_file.parent.mkdir(parents=True, exist_ok=True)
        _write_durable(self._pending_file, self.pending)

    def pause(self) -> None:
        self._paused = True

    def unpause(self) -> None:
        # Treat the refusal now on screen as handled, so a redraw of it is not a new pause.
        self._resumed_hit = getattr(self.current, "limit_hit_at", None)
        self._paused = False
        self._drained = []

    def restore_drained(self) -> None:
        # A resume the engine refused never delivered what it drained; put it back ahead of anything
        # queued since. Clearing `_drained` makes a second call a no-op.
        if self._drained:
            owner_file = self._pending_file.parent / "author-conversation.json"
            try:
                owner = json.loads(owner_file.read_text())
            except FileNotFoundError:
                owner = {}
            if owner.get("handoff_delivery") == "accepted" and owner.get("handoff_pending") == self._drained:
                owner["handoff_queue_transition"] = {
                    "before": self.pending,
                    "after": [*self._drained, *self.pending],
                    "delivery": "pending",
                }
                _write_durable(owner_file, owner)
                recover_handoff_queue(self._pending_file)
                self.pending = json.loads(self._pending_file.read_text())
                self._drained = []
                return
            self.pending[:0] = self._drained
            try:
                self._save()
            except BaseException:
                del self.pending[: len(self._drained)]
                raise
            self._drained = []

    async def submit(self, text: str, *, label: str = "") -> bool:
        """Return whether the message was taken: sent on, or queued in `author-pending.json`."""
        async with self._lock:
            hit = getattr(self.current, "limit_hit_at", None)
            if self._paused or (hit is not None and hit != self._resumed_hit):
                self.pause()
                self.pending.append(text)
                self._save()
                return True
            if self.adapter is not None:
                return await self.adapter.send(self.current, text, label=label)
            return await self.current.submit(text, label=label)

    async def replace(self, current: AuthorProcess, handoff: str) -> None:
        async with self._lock:
            self._switching = True
            try:
                await self.stop()
                self.current = current
                self._resumed_hit = None
                self._drained = []
                messages = self._join_pending()
                message = "\n\n".join([handoff, messages])
                taken = (
                    await self.adapter.send(current, message)
                    if self.adapter is not None
                    else await current.submit(message)
                )
                if not taken:
                    self._paused = True
                    return
                self.pending.clear()
                self._save()
                self._paused = False
            finally:
                self._switching = False

    def _join_pending(self) -> str:
        messages = "\n\n".join(self.pending)
        if len(messages) > 16000:
            # Keep the first turn bounded without dropping a queued direction or finding.
            with tempfile.NamedTemporaryFile(
                mode="w",
                prefix="handoff-messages-",
                suffix=".md",
                dir=self._pending_file.parent,
                delete=False,
            ) as artifact:
                artifact.write(messages)
            messages = f"Queued messages (read the full file): {artifact.name}\n\n{messages[:16000]}"
        return messages

    async def resume(
        self,
        text: str,
        *,
        label: str = "",
        before_send: Callable[[list[str], str], tuple[list[str], str]] | None = None,
        after_send: Callable[[bool], None] | None = None,
    ) -> None:
        async with self._lock:
            self._resumed_hit = getattr(self.current, "limit_hit_at", None)
            message = "\n\n".join([text, self._join_pending()])
            batch = list(self.pending)
            if before_send is not None:
                batch, message = before_send(batch, message)
            taken = (
                await self.adapter.resume(self.current, message, label=label)
                if self.adapter is not None
                else await self.current.submit(message, label=label)
            )
            if after_send is not None:
                after_send(taken)
            if not taken:
                self._paused = True
                return
            self._drained = batch
            owner_file = self._pending_file.parent / "author-conversation.json"
            if before_send is not None and owner_file.exists():
                recover_handoff_queue(self._pending_file)
                self.pending = json.loads(self._pending_file.read_text())
            else:
                del self.pending[: len(batch)]
                self._save()
            self._paused = False

    async def stop(self, **kwargs: float) -> None:
        if self.adapter is not None:
            await self.adapter.stop(self.current, **kwargs)
        else:
            await self.current.stop(**kwargs)

    async def wait_for_exit(self) -> int:
        # Codex is normally idle between turns. Both process types expose a returncode only
        # when the supervisor should end the project, so polling also survives a replacement.
        while True:
            if not self._switching and not getattr(self.current, "coordinator_refusal", None):
                check_reader = getattr(self.current, "check_reader", None)
                if check_reader is not None:
                    check_reader()
            if (
                not self._switching
                and not getattr(self.current, "coordinator_refusal", None)
                and not getattr(self.current, "coordinator_turn_pending", False)
                and self.current.returncode is not None
            ):
                return self.current.returncode
            await asyncio.sleep(0.1)
