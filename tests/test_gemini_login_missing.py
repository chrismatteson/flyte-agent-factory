"""A missing Gemini login fails only Gemini-pinned launches and turns; it never blocks a deploy or a slot."""

import stat
from types import SimpleNamespace

import flyte.remote
import pytest
from connectrpc.code import Code
from connectrpc.errors import ConnectError

from flyte_agent_factory import (
    _account_safety,
    _deploy_child,
    _factory,
    _factory_base,
    _gemini_login,
    _gemini_secret,
    _profile,
    _session_config,
    _state_bucket,
    _state_store,
)

LOGIN = "gemini_login_one"
PIN = {"AGENT_FACTORY_COORDINATOR_ENGINE": "gemini"}
MESSAGE = (
    "Gemini login missing for slot {slot}: secret gemini_login_one holds no login. "
    "Run factory-setup.gemini_bootstrap_login (secret_name=gemini_login_one)."
)


class FakeSecrets:
    """`flyte.remote.Secret` over a dict: create refuses an existing name, update refuses a missing one."""

    values: dict[str, str | bytes] = {}
    calls: list[str] = []

    @classmethod
    def create(cls, name, value):
        cls.calls.append(f"create {name}")
        if name in cls.values:
            raise ConnectError(Code.ALREADY_EXISTS, "exists")
        cls.values[name] = value

    @classmethod
    def update(cls, name, value):
        cls.calls.append(f"update {name}")
        if name not in cls.values:
            raise ConnectError(Code.NOT_FOUND, "no such secret")
        cls.values[name] = value

    @classmethod
    def get(cls, name):
        if name not in cls.values:
            raise ConnectError(Code.NOT_FOUND, "no such secret")
        return name


@pytest.fixture
def secrets(monkeypatch):
    monkeypatch.setattr(FakeSecrets, "values", {})
    monkeypatch.setattr(FakeSecrets, "calls", [])
    monkeypatch.setattr(flyte.remote, "Secret", FakeSecrets)
    return FakeSecrets


@pytest.fixture
def store(monkeypatch):
    store = _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))
    monkeypatch.setattr(_state_store, "current", lambda **kwargs: store)
    return store


@pytest.fixture
def profile(monkeypatch, store):
    text = _factory_base.PROFILE.text.replace("[[slots]]", f'[[slots]]\ngemini_login = "{LOGIN}"', 1)
    configured = _profile.parse(text + '\n[gemini]\naccount = "account-a"\n')
    monkeypatch.setattr(_factory_base, "PROFILE", configured)
    return configured


# --- the deploy -------------------------------------------------------------------------------------


def test_the_deploy_check_provisions_the_placeholder_and_does_not_report_the_login_missing(
    profile, secrets, monkeypatch
):
    monkeypatch.setattr(_deploy_child, "_list_existing_secrets", lambda *args: set())
    _deploy_child.provision_gemini_logins(profile, "p", "d")
    assert secrets.values == {LOGIN: _gemini_secret.PLACEHOLDER}
    needed = {profile.slots[0].env: [LOGIN, "other_secret"]}
    # Whatever the listing says, the login is not what the deploy waits on; another missing secret still is.
    assert _deploy_child.find_missing_secrets(profile, needed, "p", "d") == {
        "other_secret": [profile.slots[0].env]
    }


def test_a_stored_login_is_never_overwritten_by_the_placeholder(profile, secrets, monkeypatch):
    secrets.values[LOGIN] = "the stored login"
    # Listed: nothing is attempted. Not listed (a stale or failed listing): create is refused, value stays.
    monkeypatch.setattr(_deploy_child, "_list_existing_secrets", lambda *args: {LOGIN})
    _deploy_child.provision_gemini_logins(profile, "p", "d")
    assert secrets.calls == []
    monkeypatch.setattr(_deploy_child, "_list_existing_secrets", lambda *args: set())
    _deploy_child.provision_gemini_logins(profile, "p", "d")
    assert secrets.values[LOGIN] == "the stored login"
    assert all(call.startswith("create") for call in secrets.calls)


def test_a_failed_listing_or_creation_does_not_block_the_deploy_check(profile, secrets, monkeypatch):
    def fail(*args):
        raise OSError("listing failed")

    monkeypatch.setattr(_deploy_child, "_list_existing_secrets", fail)
    monkeypatch.setattr(
        FakeSecrets, "create", classmethod(lambda cls, name, value: (_ for _ in ()).throw(OSError("denied")))
    )
    _deploy_child.provision_gemini_logins(profile, "p", "d")  # reports on stderr, does not raise


def test_a_login_that_could_not_be_provisioned_is_reported_missing_with_why(profile, secrets, monkeypatch):
    monkeypatch.setattr(_deploy_child, "_list_existing_secrets", lambda *args: set())
    monkeypatch.setattr(
        FakeSecrets, "create", classmethod(lambda cls, name, value: (_ for _ in ()).throw(OSError("denied")))
    )
    unprovisioned = _deploy_child.provision_gemini_logins(profile, "p", "d")
    assert unprovisioned == {LOGIN: "OSError: denied"}
    env = profile.slots[0].env
    # A pod that mounts a missing secret cannot start: the deploy waits rather than deploying one.
    missing = _deploy_child.find_missing_secrets(profile, {env: [LOGIN]}, "p", "d", unprovisioned)
    assert missing == {LOGIN: [env]}
    message = _deploy_child._describe_missing_secrets(missing, "p", "d", unprovisioned)
    assert f"placeholder for {LOGIN} could not be created (OSError: denied)" in message


def test_a_login_that_exists_is_not_reported_missing_even_if_nothing_was_provisioned(
    profile, secrets, monkeypatch
):
    monkeypatch.setattr(_deploy_child, "_list_existing_secrets", lambda *args: {LOGIN})
    assert _deploy_child.provision_gemini_logins(profile, "p", "d") == {}
    assert _deploy_child.find_missing_secrets(profile, {profile.slots[0].env: [LOGIN]}, "p", "d", {}) == {}


def test_the_hand_deploy_names_the_secret_it_could_not_create(secrets, monkeypatch):
    from flyte_agent_factory import _deploy

    monkeypatch.setattr(
        FakeSecrets, "create", classmethod(lambda cls, name, value: (_ for _ in ()).throw(OSError("denied")))
    )
    # The step the slots child runs before it deploys, run on its own: it must not be a bare traceback.
    start = _deploy.SLOTS_CHILD.index("if not dry and agent._PROFILE_SLOT")
    step = _deploy.SLOTS_CHILD[start : _deploy.SLOTS_CHILD.index("deployments = ", start)]
    namespace = {
        "dry": False,
        "agent": SimpleNamespace(_PROFILE_SLOT=SimpleNamespace(gemini_login=LOGIN)),
    }
    with pytest.raises(SystemExit) as failed:
        exec(step, namespace)
    assert LOGIN in str(failed.value) and "OSError: denied" in str(failed.value)
    assert "Traceback" not in str(failed.value)


# --- launch -----------------------------------------------------------------------------------------


def test_a_gemini_pinned_launch_with_no_stored_login_is_refused_with_the_clear_message(profile):
    with pytest.raises(ValueError) as refused:
        _factory._check_author_pin(PIN)
    assert str(refused.value) == MESSAGE.format(slot=profile.slots[0].env)


def test_a_non_gemini_launch_on_the_same_slot_is_not_refused(profile):
    _factory._check_author_pin({"AGENT_FACTORY_COORDINATOR_ENGINE": "claude"})
    _factory._check_author_pin({})


def test_a_pin_on_any_role_is_refused_too(profile):
    with pytest.raises(ValueError, match="Gemini login missing"):
        _factory._check_author_pin({"AGENT_FACTORY_JUDGE_ENGINE": "gemini"})


def test_the_stored_record_lets_the_launch_through(profile, store):
    _gemini_secret.mark_stored(store, LOGIN, "test")
    _factory._check_author_pin(PIN)


def test_launch_on_slot_refuses_a_gemini_launch_without_a_stored_login(profile):
    slot = profile.slots[0].task
    with pytest.raises(ValueError) as refused:
        _factory.launch_on_slot(slot, "brief", "valid-name", policy=PIN, engine="gemini")
    assert str(refused.value) == MESSAGE.format(slot=profile.slots[0].env)
    # The engine the router admitted the launch for counts even when the policy names no pin.
    with pytest.raises(ValueError, match="Gemini login missing"):
        _factory.launch_on_slot(slot, "brief", "valid-name", engine="gemini")


def test_a_claude_launch_on_the_same_slot_is_not_refused(profile, monkeypatch):
    class Reached(Exception):
        pass

    def reached(*args, **kwargs):
        raise Reached

    # Past the login check is the lookup of the slot's task: it is reached, so nothing refused the launch.
    monkeypatch.setattr(flyte.remote.Task, "get", reached)
    with pytest.raises(Reached):
        _factory.launch_on_slot(profile.slots[0].task, "brief", "valid-name", engine="claude")


def test_a_slot_with_no_login_configured_says_to_configure_one(profile, monkeypatch):
    bare = _profile.parse(profile.text.replace(f'gemini_login = "{LOGIN}"\n', "", 1))
    monkeypatch.setattr(_factory_base, "PROFILE", bare)
    with pytest.raises(ValueError, match=r"names no gemini_login secret.*gemini_bootstrap_login"):
        _factory._check_author_pin(PIN)


# --- storing the login ------------------------------------------------------------------------------


async def test_storing_the_login_updates_then_creates_and_records_it(secrets, store):
    await _gemini_login.store_login(LOGIN, "login-one")
    assert secrets.calls == [f"update {LOGIN}", f"create {LOGIN}"]  # not found, so created
    await _gemini_login.store_login(LOGIN, "login-two")
    assert secrets.calls[2:] == [f"update {LOGIN}"]  # replaced in place, never deleted
    assert secrets.values[LOGIN] == "login-two"
    assert _gemini_secret.is_stored(store, LOGIN)
    record = store.read(_gemini_secret.record_key(LOGIN), fresh=True)
    assert record is not None and b"login-one" not in record and b"login-two" not in record


async def test_storing_a_fresh_login_clears_a_bad_credential_mark_but_not_a_stop(
    secrets, store, profile, monkeypatch
):
    monkeypatch.setattr(_session_config, "_PROFILE", profile)
    account = _account_safety.account_id(profile.gemini_account)
    # A 401 as the runtime records it (no fingerprint: agy may have refreshed the login before the refusal).
    _account_safety.observe(store, account, status=401, diagnostic="invalid authentication credentials")
    assert _account_safety.credential_bad(store, account)
    await _gemini_login.store_login(LOGIN, "fresh login")
    assert not _account_safety.credential_bad(store, account)
    assert _account_safety.admit(store, account)

    _account_safety.observe(store, account, status=403, diagnostic="PERMISSION_DENIED")
    await _gemini_login.store_login(LOGIN, "another login")
    assert not _account_safety.admit(store, account)  # a stop is not cleared by a new login


# --- the login child --------------------------------------------------------------------------------


async def test_the_agy_login_child_gets_no_secret_environment(tmp_path, monkeypatch):
    """`factory-setup` mounts the state deploy key; the sign-in process must not inherit it."""
    seen = tmp_path / "env"
    script = tmp_path / "agy"
    script.write_text(
        "#!/usr/bin/env python3\nimport os, time\n"
        f"open({str(seen)!r}, 'w').write('\\n'.join(sorted(os.environ)))\n"
        "print('Select login method:', flush=True)\nraise SystemExit(1)\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(_gemini_login, "AGY", str(script))
    for name in ("GIT_DEPLOY_KEY", "AGENT_FACTORY_GEMINI_LOGIN", "CLAUDE_CODE_OAUTH_TOKEN", "SOME_SECRET"):
        monkeypatch.setenv(name, "must-not-reach-agy")

    class Timeline:
        def header(self, *args, **kwargs): ...

        def row(self, *args): ...

        async def flush(self, **kwargs): ...

    with pytest.raises(RuntimeError):
        await _gemini_login._attempt(Timeline(), 1, 2)  # type: ignore[arg-type]
    assert set(seen.read_text().splitlines()) <= {
        "HOME",
        "PATH",
        "TERM",
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE",
        "LC_CTYPE",  # added by the interpreter, not by us
    }
