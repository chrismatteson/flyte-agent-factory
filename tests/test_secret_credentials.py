import base64
import shutil
import threading
from types import SimpleNamespace
from typing import Any, cast

import pytest

from flyte_agent_factory import (
    _gemini,
    _gemini_coordinator,
    _gemini_credentials,
    _gemini_runtime,
    _secret_credentials,
)
from flyte_agent_factory._secret_account_lease import AccountBusy, LeaseError
from flyte_agent_factory._secret_operation_journal import Journal
from flyte_agent_factory._state_store import Store
from tests.test_secret_account_lease import FakeAPI, enc, lease
from tests.test_secret_operation_journal import op
from tests.test_secret_operation_journal import stores as stores


def test_lifecycle(stores):
    machine = lease(FakeAPI())
    journal = Journal(stores[0], cluster="a" * 64)
    credential = _secret_credentials.acquire(journal, op(), machine)
    token = credential.home / ".gemini/antigravity-cli/antigravity-oauth-token"
    token.write_bytes(b"refreshed")
    credential.close(lambda: True, lambda: True)
    assert machine.read().state == "free"
    assert machine.read().value == b"refreshed"
    assert not credential.home.exists()


@pytest.mark.parametrize("drained,contained", [(False, True), (True, False)])
def test_missing_proof_keeps_lease(stores, drained, contained):
    machine = lease(FakeAPI())
    credential = _secret_credentials.acquire(Journal(stores[0], cluster="a" * 64), op(), machine)
    with pytest.raises(LeaseError):
        credential.close(lambda: drained, lambda: contained)
    assert machine.read().state != "free"
    assert credential.home.exists()


def test_invalid_readback_keeps_lease(stores):
    machine = lease(FakeAPI())
    credential = _secret_credentials.acquire(Journal(stores[0], cluster="a" * 64), op(), machine)
    (credential.home / ".gemini/antigravity-cli/antigravity-oauth-token").write_bytes(b"")
    with pytest.raises(ValueError):
        credential.close(lambda: True, lambda: True)
    assert machine.read().state == "cleaning"


def test_concurrent_close_rejected(stores):
    machine = lease(FakeAPI())
    credential = _secret_credentials.acquire(Journal(stores[0], cluster="a" * 64), op(), machine)
    entered, proceed = threading.Event(), threading.Event()

    def drained():
        entered.set()
        assert proceed.wait(60)
        return True

    thread = threading.Thread(target=lambda: credential.close(drained, lambda: True))
    thread.start()
    assert entered.wait(60)
    with pytest.raises(LeaseError):
        credential.close(lambda: True, lambda: True)
    proceed.set()
    thread.join(60)
    assert not thread.is_alive()


def test_lost_acquire_response_does_not_stage(stores, monkeypatch):
    api = FakeAPI()
    api.lose_response = True
    machine = lease(api)
    journal = Journal(stores[0], cluster="a" * 64)
    monkeypatch.setattr(_gemini_credentials, "_stage_token", lambda _: pytest.fail("staged"))
    with pytest.raises(LeaseError):
        _secret_credentials.acquire(journal, op(), machine)
    assert machine.read().state == "held"
    assert len(journal.pending()) == 1


def test_cleanup_failure_keeps_lease(stores, monkeypatch):
    machine = lease(FakeAPI())
    credential = _secret_credentials.acquire(Journal(stores[0], cluster="a" * 64), op(), machine)

    original = shutil.rmtree

    def fail(path, *args, **kwargs):
        if path == credential.home:
            raise OSError("cleanup failed")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", fail)
    with pytest.raises(LeaseError):
        credential.close(lambda: True, lambda: True)
    assert machine.read().state == "cleaning"
    assert credential.home.exists()


def test_concurrent_acquisition(stores):
    machine = lease(FakeAPI())
    account = op()
    barrier = threading.Barrier(2)
    outcomes: list[_secret_credentials.Credentials | None] = []

    def acquire(store):
        barrier.wait()
        try:
            outcomes.append(_secret_credentials.acquire(Journal(store, cluster="a" * 64), account, machine))
        except (LeaseError, RuntimeError):
            outcomes.append(None)

    threads = [threading.Thread(target=acquire, args=(store,)) for store in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
        assert not thread.is_alive()
    winners = [result for result in outcomes if result is not None]
    assert len(winners) == 1
    winners[0].close(lambda: True, lambda: True)


def test_lost_release_response_requires_recovery(stores):
    class LostRelease(FakeAPI):
        def patch_namespaced_secret(self, name, namespace, body, *, _content_type):
            if body[2]["value"] == enc("free"):
                self.lose_response = True
            return super().patch_namespaced_secret(name, namespace, body, _content_type=_content_type)

    machine = lease(LostRelease())
    journal = Journal(stores[0], cluster="a" * 64)
    credential = _secret_credentials.acquire(journal, op(), machine)
    with pytest.raises(LeaseError):
        credential.close(lambda: True, lambda: True)
    assert machine.read().state == "free"
    assert any(record.transition == "release" for record in journal.pending())
    with pytest.raises(LeaseError):
        credential.close(lambda: True, lambda: True)


@pytest.mark.parametrize(
    "failure", ["after_read", "persist_before", "persist_after", "remove_after", "release_before"]
)
def test_interrupted_close_preserves_refresh_and_exclusion(stores, monkeypatch, failure):
    api = FakeAPI()
    machine = lease(api)
    journal = Journal(stores[0], cluster="a" * 64)
    account = op()
    credential = _secret_credentials.acquire(journal, account, machine)
    token = credential.home / ".gemini/antigravity-cli/antigravity-oauth-token"
    token.write_bytes(b"refreshed")
    original_read = _gemini_credentials._read_token
    original_change = machine._change
    original_remove = shutil.rmtree

    def read(home):
        value = original_read(home)
        if failure == "after_read":
            raise RuntimeError("crash")
        return value

    def change(snapshot, state, holder, value, operation):
        is_persist = snapshot.state == "cleaning" and state == "cleaning"
        if (is_persist and failure == "persist_before") or (state == "free" and failure == "release_before"):
            raise RuntimeError("crash")
        result = original_change(snapshot, state, holder, value, operation)
        if is_persist and failure == "persist_after":
            raise RuntimeError("crash")
        return result

    def remove(path, *args, **kwargs):
        result = original_remove(path, *args, **kwargs)
        if path == credential.home and failure == "remove_after":
            raise RuntimeError("crash")
        return result

    monkeypatch.setattr(_gemini_credentials, "_read_token", read)
    monkeypatch.setattr(machine, "_change", change)
    monkeypatch.setattr(shutil, "rmtree", remove)
    with pytest.raises(RuntimeError, match="crash"):
        credential.close(lambda: True, lambda: True)
    observed = machine.read()
    assert observed.state == "cleaning"
    if credential.home.exists():
        assert token.read_bytes() == b"refreshed"
    else:
        assert observed.value == b"refreshed"
    with pytest.raises((LeaseError, RuntimeError)):
        _secret_credentials.acquire(Journal(stores[1], cluster="a" * 64), account, machine)
    with pytest.raises(LeaseError):
        credential.close(lambda: True, lambda: True)


def test_persist_confirmation_failure_keeps_home_and_blocks_restart(stores):
    class FailConfirmation:
        atomic_multi_key_transactions = True

        def __init__(self, store):
            self.store = store
            self.advances = 0

        def transact(self, decide, message):
            if message == "advance secret finish":
                self.advances += 1
                if self.advances == 4:
                    raise OSError("confirmation unavailable")
            return self.store.transact(decide, message)

    machine = lease(FakeAPI())
    account = op()
    journal = Journal(stores[0], cluster="a" * 64)
    credential = _secret_credentials.acquire(journal, account, machine)
    token = credential.home / ".gemini/antigravity-cli/antigravity-oauth-token"
    token.write_bytes(b"refreshed")
    credential._journal = Journal(cast(Store, FailConfirmation(stores[0])), cluster="a" * 64)
    with pytest.raises(LeaseError):
        credential.close(lambda: True, lambda: True)
    assert credential.home.exists()
    assert machine.read().state == "cleaning"
    assert machine.read().value == b"refreshed"
    restarted = Journal(stores[1], cluster="a" * 64)
    assert any(record.transition == "persist" for record in restarted.pending())
    with pytest.raises((LeaseError, RuntimeError)):
        _secret_credentials.acquire(restarted, account, machine)
    snapshot = stores[1].snapshot(fresh=True)
    assert all(b"refreshed" not in snapshot.read(key) for key in snapshot.list())


LOGIN = "login-token-SECRET-xyz"
TOKEN_PATH = ".gemini/antigravity-cli/antigravity-oauth-token"


def _placeholder_lease(value=b"slot-login"):
    api = FakeAPI()
    api.secret["data"]["credential"] = base64.b64encode(value).decode()
    return lease(api)


def test_placeholder_is_seeded_from_slot_login(stores):
    machine = _placeholder_lease()
    credential = _secret_credentials.acquire(
        Journal(stores[0], cluster="a" * 64), op(), machine, env={"AGENT_FACTORY_GEMINI_LOGIN": LOGIN}
    )
    assert (credential.home / TOKEN_PATH).read_bytes() == LOGIN.encode()
    credential.close(lambda: True, lambda: True)
    assert machine.read().state == "free"
    assert machine.read().value == LOGIN.encode()


def test_real_secret_value_beats_slot_login(stores):
    machine = _placeholder_lease(b"real-token")
    credential = _secret_credentials.acquire(
        Journal(stores[0], cluster="a" * 64), op(), machine, env={"AGENT_FACTORY_GEMINI_LOGIN": LOGIN}
    )
    assert (credential.home / TOKEN_PATH).read_bytes() == b"real-token"
    credential.close(lambda: True, lambda: True)
    assert machine.read().value == b"real-token"


@pytest.mark.parametrize("env", [{}, {"AGENT_FACTORY_GEMINI_LOGIN": "  "}])
def test_placeholder_without_slot_login_is_refused(stores, env):
    machine = _placeholder_lease()
    journal = Journal(stores[0], cluster="a" * 64)
    with pytest.raises(LeaseError, match="gemini_login"):
        _secret_credentials.acquire(journal, op(), machine, env=env)
    assert machine.read().state == "free"
    assert journal.pending() == []


def test_placeholder_in_api_key_mode_is_refused_not_substituted(stores):
    machine = _placeholder_lease()
    env = {"AGENT_FACTORY_GEMINI_LOGIN": LOGIN, "AGENT_FACTORY_GEMINI_MODE": "api_key"}
    with pytest.raises(LeaseError, match="gemini_login") as raised:
        _secret_credentials.acquire(Journal(stores[0], cluster="a" * 64), op(), machine, env=env)
    assert LOGIN not in str(raised.value)
    assert machine.read().state == "free"
    assert machine.read().value == b"slot-login"


def test_slot_login_never_appears_in_errors_or_reprs(stores, monkeypatch):
    machine = _placeholder_lease()
    journal = Journal(stores[0], cluster="a" * 64)
    env = {
        "AGENT_FACTORY_GEMINI_LOGIN": LOGIN,
        "AGENT_FACTORY_GEMINI_MODE": "adc",
        "AGENT_FACTORY_GEMINI_PROJECT": "demo-project",
        "AGENT_FACTORY_GEMINI_LOCATION": "us-central1",
    }
    with pytest.raises(LeaseError) as raised:
        _secret_credentials.acquire(journal, op(), machine, env=env)
    assert LOGIN not in str(raised.value) and LOGIN not in repr(raised.value)
    credential = _secret_credentials.acquire(
        journal, op(), machine, env={"AGENT_FACTORY_GEMINI_LOGIN": LOGIN}
    )
    assert LOGIN not in repr(credential) and LOGIN not in repr(credential._held)
    credential.close(lambda: True, lambda: True)


def test_a_held_account_is_account_busy_at_both_raise_sites_and_the_coordinator_waits(stores):
    machine = lease(FakeAPI())
    held = _secret_credentials.acquire(Journal(stores[0], cluster="a" * 64), op(), machine)
    rows: list[tuple[str, str]] = []
    timeline = cast(Any, SimpleNamespace(row=lambda icon, text: rows.append((icon, text))))
    with pytest.raises(AccountBusy, match="Account is not free") as from_credentials:
        _secret_credentials.acquire(Journal(stores[0], cluster="a" * 64), op(), machine)
    with pytest.raises(AccountBusy, match="Account is not free") as from_lease:
        machine.acquire(machine.read())
    assert held.home.exists()
    for busy in (from_credentials.value, from_lease.value):
        refusal = _gemini_coordinator.classify_refusal(busy, "gemini", timeline)
        assert isinstance(refusal, _gemini.GeminiAccountBusy)
    # A lease failure that is not the account being held stays a login-style failure, not a wait.
    other = _gemini_coordinator.classify_refusal(LeaseError("Invalid snapshot"), "gemini", timeline)
    assert other is not None and not isinstance(other, _gemini.GeminiAccountBusy)
    assert other.outcome == _gemini_runtime.Outcome.LEASE_LOST
    # The message is part of the contract with operators and logs: it stays as it was.
    assert str(AccountBusy()) == "Account is not free"
