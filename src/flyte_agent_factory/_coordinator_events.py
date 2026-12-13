"""Normalized observations shared by coordinator process readers."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol


@dataclass(frozen=True)
class UsageLimitSnapshot:
    """Latest refusal; hit_at is monotonic seconds, seen_wall is Unix seconds."""

    hit_at: float | None = None
    seen_wall: float | None = None
    text: str = ""
    usage: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class StreamEvent:
    """An output message or a usage refusal observed by a reader."""

    kind: Literal["output", "limit"]
    text: str = ""
    limit: UsageLimitSnapshot = field(default_factory=UsageLimitSnapshot)


class CoordinatorEventSink:
    """Retain only the latest limit for the coordinator's existing polling loop."""

    def __init__(self) -> None:
        # A queue would retain output between polls; the coordinator needs only the latest refusal.
        self.limit = UsageLimitSnapshot()

    def __call__(self, event: StreamEvent) -> None:
        if event.kind == "limit":
            self.limit = replace(event.limit, usage=dict(event.limit.usage))


class EventSource(Protocol):
    """A process that can publish normalized observations."""

    def set_event_sink(self, sink: Callable[[StreamEvent], None]) -> None: ...


def publish(
    sink: CoordinatorEventSink, observer: Callable[[StreamEvent], None] | None, event: StreamEvent
) -> None:
    """Deliver synchronously; this polling sink is not an asynchronous event stream."""
    sink(event)
    if observer is not None:
        observer(event)


@dataclass(frozen=True)
class CoordinatorEvent:
    """Coordinator-visible state reported by an engine."""

    limit: UsageLimitSnapshot = field(default_factory=UsageLimitSnapshot)
    refusal: Literal["disabled", "bad_credential"] | None = None


def _read_process_event(process: Any) -> CoordinatorEvent:
    # The existing Claude and Codex processes expose the same refusal state, including
    # the optional fields absent from older process implementations.
    usage = getattr(process, "usage", None)
    sink = getattr(process, "event_sink", None)
    hit = getattr(process, "limit_hit_at", None)
    if isinstance(sink, CoordinatorEventSink) and sink.limit.hit_at == hit and hit is not None:
        return CoordinatorEvent(
            limit=UsageLimitSnapshot(
                hit_at=hit,
                seen_wall=sink.limit.seen_wall,
                text=sink.limit.text,
                usage=dict(usage) if isinstance(usage, Mapping) else {},
            )
        )
    return CoordinatorEvent(
        limit=UsageLimitSnapshot(
            hit_at=getattr(process, "limit_hit_at", None),
            seen_wall=getattr(process, "limit_seen_wall", None),
            text=getattr(process, "limit_text", ""),
            usage=dict(usage) if isinstance(usage, Mapping) else {},
        )
    )
