"""A failed Gemini turn naming a refusal in any output shape stops the account."""

import asyncio
import json

import pytest

from flyte_agent_factory import _account_safety, _gemini_runtime
from flyte_agent_factory._gemini import _leaf_diagnostics
from tests.test_gemini_hardening import (
    Outcome,
    event,
    isolated_state,  # noqa: F401 -- autouse fixture, imported so it applies here
    memory_store,
    run_session,
)

FAILED_SHAPES = [
    pytest.param(
        json.dumps({"type": "error", "code": 403, "status": "PERMISSION_DENIED"}) + "\n", id="type-error"
    ),
    pytest.param(event({"status": "ERROR", "finished_reason": "PERMISSION_DENIED"}), id="finished-reason"),
    pytest.param(
        event({"status": "ERROR", "error_code": 403, "details": "PERMISSION_DENIED"}), id="error-code-details"
    ),
    pytest.param(json.dumps({"event": "message", "data": {"error": {"code": 403}}}) + "\n", id="nested-data"),
    pytest.param('"Error 403: PERMISSION_DENIED"\n', id="quoted-stdout-line"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("stdout", FAILED_SHAPES)
async def test_failed_turn_shape_stops_the_account(tmp_path, stdout):
    store = memory_store()
    runtime = await run_session(tmp_path, store, stdout=stdout)
    assert await asyncio.wait_for(runtime.turn("first"), 10) == Outcome.DISABLED
    assert not _account_safety.admit(store, "account-a")
    assert await runtime.turn("later") == Outcome.DISABLED
    assert (tmp_path / "spawns").read_text().splitlines() == ["spawn"]
    await runtime.close()


@pytest.mark.asyncio
async def test_success_turn_mentioning_403_does_not_stop_the_account(tmp_path):
    store = memory_store()
    runtime = await run_session(
        tmp_path,
        store,
        stdout=event(
            {"status": "SUCCESS", "response": "A 403 PERMISSION_DENIED means the role lacks access"}
        ),
        code=0,
    )
    assert await asyncio.wait_for(runtime.turn("first"), 10) == _gemini_runtime.Outcome.OK
    assert _account_safety.admit(store, "account-a")
    await runtime.close()


def test_leaf_scan_is_bounded_and_ignores_booleans():
    deep: object = "403"
    for _ in range(50):
        deep = {"a": deep}
    assert _leaf_diagnostics(deep) == []
    assert _leaf_diagnostics({"ok": True, "n": 1}) == []
