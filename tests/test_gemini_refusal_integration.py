import pytest
from obstore.exceptions import BaseError as ObstoreError

from flyte_agent_factory import _account_safety, _gemini_refusal, _gemini_runtime, _state_bucket
from flyte_agent_factory._state_store import StateError
from tests.test_gemini_runtime import open_runtime


@pytest.mark.parametrize(
    "error",
    [StateError("push refused"), _account_safety.SafetyStateError("malformed"), ObstoreError("bucket down")],
    ids=["state-error", "malformed-mark", "obstore"],
)
async def test_refusal_survives_each_store_failure(monkeypatch, error):
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    session, processes = open_runtime(store, (403, "private"))

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(_account_safety, "observe", fail)
    assert await session.turn("hello") == _gemini_runtime.Outcome.DISABLED
    assert session.durable_mark_error is error
    assert processes[0].stops == 1
    assert not _account_safety.admit(store, "account-a")
    await session.close()


async def test_refusal_does_not_hide_a_bug_in_recording_it(monkeypatch):
    # Only store failures are absorbed on a refusal; a programming error propagates and fails the session.
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    session, processes = open_runtime(store, (403, "private"))

    def broken(*args, **kwargs):
        raise TypeError("bug")

    monkeypatch.setattr(_account_safety, "observe", broken)
    with pytest.raises(TypeError):
        await session.turn("hello")
    assert session.durable_mark_error is None
    assert processes[0].stops == 1


@pytest.mark.parametrize(
    "diagnostic",
    [
        (403, "secret-token"),
        (None, "PERMISSION_DENIED secret-token"),
        (None, "disabled for violation of terms of service secret-token"),
    ],
)
@pytest.mark.parametrize("allow", [False, True])
async def test_refusal_alert_and_fallback(monkeypatch, diagnostic, allow):
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    session, processes = open_runtime(store, diagnostic)
    monkeypatch.setenv("AGENT_FACTORY_ENGINE_FALLBACK", "allow" if allow else "wait")
    messages = []
    calls = []

    def notify(text, timeout):
        assert not _account_safety.admit(store, "account-a")
        messages.append(text)
        return "id"

    async def fallback():
        calls.append("claude")
        return "answer"

    result = await _gemini_refusal.turn(session, "hello", notify, {"claude": fallback})
    assert result == ("answer" if allow else None)
    assert calls == (["claude"] if allow else [])
    assert len(messages) == 1 and "secret-token" not in messages[0]
    assert processes[0].submissions == 1
    assert await session.turn("later") == _gemini_runtime.Outcome.DISABLED
    await session.close()


async def test_alert_failure_does_not_fallback(monkeypatch):
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    session, _ = open_runtime(store, (403, "private"))
    monkeypatch.setenv("AGENT_FACTORY_ENGINE_FALLBACK", "allow")

    def notify(text, timeout):
        raise OSError("notification failed")

    async def fallback():
        pytest.fail("fallback after failed alert")

    with pytest.raises(OSError):
        await _gemini_refusal.turn(session, "hello", notify, {"claude": fallback})
    assert not _account_safety.admit(store, "account-a")
    await session.close()


@pytest.mark.parametrize("allow", [False, True])
async def test_store_failure_still_alerts_and_blocks_respawn(monkeypatch, allow):
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    session, processes = open_runtime(store, (403, "private"))
    monkeypatch.setenv("AGENT_FACTORY_ENGINE_FALLBACK", "allow" if allow else "wait")

    def fail(*args, **kwargs):
        raise OSError("store failed")

    monkeypatch.setattr(_account_safety, "observe", fail)
    messages = []

    def notify(text, timeout):
        messages.append(text)
        return "id"

    calls = []

    async def fallback():
        calls.append("claude")
        return "answer"

    # The durable write fails, but the refusal must still alert the owner, hand off per ENGINE_FALLBACK and
    # stop this pod's account.
    result = await _gemini_refusal.turn(session, "hello", notify, {"claude": fallback})
    assert result == ("answer" if allow else None)
    assert calls == (["claude"] if allow else [])
    assert len(messages) == 1 and "private" not in messages[0]
    assert isinstance(session.durable_mark_error, OSError)
    assert processes[0].stops == 1
    assert not _account_safety.admit(store, "account-a")
    assert await session.turn("later") == _gemini_runtime.Outcome.DISABLED
    assert processes[0].submissions == 1
    await session.close()
    assert open_runtime(store)[0] is None


async def test_store_failure_on_non_refusal_still_fails_the_session(monkeypatch):
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    session, processes = open_runtime(store, (429, "private"))

    def fail(*args, **kwargs):
        raise OSError("store failed")

    monkeypatch.setattr(_account_safety, "observe", fail)
    with pytest.raises(OSError):
        await session.turn("hello")
    assert processes[0].stops == 1


@pytest.mark.parametrize(
    "diagnostic",
    [
        (403, "secret-token"),
        (None, "PERMISSION_DENIED secret-token"),
        (None, "Terms of Service refusal secret-token"),
    ],
)
async def test_refusal_reaches_owner_through_triaged_bridge(tmp_path, monkeypatch, diagnostic):
    import asyncio

    from flyte_agent_factory import _bridge, _judgement
    from tests._wait import wait_for

    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    session, _ = open_runtime(store, diagnostic)
    monkeypatch.setenv("AGENT_FACTORY_WORKSPACE", str(tmp_path))
    bridge = _bridge.Bridge(tmp_path / "bridge")
    opened = []
    answer: asyncio.Future[str] = asyncio.Future()

    class Condition:
        name = "ask-a0-001"

        class wait:
            @staticmethod
            async def aio():
                return await answer

    async def open_condition(*args, **kwargs):
        opened.append(kwargs["prompt"])
        return Condition, 1

    async def judge(request):
        return _judgement.Judgement(klass="engineering", decision="Ignore", reasoning="No owner needed")

    monkeypatch.setattr(_bridge, "open_condition", open_condition)
    bridge.judge = judge
    await _gemini_refusal.turn(session, "hello", bridge.notify_owner, {})
    bridge._scan()
    await wait_for(lambda: opened or not bridge._pending)
    assert opened == [_gemini_refusal.DISABLED_ALERT]
    assert "secret-token" not in opened[0]
    assert not _account_safety.admit(store, "account-a")
    bridge._scan()
    assert len(opened) == 1
    answer.set_result("acknowledged")
    await asyncio.gather(*bridge._pending)
    [late] = list((tmp_path / _bridge.INBOX_SUBDIR).glob("late-*.md"))
    assert "acknowledged" in late.read_text()
    await session.close()
