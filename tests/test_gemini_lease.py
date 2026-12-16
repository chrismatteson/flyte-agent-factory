"""The lease heartbeat and the refresh write-back of a Gemini session, with `flyte.remote.Secret` faked."""

import threading
import time

import flyte.remote
import pytest
from connectrpc.code import Code
from connectrpc.errors import ConnectError

from flyte_agent_factory import (
    _account_lease,
    _account_safety,
    _gemini,
    _gemini_credentials,
    _gemini_secret,
    _state_bucket,
    _state_store,
    gemini_lease,
)
from tests.test_gemini_runtime import lease_held

TTL = _account_lease.GEMINI_TTL_SECONDS
LOGIN = "gemini_login_one"
STORED = "x" * 40
TOKEN = ".gemini/antigravity-cli/antigravity-oauth-token"


@pytest.fixture
def store(monkeypatch):
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"), retries=100)
    monkeypatch.setattr(_state_store, "current", lambda **kwargs: store)
    return store


class FakeSecret:
    """Stands in for `flyte.remote.Secret`: records calls, and fails the way a test says.

    It has no `delete`: a delete-then-create would raise here and show in the calls.
    """

    calls: list[tuple[str, str, bytes]] = []
    update_error: Exception | None = None
    create_error: Exception | None = None

    @classmethod
    def update(cls, name, value):
        cls.calls.append(("update", name, value))
        if cls.update_error:
            raise cls.update_error

    @classmethod
    def create(cls, name, value):
        cls.calls.append(("create", name, value))
        if cls.create_error:
            raise cls.create_error


@pytest.fixture
def secret(monkeypatch):
    monkeypatch.setattr(FakeSecret, "calls", [])
    monkeypatch.setattr(FakeSecret, "update_error", None)
    monkeypatch.setattr(FakeSecret, "create_error", None)
    monkeypatch.setattr(flyte.remote, "Secret", FakeSecret)
    return FakeSecret


@pytest.fixture
def deployed(monkeypatch, store):
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_ACCOUNT", "account-a")
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_SECRET", LOGIN)
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_LOGIN", STORED)
    monkeypatch.setenv("AGENT_FACTORY_ENV_NAME", "agent-a")


def acquire():
    """Acquire as the deployed adapter does; returns the credentials and the account id."""
    store, account, read, write = _gemini._deployed_authority()
    credentials = _gemini_credentials.acquire(store, account, read, secret_name=LOGIN)
    assert credentials is not None
    return credentials, write, store, account


def refresh(credentials, value=b"refreshed-token"):
    (credentials.home / TOKEN).write_bytes(value)


# --- heartbeat -------------------------------------------------------------------------------------


@pytest.fixture
def renewals(monkeypatch):
    calls: list[float] = []
    real = _account_lease.renew_gemini

    def spy(store, account, lease, now):
        calls.append(now)
        return real(store, account, lease, now)

    monkeypatch.setattr(_account_lease, "renew_gemini", spy)
    return calls


def wait_for(condition, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def beating(store, interval=0.01):
    """Credentials whose heartbeat runs every `interval` seconds instead of every minute."""
    lease = _account_lease.acquire_gemini(store, "account", time.time())
    assert lease
    credentials = _gemini_credentials.Credentials(
        store, "account", lease, _gemini_credentials._stage_token(b"login", "subscription"), b"login"
    )
    credentials.start_heartbeat(interval)
    return credentials


def test_the_heartbeat_renews_while_held_and_stops_on_close(store, renewals):
    credentials = beating(store)
    assert wait_for(lambda: len(renewals) >= 3)
    credentials.close(lambda: True, lambda value: None)
    assert credentials._beat_thread is not None and not credentials._beat_thread.is_alive()
    after = len(renewals)
    time.sleep(0.1)
    assert len(renewals) == after
    assert not lease_held(store, "account")


def test_the_default_heartbeat_is_a_minute_inside_the_five_minute_lease():
    assert _gemini_credentials.HEARTBEAT_SECONDS == 60
    assert _account_lease.GEMINI_TTL_SECONDS == 300


def test_a_lease_taken_over_is_noticed_by_the_heartbeat(store):
    credentials = beating(store)
    assert _account_lease.release_gemini(store, "account", credentials._lease)
    assert _account_lease.acquire_gemini(store, "account", time.time())
    assert credentials.lease_lost.wait(5)
    assert credentials.lease_unconfirmed()
    credentials.close(lambda: True, lambda value: None)


def test_a_store_failure_is_retried_not_taken_for_a_lost_lease(store, monkeypatch):
    attempts = threading.Event()
    real = _account_lease.renew_gemini
    state = {"calls": 0}

    def flaky(*args):
        state["calls"] += 1
        if state["calls"] == 1:
            raise OSError("store unavailable")
        attempts.set()
        return real(*args)

    monkeypatch.setattr(_account_lease, "renew_gemini", flaky)
    credentials = beating(store)
    assert attempts.wait(5)
    assert not credentials.lease_lost.is_set()
    credentials.close(lambda: True, lambda value: None)


# --- write-back ------------------------------------------------------------------------------------


def test_a_refreshed_login_is_saved_once_and_recorded(deployed, secret):
    credentials, write, store, _ = acquire()
    assert (credentials.home / TOKEN).read_bytes() == STORED.encode()
    refresh(credentials)
    credentials.close(lambda: True, write)
    assert secret.calls == [("update", LOGIN, b"refreshed-token")]
    assert _gemini_secret.is_stored(store, LOGIN)
    assert not lease_held(store, _account_safety.account_id("account-a"))


def test_a_secret_that_does_not_exist_is_created(deployed, secret):
    secret.update_error = ConnectError(Code.NOT_FOUND, "no such secret")
    credentials, write, *_ = acquire()
    refresh(credentials)
    credentials.close(lambda: True, write)
    assert secret.calls == [("update", LOGIN, b"refreshed-token"), ("create", LOGIN, b"refreshed-token")]


def test_an_unchanged_login_makes_no_call(deployed, secret):
    credentials, write, store, _ = acquire()
    credentials.close(lambda: True, write)
    assert secret.calls == []
    assert not _gemini_secret.is_stored(store, LOGIN)


def test_a_fenced_holder_makes_no_call(deployed, secret, capsys):
    credentials, write, store, account = acquire()
    refresh(credentials)
    # Expired and taken over by another process: the old holder must not overwrite its login.
    assert _account_lease.release_gemini(store, account, credentials._lease)
    assert _account_lease.acquire_gemini(store, account, time.time())
    credentials.close(lambda: True, write)
    assert secret.calls == []
    assert LOGIN in capsys.readouterr().err


@pytest.mark.parametrize("code", [Code.UNIMPLEMENTED, Code.UNAVAILABLE])
def test_a_failed_save_is_a_row_naming_the_secret_and_the_next_start_reseeds(deployed, secret, capsys, code):
    secret.update_error = ConnectError(code, "backend says no")
    credentials, write, store, account = acquire()
    refresh(credentials)
    credentials.close(lambda: True, write)  # no crash
    assert secret.calls == [("update", LOGIN, b"refreshed-token")]  # no retry loop
    row = capsys.readouterr().err
    assert LOGIN in row and "backend says no" in row and "refreshed-token" not in row
    assert not _gemini_secret.is_stored(store, LOGIN)
    assert not lease_held(store, account)
    # The mount is the stored login, so the next process stages that again.
    again, *_ = acquire()
    assert (again.home / TOKEN).read_bytes() == STORED.encode()
    again.close(lambda: True, write)


# --- the operator command ---------------------------------------------------------------------------


def run_lease(store, capsys, *argv, now=1000.0):
    code = gemini_lease.main(list(argv), store=store, clock=lambda: now)
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.fixture
def held(monkeypatch, store):
    """A live lease on the deployed account, taken at t=1000."""
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_ACCOUNT", "account-a")
    lease = _account_lease.acquire_gemini(store, _account_safety.account_id("account-a"), 1000)
    assert lease
    return lease


def reset_args(holder, account="account-a"):
    return ["reset", "--account", account, "--confirm-holder", holder, "--reason", "gone", "--operator", "op"]


def test_show_prints_the_holder_generation_and_expiry(store, held, capsys):
    code, out, _ = run_lease(store, capsys, "show", "--account", "account-a", now=1100)
    assert code == 0
    assert f"holder {held.holder}, generation 1, expires " in out and "(live)" in out
    code, out, _ = run_lease(store, capsys, "show", "--account", "account-a", now=1000 + TTL)
    assert code == 0 and "(expired)" in out


def test_show_says_a_free_lease_is_free(monkeypatch, store, capsys):
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_ACCOUNT", "account-a")
    code, out, _ = run_lease(store, capsys, "show", "--account", "account-a")
    assert code == 0 and out.startswith("free")


def test_reset_frees_a_live_lease_and_fences_its_holder(store, held, capsys):
    account = _account_safety.account_id("account-a")
    code, out, _ = run_lease(store, capsys, *reset_args(held.holder), now=1100)
    assert code == 0 and "Lease reset" in out
    assert not _account_lease.holds_gemini(store, account, held, 1100)
    assert not _account_lease.renew_gemini(store, account, held, 1100)
    assert _account_lease.acquire_gemini(store, account, 1100)


def test_reset_frees_an_expired_lease(store, held, capsys):
    code, out, _ = run_lease(store, capsys, *reset_args(held.holder), now=1000 + TTL + 1)
    assert code == 0 and "Lease reset" in out


@pytest.mark.parametrize("now", [1100, 1000 + TTL + 1])
def test_reset_refuses_the_wrong_holder_live_or_expired(store, held, capsys, now):
    code, out, err = run_lease(store, capsys, *reset_args("0" * 64), now=now)
    assert code == 1 and "not the one confirmed" in err and "reset" not in out.lower()
    assert _account_lease.read_gemini(store, _account_safety.account_id("account-a")).holder == held.holder


def test_reset_refuses_an_account_the_deploy_is_not_configured_with(store, held, capsys):
    code, _, err = run_lease(store, capsys, *reset_args(held.holder, account="other"))
    assert code == 2 and "not the account" in err
