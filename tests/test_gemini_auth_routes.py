"""The opt-in API-key and ADC routes: staged privately, armed only when deployed, guarded like the login."""

import json
import os
import shutil
import stat
import time

import pytest

from flyte_agent_factory import (
    _account_lease,
    _account_safety,
    _gemini_credentials,
    _gemini_refusal,
    _session_config,
    _state_bucket,
)
from tests.test_gemini_runtime import open_runtime

KEY = b"AIzaFakeKeyForTests-0123456789"
POISON = {
    "GEMINI_API_KEY": "ambient-key",
    "GOOGLE_API_KEY": "ambient-google-key",
    "AGY_ADC_AUTH": "true",
    "GOOGLE_APPLICATION_CREDENTIALS": "/ambient/adc.json",
    "CLOUDSDK_CONFIG": "/ambient/gcloud",
    "MYSTERY_SECRET": "x",
}


@pytest.fixture
def store():
    return _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))


def deploy(monkeypatch, mode, project="example-project", location="us-central1"):
    for name in (
        _session_config.GEMINI_MODE_ENV,
        _session_config.GEMINI_PROJECT_ENV,
        _session_config.GEMINI_LOCATION_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    if mode is not None:
        monkeypatch.setenv(_session_config.GEMINI_MODE_ENV, mode)
    if mode == "adc":
        monkeypatch.setenv(_session_config.GEMINI_PROJECT_ENV, project)
        monkeypatch.setenv(_session_config.GEMINI_LOCATION_ENV, location)


def private(path):
    info = os.lstat(path)
    return stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077


def test_default_is_subscription_and_arms_no_alternate_route(monkeypatch, tmp_path):
    deploy(monkeypatch, None)
    assert _session_config.gemini_auth() == ("subscription", "", "")
    home = _gemini_credentials._stage_token(b"oauth-token")
    try:
        cli = home / ".gemini" / "antigravity-cli"
        assert sorted(p.name for p in cli.iterdir()) == ["antigravity-oauth-token"]
        env = _gemini_credentials.process_env(POISON, home)
    finally:
        shutil.rmtree(home)
    assert not set(POISON) & set(env)


def test_api_key_stages_settings_and_key_privately(monkeypatch):
    deploy(monkeypatch, "api_key")
    home = _gemini_credentials._stage_token(KEY + b"\n")
    try:
        cli = home / ".gemini" / "antigravity-cli"
        assert sorted(p.name for p in cli.iterdir()) == ["factory-credential", "settings.json"]
        assert json.loads((cli / "settings.json").read_text()) == {"modelProvider": "gemini"}
        assert private(cli / "settings.json") and private(cli / "factory-credential")
        assert not (cli / "antigravity-oauth-token").exists()
        env = _gemini_credentials.process_env(POISON, home)
        assert env["GEMINI_API_KEY"] == KEY.decode()
        assert not {
            "GOOGLE_API_KEY",
            "AGY_ADC_AUTH",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "MYSTERY_SECRET",
        } & set(env)
        assert "CLOUDSDK_CONFIG" not in env
        # The Secret is written back unchanged on close: an API key never refreshes.
        assert _gemini_credentials._read_token(home) == KEY + b"\n"
    finally:
        shutil.rmtree(home)


@pytest.mark.parametrize("value", [b"", b"  \n", b"key with space", b"\xffkey-\x00", b"k" * 600])
def test_malformed_api_key_fails_without_quoting_it(monkeypatch, value):
    deploy(monkeypatch, "api_key")
    try:
        home = _gemini_credentials._stage_token(value)
    except ValueError as error:
        assert value.strip() == b""
        assert "credential is empty" in str(error)
        return
    try:
        with pytest.raises(ValueError) as raised:
            _gemini_credentials.process_env({}, home)
        assert "malformed" in str(raised.value)
        assert repr(value) not in str(raised.value) and "key with space" not in str(raised.value)
    finally:
        shutil.rmtree(home)


def test_adc_sets_only_validated_nonsecret_values(monkeypatch):
    deploy(monkeypatch, "adc")
    home = _gemini_credentials._stage_token(b"lease-anchor")
    try:
        cli = home / ".gemini" / "antigravity-cli"
        assert sorted(p.name for p in cli.iterdir()) == ["factory-credential"]
        env = _gemini_credentials.process_env(POISON, home)
    finally:
        shutil.rmtree(home)
    assert env["AGY_ADC_AUTH"] == "true"
    assert env["GOOGLE_CLOUD_QUOTA_PROJECT"] == "example-project"
    assert env["GOOGLE_CLOUD_LOCATION"] == "us-central1"
    assert not {
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "CLOUDSDK_CONFIG",
    } & set(env)


@pytest.mark.parametrize(
    "mode, project, location",
    [
        ("vertex", "", ""),
        ("adc", "", "us-central1"),
        ("adc", "Bad_Project", "us-central1"),
        ("adc", "ok-project", ""),
    ],
)
def test_malformed_deployment_fails_closed(monkeypatch, mode, project, location):
    deploy(monkeypatch, mode, project, location)
    with pytest.raises(ValueError):
        _session_config.gemini_auth()
    with pytest.raises(ValueError):
        _gemini_credentials._stage_token(b"value")


@pytest.mark.parametrize("mode", ["api_key", "adc"])
async def test_lease_is_exclusive_and_released_in_alternate_modes(monkeypatch, store, mode):
    deploy(monkeypatch, mode)
    written: list[bytes] = []
    session, processes = open_runtime(store, write=written.append)
    assert session is not None
    assert open_runtime(store)[0] is None
    await session.close()
    # An unchanged login is not written back; the lease is free again.
    assert written == []
    assert _account_lease.acquire_gemini(store, "account-a", time.time()) is not None


@pytest.mark.parametrize("mode", ["api_key", "adc"])
async def test_kill_switch_fires_in_alternate_modes(monkeypatch, store, mode):
    deploy(monkeypatch, mode)
    monkeypatch.setenv("AGENT_FACTORY_ENGINE_FALLBACK", "wait")
    session, _ = open_runtime(store, (None, "PERMISSION_DENIED"))
    alerts = []

    def notify(text, timeout):
        alerts.append(text)
        return "id"

    assert await _gemini_refusal.turn(session, "hello", notify, {}) is None
    assert len(alerts) == 1
    assert not _account_safety.admit(store, "account-a")
    await session.close()


GRANTED = {
    "GOOGLE_GENAI_USE_VERTEXAI": "true",
    "GOOGLE_CLOUD_PROJECT": "other-project",
    "GOOGLE_CLOUD_QUOTA_PROJECT": "other-project",
    "GEMINI_MODEL": "x",
    "AGY_SOMETHING": "1",
}


def test_subscription_mode_drops_every_google_gemini_agy_grant(monkeypatch):
    deploy(monkeypatch, None)
    home = _gemini_credentials._stage_token(b"oauth-token")
    try:
        env = _gemini_credentials.process_env({}, home, grants=GRANTED)
    finally:
        shutil.rmtree(home)
    assert not [name for name in env if name.startswith(("GOOGLE_", "GEMINI_", "AGY_"))] != [
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE"
    ]


def test_adc_mode_keeps_only_its_own_google_and_agy_values(monkeypatch):
    deploy(monkeypatch, "adc")
    home = _gemini_credentials._stage_token(b"lease-anchor")
    try:
        env = _gemini_credentials.process_env({}, home, grants=GRANTED)
    finally:
        shutil.rmtree(home)
    assert env["GOOGLE_CLOUD_QUOTA_PROJECT"] == "example-project"
    assert sorted(n for n in env if n.startswith(("GOOGLE_", "GEMINI_", "AGY_"))) == [
        "AGY_ADC_AUTH",
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE",
        "GOOGLE_CLOUD_LOCATION",
        "GOOGLE_CLOUD_QUOTA_PROJECT",
    ]


def test_path_has_the_user_writable_bin_dir_last(monkeypatch):
    deploy(monkeypatch, None)
    home = _gemini_credentials._stage_token(b"oauth-token")
    try:
        env = _gemini_credentials.process_env({}, home)
    finally:
        shutil.rmtree(home)
    assert env["PATH"] == f"/usr/local/bin:/usr/bin:/bin:{_session_config.BIN_DIR}"


@pytest.mark.parametrize("mode", ["subscription", "api_key", "adc"])
def test_grants_cannot_override_network_or_certificates(monkeypatch, mode):
    deploy(monkeypatch, mode)
    home = _gemini_credentials._stage_token(KEY if mode == "api_key" else b"credential")
    grants = {
        "HTTPS_PROXY": "proxy",
        "http_proxy": "proxy",
        "All_PrOxY": "proxy",
        "NO_PROXY": "proxy",
        "SSL_CERT_FILE": "cert",
        "ssl_cert_dir": "cert",
        "REQUESTS_CA_BUNDLE": "cert",
        "curl_ca_bundle": "cert",
        "NODE_EXTRA_CA_CERTS": "cert",
        "SERVICE_BASE_URL": "endpoint",
        "service_endpoint": "endpoint",
        "Service_Model_Url": "endpoint",
        "CUSTOM_GRANT": "allowed",
        "google_api_key": "untrusted",
    }
    try:
        env = _gemini_credentials.process_env({}, home, grants=grants)
    finally:
        shutil.rmtree(home)
    assert not (set(grants) - {"CUSTOM_GRANT"}) & set(env)
    assert env["CUSTOM_GRANT"] == "allowed"
    if mode == "api_key":
        assert env["GEMINI_API_KEY"] == KEY.decode()
    elif mode == "adc":
        assert env["AGY_ADC_AUTH"] == "true"
        assert env["GOOGLE_CLOUD_QUOTA_PROJECT"] == "example-project"
        assert env["GOOGLE_CLOUD_LOCATION"] == "us-central1"
