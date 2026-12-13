from types import SimpleNamespace

import pytest

from flyte_agent_factory import _coordinator_events, _engine


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_adapters_report_coordinator_limit(engine):
    process = SimpleNamespace(
        limit_hit_at=12.0, limit_seen_wall=100.0, limit_text="resets soon", usage={"input_tokens": 17.0}
    )
    event = _engine.read_coordinator_event(engine, process)
    assert event.limit.hit_at == 12.0
    assert event.limit.seen_wall == 100.0
    assert event.limit.text == "resets soon"
    assert event.limit.usage == {"input_tokens": 17.0}


def test_coordinator_consumer_accepts_a_third_adapter(monkeypatch):
    class ThirdAdapter:
        def read_coordinator_event(self, process):
            return _coordinator_events.CoordinatorEvent(
                limit=_coordinator_events.UsageLimitSnapshot(hit_at=process.refused)
            )

    monkeypatch.setitem(_engine.ADAPTERS, "third", ThirdAdapter())
    event = _engine.read_coordinator_event("third", SimpleNamespace(refused=42.0))
    assert event.limit.hit_at == 42.0
    assert event.limit.text == ""


@pytest.mark.parametrize("usage", [None, 7, "unavailable", [1, 2]])
@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_adapters_ignore_non_mapping_usage(engine, usage):
    event = _engine.read_coordinator_event(engine, SimpleNamespace(limit_hit_at=12.0, usage=usage))
    assert event.limit.hit_at == 12.0
    assert event.limit.usage == {}


def test_publish_retains_limit_and_propagates_observer_exception():
    sink = _coordinator_events.CoordinatorEventSink()
    event = _coordinator_events.StreamEvent(
        kind="limit", limit=_coordinator_events.UsageLimitSnapshot(hit_at=42.0)
    )
    failure = ValueError("sensitive observer content")

    def observer(received):
        assert received is event
        raise failure

    with pytest.raises(ValueError) as raised:
        _coordinator_events.publish(sink, observer, event)
    assert raised.value is failure
    assert sink.limit.hit_at == 42.0
