"""Gemini deployment profile parsing remains offline and opt-in."""

import pytest

from flyte_agent_factory import _factory_base, _profile
from tests.test_gemini_terms import PIN_KEYS


def parse(suffix):
    return _profile.parse(_factory_base.PROFILE.text + "\n" + suffix)


def test_gemini_target_and_legacy_reporting():
    assert parse("").gemini_target is None
    assert parse('[gemini]\naccount = "account-a"').gemini_target is None
    profile = parse("""[gemini]
account = "account-a"
[gemini.credential]
backend = "kubernetes"
namespace = "agents"
name = "gemini.login"
key = "token.json"
""")
    assert profile.gemini_account == "account-a"
    assert (
        profile.gemini_target.backend,
        profile.gemini_target.namespace,
        profile.gemini_target.name,
        profile.gemini_target.key,
    ) == ("kubernetes", "agents", "gemini.login", "token.json")
    assert _profile.parse(profile.deployment_text()).gemini_target == profile.gemini_target
    assert "gemini" in _profile.ENGINES


@pytest.mark.parametrize(
    "credential",
    [
        "",
        'backend = "kubernetes"',
        'backend = "other"\nnamespace = "agents"\nname = "login"\nkey = "token"',
        'backend = "kubernetes"\nnamespace = "Bad"\nname = "login"\nkey = "token"',
        'backend = "kubernetes"\nnamespace = "agents"\nname = "../login"\nkey = "token"',
        'backend = "kubernetes"\nnamespace = "agents"\nname = "login"\nkey = ".."',
        'backend = "kubernetes"\nnamespace = "agents"\nname = "login"\nkey = "state"',
        'backend = "kubernetes"\nnamespace = "agents"\nname = "login"\nkey = "token"\nextra = 1',
    ],
)
def test_gemini_rejects_incomplete_or_unsafe_target(credential):
    with pytest.raises(_profile.ProfileError):
        parse('[gemini]\naccount = "account-a"\n[gemini.credential]\n' + credential)


def test_explicit_subscription_requires_target_and_roundtrips():
    text = """[gemini]
account = "account-a"
mode = "subscription"
[gemini.credential]
backend = "kubernetes"
namespace = "agents"
name = "login"
key = "token"
"""
    profile = parse(text)
    assert profile.gemini_mode == "subscription"
    assert _profile.parse(profile.deployment_text()).gemini_mode == "subscription"


_CREDENTIAL = (
    '[gemini.credential]\nbackend = "kubernetes"\nnamespace = "agents"\nname = "login"\nkey = "token"'
)


def test_alternate_modes_deploy_only_when_explicit():
    default = parse(f'[gemini]\naccount = "account-a"\n{_CREDENTIAL}')
    assert default.gemini_mode == "subscription"
    env = default.deploy_env(default.slots[0])
    assert env["AGENT_FACTORY_GEMINI_SECRET"] == "agents/login/token"
    assert not {"AGENT_FACTORY_GEMINI_MODE", "AGENT_FACTORY_GEMINI_PROJECT"} & set(env)

    api = parse(f'[gemini]\naccount = "account-a"\nmode = "api_key"\n{_CREDENTIAL}')
    env = api.deploy_env(api.slots[0])
    assert env["AGENT_FACTORY_GEMINI_MODE"] == "api_key"
    assert env["AGENT_FACTORY_GEMINI_SECRET"] == "agents/login/token"
    assert "AGENT_FACTORY_GEMINI_PROJECT" not in env
    _profile.planner_ready(api)
    assert _profile.parse(api.deployment_text()).gemini_mode == "api_key"

    adc = parse(
        f'[gemini]\naccount = "account-a"\nmode = "adc"\nproject = "example-project"\n'
        f'location = "us-central1"\n{_CREDENTIAL}'
    )
    env = adc.deploy_env(adc.slots[0])
    assert (env["AGENT_FACTORY_GEMINI_MODE"], env["AGENT_FACTORY_GEMINI_PROJECT"]) == (
        "adc",
        "example-project",
    )
    assert env["AGENT_FACTORY_GEMINI_LOCATION"] == "us-central1"
    _profile.planner_ready(adc)
    reparsed = _profile.parse(adc.deployment_text())
    assert (reparsed.gemini_mode, reparsed.gemini_project, reparsed.gemini_location) == (
        "adc",
        "example-project",
        "us-central1",
    )


@pytest.mark.parametrize(
    "extra",
    [
        'mode = "subscription"',
        'mode = "api_key"',
        'mode = "adc"',
        'mode = "unknown"',
        "mode = 1",
        # adc still needs the Secret: it is the account's lease authority.
        'mode = "adc"\nproject = "example-project"\nlocation = "us-central1"',
        'mode = "adc"\nproject = "Bad_Project"\nlocation = "us-central1"\n' + _CREDENTIAL,
        'mode = "api_key"\nproject = "example-project"\n' + _CREDENTIAL,
        'mode = "subscription"\nproject = "example-project"',
        'api_key = "secret-value"',
    ],
)
def test_gemini_rejects_invalid_or_mixed_modes_without_echoing_values(extra):
    with pytest.raises(_profile.ProfileError) as error:
        parse('[gemini]\naccount = "account-a"\n' + extra)
    assert "secret-value" not in str(error.value)


def test_slot_gemini_login_parsing():
    text = _factory_base.PROFILE.text
    text = text.replace("[[slots]]", '[[slots]]\ngemini_login = "gemini_login_one"', 1)
    profile = _profile.parse(text)
    assert profile.slots[0].gemini_login == "gemini_login_one"
    with pytest.raises(_profile.ProfileError, match="gemini_login must start"):
        _profile.parse(text.replace("gemini_login_one", "other"))


def test_slot_mounts_gemini_login():
    import os
    import subprocess
    import sys

    text = _factory_base.PROFILE.text.replace("[[slots]]", '[[slots]]\ngemini_login = "gemini_login_one"', 1)
    profile = _profile.parse(text)
    env = {
        **os.environ,
        "AGENT_FACTORY_PROFILE_TOML": text,
        "AGENT_FACTORY_ENV_NAME": profile.slots[0].env,
    }
    env.pop("AGENT_FACTORY_PROFILE", None)
    code = (
        "from flyte_agent_factory import agent\n"
        "print([(s.key, s.as_env_var) for s in agent.env.secrets "
        "if s.as_env_var == 'AGENT_FACTORY_GEMINI_LOGIN'])\n"
    )
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert "('gemini_login_one', 'AGENT_FACTORY_GEMINI_LOGIN')" in result.stdout


_ACCOUNT = '[gemini]\naccount = "account-a"\n' + _CREDENTIAL


def _slot_policy(key):
    """The suite profile with `key` pinned in the second slot's `[slots.policy]` (replacing its Codex pin)."""
    text = _factory_base.PROFILE.text.replace(f'{key} = "codex"\n', "")
    return text.replace("[slots.policy]\n", f'[slots.policy]\n{key} = "gemini"\n', 1)


def _shared_policy(key):
    """The suite profile as a setup-token deployment (no `[[slots]]`) with `key` pinned in `[policy]`."""
    from tests.test_concurrency import token_text

    return token_text().replace("[policy]\n", f'[policy]\n{key} = "gemini"\n', 1)


@pytest.mark.parametrize("key", PIN_KEYS)
@pytest.mark.parametrize(
    "make",
    [
        lambda k: _factory_base.PROFILE.text.replace("[policy]\n", f'[policy]\n{k} = "gemini"\n', 1),
        _slot_policy,
        _shared_policy,
    ],
)
def test_a_gemini_pin_on_any_role_needs_the_gemini_table(key, make):
    text = make(key)
    assert f'{key} = "gemini"' in text
    folded = "COORDINATOR_ENGINE" if key == "AUTHOR_ENGINE" else key  # the alias is folded into its name
    with pytest.raises(_profile.ProfileError, match=rf"{folded} pins gemini.*\[gemini\]"):
        _profile.parse(text)
    assert _profile.parse(text + "\n" + _ACCOUNT).gemini_target is not None


def test_a_non_pin_engine_key_does_not_need_the_gemini_table():
    text = _factory_base.PROFILE.text.replace("[policy]\n", '[policy]\nQA_DIFFERENT_ENGINE = "false"\n', 1)
    assert _profile.parse(text).gemini_target is None


@pytest.mark.parametrize("key", ["COORDINATOR_ENGINE", "AUTHOR_ENGINE"])
def test_an_unknown_coordinator_engine_names_all_three_engines(key):
    with pytest.raises(_profile.ProfileError) as error:
        _profile.parse(_factory_base.PROFILE.text.replace("[policy]\n", f'[policy]\n{key} = "nope"\n', 1))
    assert all(name in str(error.value) for name in ("claude", "codex", "gemini")), str(error.value)
