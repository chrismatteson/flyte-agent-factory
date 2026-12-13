"""A Gemini worker that fails still has its call reported to the parent, and its error reads cleanly."""

from __future__ import annotations

import json

import flyte.report
import pytest

from flyte_agent_factory import _engine, _usage, agent
from tests.test_delegate_limit import _no_pins as _no_pins
from tests.test_delegate_limit import limited_claude as limited_claude
from tests.test_delegate_limit import worker_tree as worker_tree


def failed_worker_error() -> RuntimeError:
    # Written out, not built by `_gemini_turns`: this is the contract `agent.subagent` reads.
    record = {
        "engine": "gemini",
        "requested_models": ["carbon"],
        "models": ["carbon"],
        "status": "ERROR",
        "agy_response": "model carbon is gone",
    }
    return RuntimeError(
        "Gemini worker failed: gemini turn: model carbon is gone"
        + f"{_usage._USAGE_MARK}{json.dumps(record)}-->"
    )


@pytest.mark.parametrize("routed", [True, False])
async def test_a_failed_gemini_call_is_reported_with_a_route_and_the_error_has_no_trailer(
    limited_claude, worker_tree, monkeypatch, routed
):
    reports: list[str] = []

    async def report(text, **kwargs):
        reports.append(text)

    async def fail(engine, **kwargs):
        raise failed_worker_error()

    async def route(role, engine, model, effort, *, hard_pin):
        return "gemini", "carbon", "low", {"role": role, "engine": "gemini"}

    monkeypatch.setattr(flyte.report.log, "aio", report)
    monkeypatch.setattr(_engine, "run_worker", fail)
    monkeypatch.setattr("flyte_agent_factory._subagent_run._route_direct_subagent", route)
    with pytest.raises(RuntimeError, match="Gemini worker failed") as raised:
        await agent.subagent.func(
            brief="b", workdir=limited_claude.workdir, engine="gemini", routed=routed, role="dev"
        )

    assert "factory-usage" not in str(raised.value)
    assert "model carbon is gone" in str(raised.value)
    # An unrouted call also reports its route before it runs; the failed call's report is the last.
    usage = [text for text in reports if text.startswith(_usage._USAGE_MARK)][-1]
    record = json.loads(usage.removeprefix(_usage._USAGE_MARK).removesuffix("-->"))
    assert record["engine"] == "gemini" and record["requested_models"] == ["carbon"]
    assert record["agy_response"] == "model carbon is gone"
    assert record["route"]["engine"] == "gemini"
