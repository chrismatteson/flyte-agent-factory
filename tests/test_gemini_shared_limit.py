import time

import pytest

from flyte_agent_factory import (
    _account_safety,
    _gemini_runtime,
    _state_bucket,
    _state_store,
    _subagent_run,
    _timeline,
    _usage,
)


@pytest.mark.asyncio
async def test_direct_meter_reads_shared_gemini_limit(monkeypatch):
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    monkeypatch.setattr(_state_store, "current", lambda: store)
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_ACCOUNT", "account-a")
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_SECRET", "ns/name/key")
    monkeypatch.setattr(_subagent_run, "_direct_meters", None)
    _account_safety.observe(store, _account_safety.account_id("account-a"), status=429, diagnostic="")
    meters = await _subagent_run._read_direct_meters()
    assert meters["gemini"] is not None
    assert meters["gemini"].limited_until == _account_safety.limited_until(
        store, _account_safety.account_id("account-a")
    )


def test_shared_limit_prevents_session_open():
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    _account_safety.observe(store, "account-a", status=429, diagnostic="")
    session = _gemini_runtime.open_session(
        store,
        "account-a",
        lambda: b"secret",
        lambda _: None,
        lambda *_: pytest.fail("process created"),
        lambda _: True,
    )
    assert session is None


def test_shared_meter_expires(monkeypatch):
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    monkeypatch.setattr(_state_store, "current", lambda: store)
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_ACCOUNT", "account-a")
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_SECRET", "ns/name/key")
    _account_safety.observe(
        store, _account_safety.account_id("account-a"), status=429, diagnostic="", now=time.time() - 10000
    )
    assert _usage._gemini_shared_meter() is None


@pytest.mark.asyncio
async def test_regular_refresh_imports_shared_limit(monkeypatch, tmp_path):
    from flyte_agent_factory import _meter

    shared = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    monkeypatch.setattr(_state_store, "current", lambda: shared)
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_ACCOUNT", "account-a")
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_SECRET", "ns/name/key")
    monkeypatch.setattr(_usage, "_meters", _meter.MeterStore(tmp_path))
    _account_safety.observe(shared, _account_safety.account_id("account-a"), status=429)
    await _usage._read_meters(_timeline._Timeline())
    meter = _usage._child_meter("gemini")
    assert meter is not None
    assert meter.limited_until == _account_safety.limited_until(
        shared, _account_safety.account_id("account-a")
    )


def test_gemini_author_meter_does_not_use_codex_account(monkeypatch, tmp_path):
    from flyte_agent_factory import _author, _meter, _session_config

    monkeypatch.setattr(_session_config, "CODEX_TOKEN_SECRET", "codex_token")
    monkeypatch.setattr(_session_config, "_codex_account", lambda: "codex-account")
    meters = _meter.MeterStore(tmp_path)
    monkeypatch.setattr(_usage, "_meters", meters)
    meters.note_limit("codex", time.time() + 3600, "codex-account")
    assert _author._author_account("gemini") != "codex-account"
