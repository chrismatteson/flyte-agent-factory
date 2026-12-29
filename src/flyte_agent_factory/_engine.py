"""Statically registered engine entry points for coordinator sessions."""

from __future__ import annotations

import asyncio
from typing import Any, Protocol, cast

from . import (
    _author,
    _claude_worker,
    _context_guard,
    _gemini,
    _seal_session,
    _session_setup,
    _subagent_run,
)
from ._author_session import AuthorProcess
from ._coordinator_events import CoordinatorEvent, _read_process_event


class EngineAdapter(Protocol):
    async def send(self, process: AuthorProcess, text: str, *, label: str = "") -> bool: ...

    async def resume(self, process: AuthorProcess, text: str, *, label: str = "") -> bool: ...

    async def stop(self, process: AuthorProcess, *, grace: float | None = None) -> None: ...

    async def preserve_interrupted(self, session: Any, interrupted: str) -> None: ...

    def read_coordinator_event(self, process: Any) -> CoordinatorEvent: ...

    async def run_worker(self, **kwargs: Any) -> str: ...

    def limit_until(self, process: AuthorProcess) -> float | None:
        """Return when the engine's rate limit ends, or None if it is not limited (or never says)."""
        ...

    async def start(
        self,
        *,
        candidates: list[list[str]],
        timeline: Any,
        model: str,
        effort: str,
        grant_env: dict[str, str],
        stop: asyncio.Event,
    ) -> AuthorProcess: ...


class ProcessAdapter:
    """Common process operations used by coordinator sessions."""

    def limit_until(self, process: AuthorProcess) -> float | None:
        return None

    async def send(self, process: AuthorProcess, text: str, *, label: str = "") -> bool:
        return await process.submit(text, label=label)

    async def resume(self, process: AuthorProcess, text: str, *, label: str = "") -> bool:
        return await process.submit(text, label=label)

    async def stop(self, process: AuthorProcess, *, grace: float | None = None) -> None:
        if grace is None:
            await process.stop()
        else:
            await process.stop(grace=grace)


class CoordinatorProcess:
    """Bind a process to its engine's coordinator operations."""

    def __init__(self, process: AuthorProcess, lifecycle: EngineAdapter) -> None:
        self.process = process
        self.lifecycle = lifecycle

    def __getattr__(self, name: str) -> Any:
        return getattr(self.process, name)

    @property
    def _submitted_since_limit(self) -> bool:
        return bool(cast(Any, self.process)._submitted_since_limit)

    @_submitted_since_limit.setter
    def _submitted_since_limit(self, value: bool) -> None:
        cast(Any, self.process)._submitted_since_limit = value

    async def submit(self, text: str, *, label: str = "") -> bool:
        return await self.lifecycle.send(self.process, text, label=label)

    async def resume(self, text: str, *, label: str = "") -> bool:
        return await self.lifecycle.resume(self.process, text, label=label)

    async def stop(self, *, grace: float | None = None) -> None:
        await self.lifecycle.stop(self.process, grace=grace)


class ClaudeAdapter(ProcessAdapter):
    async def preserve_interrupted(self, session: Any, interrupted: str) -> None:
        held = getattr(session.current, "_held", None) or []
        carried = ([interrupted] if interrupted else []) + [text for text, _ in held]
        if carried:
            session.pending[:0] = carried
            session._save()
        held.clear()

    def read_coordinator_event(self, process: Any) -> CoordinatorEvent:
        return _read_process_event(process)

    async def run_worker(self, **kwargs: Any) -> str:
        return await _claude_worker.run(**kwargs)

    async def start(
        self,
        *,
        candidates: list[list[str]],
        timeline: Any,
        model: str,
        effort: str,
        grant_env: dict[str, str],
        stop: asyncio.Event,
    ) -> AuthorProcess:
        starting = asyncio.ensure_future(
            _author._start_session(
                candidates,
                env={
                    **_session_setup._session_env(_session_setup._export_runtime_env()),
                    **_context_guard.session_env(),
                    **grant_env,
                },
                timeline=timeline,
            )
        )
        stopper = asyncio.ensure_future(stop.wait())
        try:
            await asyncio.wait({starting, stopper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopper.cancel()
            if not starting.done():
                starting.cancel()
                await asyncio.gather(starting, return_exceptions=True)
        return _author._NoSession() if starting.cancelled() else starting.result()


class CodexAdapter(ProcessAdapter):
    async def preserve_interrupted(self, session: Any, interrupted: str) -> None:
        async with session.current._queue_lock:
            session.pending[:0] = session.current._queued
            session._save()
            session.current._queued.clear()
            session.current._save_pending()

    def read_coordinator_event(self, process: Any) -> CoordinatorEvent:
        return _read_process_event(process)

    async def run_worker(self, **kwargs: Any) -> str:
        kwargs.pop("max_turns")
        kwargs.pop("partial_base")
        return await _subagent_run._run_codex_session(**kwargs)

    async def start(
        self,
        *,
        candidates: list[list[str]],
        timeline: Any,
        model: str,
        effort: str,
        grant_env: dict[str, str],
        stop: asyncio.Event,
    ) -> AuthorProcess:
        await _seal_session.ensure_open()  # the sealed author's pod; its env is read next
        return _author._start_codex_author(timeline, model=model, effort=effort, extra_env=grant_env)


# Imports must remain static: the deployment bundles modules loaded at import time.
ADAPTERS: dict[str, EngineAdapter] = {
    "claude": ClaudeAdapter(),
    "codex": CodexAdapter(),
    # Offered to routing only when the slot is deployed with `[gemini]` (`_usage._author_engines`).
    "gemini": _gemini.GeminiAdapter(from_deploy=True, containment_proof=_gemini.descendants_contained),
}


def adapter(engine: str) -> EngineAdapter:
    try:
        return ADAPTERS[engine]
    except KeyError:
        raise ValueError(f"unknown engine: {engine}") from None


async def start_author(engine: str, **kwargs: Any) -> AuthorProcess:
    return await adapter(engine).start(**kwargs)


async def run_worker(engine: str, **kwargs: Any) -> str:
    return await adapter(engine).run_worker(**kwargs)


def read_coordinator_event(engine: str, process: Any) -> CoordinatorEvent:
    return adapter(engine).read_coordinator_event(process)
