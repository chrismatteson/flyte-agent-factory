"""Gemini through the shared engine path: offered only when deployed, then routed like Codex."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest

from flyte_agent_factory import (
    _account_safety,
    _engine,
    _factory_usage,
    _gemini,
    _gemini_runtime,
    _gemini_worker,
    _meter,
    _profile,
    _review,
    _router,
    _session_config,
    _state_store,
    _usage,
)
from tests.test_secret_account_lease import FakeAPI
from tests.test_secret_operation_journal import stores as stores

ROOT = Path(__file__).resolve().parents[1]
CREDENTIAL = """
[gemini]
account = "account-a"
[gemini.credential]
backend = "kubernetes"
namespace = "agents"
name = "gemini-login"
key = "token"
"""


@pytest.fixture
def deployed(monkeypatch):
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_ACCOUNT", "account-a")
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_SECRET", "agents/gemini-login/token")


@pytest.fixture
def tokens(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "{}")
    monkeypatch.setattr(_session_config, "CODEX_TOKEN_SECRET", "codex_token")


@pytest.fixture(autouse=True)
def _no_pins(monkeypatch):
    for key in ("DELEGATE", "JUDGE", "PLANNER", "COORDINATOR", "AUTHOR"):
        monkeypatch.delenv(f"AGENT_FACTORY_{key}_ENGINE", raising=False)
    monkeypatch.delenv("AGENT_FACTORY_GEMINI_ACCOUNT", raising=False)
    monkeypatch.delenv("AGENT_FACTORY_GEMINI_SECRET", raising=False)


def test_gemini_is_offered_last_and_only_when_deployed(monkeypatch, tokens):
    assert _usage._author_engines() == ("claude", "codex")
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_ACCOUNT", "account-a")
    assert _usage._author_engines() == ("claude", "codex"), "an account without its Secret is reporting only"
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_SECRET", "agents/gemini-login/token")
    assert _usage._author_engines() == ("claude", "codex", "gemini")


@pytest.mark.parametrize("secret", ["", "agents/gemini-login", "Agents/x/y", "a/b/c/d", "a/b/.."])
def test_a_malformed_secret_is_not_a_deployment(monkeypatch, tokens, secret):
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_ACCOUNT", "account-a")
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_SECRET", secret)
    assert "gemini" not in _usage._author_engines()


def test_the_registered_adapter_resolves():
    assert isinstance(_engine.adapter("gemini"), _gemini.GeminiAdapter)
    with pytest.raises(ValueError, match="unknown engine"):
        _engine.adapter("nonesuch")


async def test_the_registered_adapter_refuses_to_start_when_not_deployed():
    with pytest.raises(RuntimeError, match="not deployed"):
        await _engine.start_author(
            "gemini", candidates=[], timeline=None, model="", effort="", grant_env={}, stop=asyncio.Event()
        )


@pytest.fixture
def cluster(monkeypatch, stores):
    """The Kubernetes client faked at its edge: in-cluster config is a no-op and the API is the lease fake."""
    api = FakeAPI()
    api.secret["data"]["token"] = api.secret["data"].pop("credential")
    import kubernetes

    monkeypatch.setattr(kubernetes.config, "load_incluster_config", lambda: None)
    monkeypatch.setattr(kubernetes.client, "CoreV1Api", lambda: api)
    monkeypatch.setattr(_state_store, "current", lambda **kwargs: stores[0])
    return api, stores[0]


def test_the_authority_comes_from_the_deployed_profile_config(deployed, cluster):
    _, store = cluster
    got_store, account, journal, lease = _gemini._deployed_secret_authority()
    assert got_store is store
    assert account == hashlib.sha256(b"account-a").hexdigest()
    assert journal._store is store
    assert lease.read().state == "free"


def _old_secret_journal(store, *, confirm, uid="uid-old", account="account-a"):
    """Journal an acquire of the account against a Secret that has since been deleted and recreated."""
    from flyte_agent_factory._secret_account_lease import LeaseError, SecretAccountLease
    from flyte_agent_factory._secret_operation_journal import Journal

    old = FakeAPI()
    old.secret["metadata"]["uid"] = uid
    old.secret["metadata"]["resourceVersion"] = "old-1"  # a Secret observation the live one never shows
    old.secret["data"]["token"] = old.secret["data"].pop("credential")
    cluster = hashlib.sha256(f"agent-factory-gemini-cluster:{uid}".encode()).hexdigest()
    lease = SecretAccountLease(old, "agents", "gemini-login", uid, key="token")
    old.lose_response = not confirm  # an unanswered request leaves its record pending
    try:
        Journal(store, cluster=cluster).acquire(
            hashlib.sha256(account.encode()).hexdigest(), lease, lease.read(), "a" * 64
        )
    except LeaseError:
        assert not confirm


def test_a_recreated_secret_with_unresolved_journal_entries_is_refused(deployed, cluster):
    _, store = cluster
    _old_secret_journal(store, confirm=False)
    with pytest.raises(RuntimeError, match="recreated.*Recreated credential Secret"):
        _gemini._deployed_secret_authority()


def test_a_recreated_secret_whose_old_entries_are_resolved_starts(deployed, cluster):
    _, store = cluster
    _old_secret_journal(store, confirm=True)
    assert _gemini._deployed_secret_authority()[1] == hashlib.sha256(b"account-a").hexdigest()


def _marker_cli(tmp_path):
    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os\n"
        "from pathlib import Path\n"
        f"open({str(tmp_path / 'spawned')!r}, 'w').write('spawned')\n"
        "Path(os.environ['HOME'], '.gemini/antigravity-cli/antigravity-oauth-token').write_bytes(b'x')\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'worked'}}))\n"
    )
    cli.chmod(0o755)
    return cli


async def _run_marker_worker(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path / "state")
    cli = _marker_cli(tmp_path)
    original = _gemini.GeminiProcess
    monkeypatch.setattr(_gemini, "GeminiProcess", lambda **kw: original(**{**kw, "command": str(cli)}))
    adapter = _gemini.GeminiAdapter(from_deploy=True, containment_proof=lambda process: True)
    monkeypatch.setitem(_engine.ADAPTERS, "gemini", adapter)
    work = tmp_path / "work"
    work.mkdir()
    return await _engine.run_worker(
        "gemini",
        work=work,
        base=tmp_path,
        bridge_dir=tmp_path / "bridge",
        brief="b",
        sealed=None,
        role="",
        model="",
        effort="",
        answer_only=True,
        verdict_followup=False,
        max_turns=0,
        partial_base="",
    )


async def test_adapter_refuses_to_start_agy_with_unresolved_entries_under_another_secret_uid(
    deployed, cluster, tmp_path, monkeypatch
):
    api, store = cluster
    _old_secret_journal(store, confirm=False)
    before = copy.deepcopy(api.secret)
    with pytest.raises(RuntimeError, match="recreated.*Recreated credential Secret"):
        await _run_marker_worker(tmp_path, monkeypatch)
    assert not (tmp_path / "spawned").exists(), "agy must not be spawned"
    assert api.secret == before, "no lease was taken"


async def test_adapter_starts_agy_when_only_another_accounts_entries_are_unresolved_under_another_uid(
    deployed, cluster, tmp_path, monkeypatch
):
    # The live Secret's UID is the one the journal binds this account to: nothing of this account is stale.
    _, store = cluster
    _old_secret_journal(store, confirm=False, account="account-b")
    assert await _run_marker_worker(tmp_path, monkeypatch) == "worked"
    assert (tmp_path / "spawned").read_text() == "spawned"


async def test_a_worker_runs_through_the_engine_path(deployed, cluster, tmp_path, monkeypatch):
    api, _ = cluster
    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path / "state")
    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os\n"
        "from pathlib import Path\n"
        "Path(os.environ['HOME'], '.gemini/antigravity-cli/antigravity-oauth-token').write_bytes(b'x')\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'worked'}}))\n"
    )
    cli.chmod(0o755)
    original = _gemini.GeminiProcess
    monkeypatch.setattr(_gemini, "GeminiProcess", lambda **kw: original(**{**kw, "command": str(cli)}))
    adapter = _gemini.GeminiAdapter(from_deploy=True, containment_proof=lambda process: True)
    monkeypatch.setitem(_engine.ADAPTERS, "gemini", adapter)
    work = tmp_path / "work"
    work.mkdir()
    answer = await _engine.run_worker(
        "gemini",
        work=work,
        base=tmp_path,
        bridge_dir=tmp_path / "bridge",
        brief="b",
        sealed=None,
        role="",
        model="",
        effort="",
        answer_only=True,
        verdict_followup=False,
        max_turns=0,
        partial_base="",
    )
    assert answer == "worked"
    assert api.secret["data"]["state"]  # the lease was taken from the deployed Secret


async def test_a_429_from_agy_is_a_usage_limit_like_codexs(tmp_path):
    class Limited:
        async def turn(self, prompt):
            return _gemini_runtime.Outcome.RATE_LIMITED

        async def close(self):
            pass

    def account(factory):
        return Limited()

    with pytest.raises(RuntimeError) as raised:
        await _gemini_worker.run(
            work=tmp_path,
            base=tmp_path,
            bridge_dir=tmp_path,
            brief="",
            sealed=None,
            role="",
            model="",
            effort="",
            answer_only=True,
            verdict_followup=False,
            max_turns=0,
            partial_base="",
            account=account,
        )
    assert _usage.USAGE_LIMIT_MARK in str(raised.value)


def test_the_process_reports_a_429_as_a_coordinator_limit():
    process = _gemini.GeminiProcess(cwd=Path.cwd(), env={})
    process.limit_hit_at, process.limit_seen_wall, process.limit_text = 1.0, time.time(), "429"
    event = _engine.read_coordinator_event("gemini", process)
    assert event.limit.hit_at == 1.0 and event.limit.text == "429"


@pytest.fixture
def meters(tmp_path, monkeypatch, tokens):
    store = _meter.MeterStore(tmp_path / "meters")
    monkeypatch.setattr(_usage, "_meters", store)
    monkeypatch.setattr(_session_config, "_token_meter_account", "")
    monkeypatch.setattr(_session_config, "_routes", [])
    return store


def test_the_router_honours_a_gemini_pin_when_deployed(deployed, meters, monkeypatch):
    monkeypatch.setenv("AGENT_FACTORY_DELEGATE_ENGINE", "gemini")
    decision = _usage._route("delegate", None)
    assert decision.engine == "gemini" and decision.pinned


def test_the_router_ignores_a_gemini_pin_when_not_configured(meters, monkeypatch):
    monkeypatch.setenv("AGENT_FACTORY_DELEGATE_ENGINE", "gemini")
    decision = _usage._route("delegate", None)
    assert decision.deferred and "not configured" in decision.row()


def test_gemini_is_not_a_fallback_for_delegated_work_unless_the_role_is_pinned_to_it(
    deployed, meters, monkeypatch
):
    meters.note_limit(_session_config._claude_account(), time.time() + 3600)
    meters.note_limit("codex", time.time() + 3600)
    assert _usage._route("delegate", None).deferred
    monkeypatch.setenv("AGENT_FACTORY_DELEGATE_ENGINE", "gemini")
    assert _usage._route("delegate", None).engine == "gemini"


def test_the_gemini_meter_says_it_has_no_quota_window(deployed, meters, monkeypatch):
    monkeypatch.setenv("AGENT_FACTORY_DELEGATE_ENGINE", "gemini")
    decision = _usage._route("delegate", None)
    gemini = next(c for c in decision.candidates if c.engine == "gemini")
    assert gemini.state == "unknown"
    assert "no official headless quota window" in gemini.describe()
    assert _router.GEMINI_NO_QUOTA_NOTE.startswith("No official headless Gemini quota meter")


def test_a_gemini_429_limits_it_and_the_router_says_so(deployed, meters, monkeypatch):
    monkeypatch.setenv("AGENT_FACTORY_DELEGATE_ENGINE", "gemini")
    meters.note_limit("gemini", time.time() + 3600)
    decision = _usage._route("delegate", None)
    assert decision.deferred and decision.pin == "gemini"
    assert "gemini" in decision.row()


def test_qa_never_picks_gemini_as_the_different_engine(deployed, meters):
    assert _review._pick_other_engine("claude") == "codex"
    meters.note_limit("codex", time.time() + 3600)
    assert _review._pick_other_engine("claude") is None  # Gemini is only for work pinned to it
    assert _review._pick_other_engine("gemini") == "claude"


def test_an_unconfigured_profile_behaves_as_before(meters):
    assert _usage._author_engines() == ("claude", "codex")
    assert _review._pick_other_engine("claude") == "codex"
    assert _usage._static_engine("delegate") == ("claude", False)


@pytest.mark.parametrize("name", ["example.toml", "oss-example.toml"])
def test_both_backends_deploy_gemini_only_when_the_profile_configures_it(name):
    text = (ROOT / "profiles" / name).read_text()
    plain = _profile.parse(text)
    configured = _profile.parse(text + CREDENTIAL)
    reporting = _profile.parse(text + '\n[gemini]\naccount = "account-a"\n')
    slot = plain.slots[0]
    keys = {"AGENT_FACTORY_GEMINI_ACCOUNT", "AGENT_FACTORY_GEMINI_SECRET"}
    assert not keys & set(plain.deploy_env(slot))
    assert not keys & set(reporting.deploy_env(slot))
    env = configured.deploy_env(configured.slots[0])
    assert env["AGENT_FACTORY_GEMINI_ACCOUNT"] == "account-a"
    assert env["AGENT_FACTORY_GEMINI_SECRET"] == "agents/gemini-login/token"
    # Defaults are unchanged: no role is moved to Gemini.
    assert "gemini" not in json.dumps(dict(configured.policy))


def test_the_images_get_the_cli_and_client_only_when_deployed(monkeypatch):
    from flyte_agent_factory import agent

    calls: list[Any] = []

    class Image:
        def with_pip_packages(self, *packages):
            calls.append(packages)
            return self

    def antigravity(image):
        calls.append("agy")
        return image

    monkeypatch.setattr(agent, "with_antigravity", antigravity)
    img: Any = Image()
    assert agent._with_gemini(img) is img and not calls
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_ACCOUNT", "account-a")
    monkeypatch.setenv("AGENT_FACTORY_GEMINI_SECRET", "agents/gemini-login/token")
    agent._with_gemini(img)
    assert calls == [("kubernetes>=31.0.0",), "agy"]
    assert agent._gemini_env() == {
        "AGENT_FACTORY_GEMINI_ACCOUNT": "account-a",
        "AGENT_FACTORY_GEMINI_SECRET": "agents/gemini-login/token",
    }


def test_a_deployed_accounts_429_is_reported(deployed, stores, monkeypatch):
    monkeypatch.setattr(_state_store, "current", lambda **kwargs: stores[0])
    account = _account_safety.account_id("account-a")
    _account_safety.observe(stores[0], account, status=429)
    assert _factory_usage.gemini_safety("account-a")["rate_limited"] is True
    assert _factory_usage.gemini_safety("account-b")["rate_limited"] is False


def test_the_slot_meters_include_gemini_only_when_the_profile_configures_it(monkeypatch):
    from flyte_agent_factory import _factory_base, _factory_meters

    text = (ROOT / "profiles" / "example.toml").read_text()
    reading = _meter.Meter("gemini", "test", time.time(), limited_until=time.time() + 60)
    plain = _profile.parse(text)
    monkeypatch.setattr(_factory_base, "PROFILE", plain)
    assert "gemini" not in _factory_meters._engine_meters(plain.slots[0], {"gemini": reading}, {})
    configured = _profile.parse(text + CREDENTIAL)
    monkeypatch.setattr(_factory_base, "PROFILE", configured)
    slot = configured.slots[0]
    assert _factory_meters._engine_meters(slot, {"gemini": reading}, {})["gemini"] is reading
    # No reading yet is stated as no reading, not as a quota window.
    assert _factory_meters._engine_meters(slot, {}, {})["gemini"] is None


def test_the_dashboard_shows_a_gemini_delegates_own_model(monkeypatch):
    from flyte_agent_factory import _session_setup

    monkeypatch.setenv("AGENT_FACTORY_DELEGATE_GEMINI_MODEL", "gemini-3-pro")
    assert _session_setup._delegate_setting("gemini").startswith("gemini gemini-3-pro/")


def test_registered_adapter_carries_the_subreaper_containment_proof():
    adapter = _engine.adapter("gemini")
    assert isinstance(adapter, _gemini.GeminiAdapter)
    assert adapter._from_deploy
    assert adapter._containment_proof is _gemini.descendants_contained


async def test_deployed_adapter_refuses_before_acquiring_without_containment(deployed, cluster):
    api, _ = cluster
    adapter = _gemini.GeminiAdapter(from_deploy=True)
    before = copy.deepcopy(api.secret)
    with pytest.raises(RuntimeError, match="containment"):
        await adapter.start(
            candidates=[], timeline=None, model="", effort="", grant_env={}, stop=asyncio.Event()
        )
    with pytest.raises(RuntimeError, match="containment"):
        adapter._open_worker_session(lambda home, report: pytest.fail("worker factory called"))
    assert api.secret == before
    assert not adapter._sessions


@pytest.mark.parametrize(
    "state",
    [
        '[state]\nbackend = "bucket"\nbucket = "s3://example/state"\n',
        '[state]\nbucket = "s3://example/state"\n',
        '[state]\nbackend = "volume"\nvolume = "/tmp/state"\nvolume_claim = "state"\n',
        '[state]\nvolume = "/tmp/state"\nvolume_claim = "state"\n',
    ],
)
def test_gemini_credential_rejects_non_atomic_state(state):
    text = (ROOT / "profiles" / "example.toml").read_text()
    with pytest.raises(_profile.ProfileError, match="(?i)gemini.*atomic.*git"):
        _profile.parse(text + CREDENTIAL + "\n" + state)
    assert _profile.parse(text + '\n[gemini]\naccount = "account-a"\n' + state).state.backend != "git"
    assert _profile.parse(text + state).state.backend != "git"


def test_gemini_credential_accepts_git_state():
    text = (ROOT / "profiles" / "example.toml").read_text()
    assert _profile.parse(text + CREDENTIAL).state.backend == "git"
    assert _profile.parse(text + CREDENTIAL + '\n[state]\nbackend = "git"\n').state.backend == "git"


def test_the_lease_reset_command_is_installed_only_where_gemini_is_deployed(tmp_path, monkeypatch):
    """`gemini-lease` (the operator's lease reset) is on the session's PATH only with a Gemini account."""
    from flyte_agent_factory import _session_config, _session_setup

    monkeypatch.delenv(_session_config.GEMINI_ACCOUNT_ENV, raising=False)
    _session_setup._install_bridge_commands(tmp_path)
    assert not (tmp_path / "gemini-lease").exists()

    monkeypatch.setenv(_session_config.GEMINI_ACCOUNT_ENV, "account-a")
    _session_setup._install_bridge_commands(tmp_path)
    script = (tmp_path / "gemini-lease").read_text()
    assert "flyte_agent_factory.gemini_lease" in script and '"$@"' in script

    monkeypatch.delenv(_session_config.GEMINI_ACCOUNT_ENV)
    _session_setup._install_bridge_commands(tmp_path)
    assert not (tmp_path / "gemini-lease").exists()


def test_the_lease_reset_module_ships_with_the_slot_bundle():
    """The command runs from the code bundle, so the module must be in the slot environment's include."""
    from flyte_agent_factory import agent

    assert "gemini_lease.py" in agent.env.include
