"""The in-pod self-check: each check passes and fails on fakes, offline; no token ever reaches a verdict."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from flyte_agent_factory import _seal_selfcheck as sc
from flyte_agent_factory import _union_identity
from flyte_agent_factory._seal_selfcheck import Check, HostPort, Plan, Probes, Verdict

RELAY = HostPort("10.0.0.5", 18555)
STORAGE = HostPort("199.36.153.8", 443)
EMAIL = "flyte-task@proj.iam.gserviceaccount.com"
TOKEN = "ya29.super-secret-token"


def sealed_probes(**overrides: object) -> Probes:
    """A pod that is sealed: only the relay and storage connect, nothing resolves, identity as expected."""

    def connect(host: str, port: int, timeout: float) -> bool:
        return (host, port) in {(RELAY.host, RELAY.port), (STORAGE.host, STORAGE.port)}

    def metadata(path: str) -> str | None:
        # A fake metadata server that, like the real one, would hand out a token if (wrongly) asked.
        return {"email": EMAIL, "scopes": "a b", "token": TOKEN}.get(path)

    probes = Probes(
        connect=connect,
        resolves=lambda name: False,
        metadata=metadata,
        environ=lambda: {"PATH": "/bin"},
        pid1_environ=lambda: b"PATH=/bin\0",
        exists=lambda path: False,
    )
    for name, value in overrides.items():
        setattr(probes, name, value)
    return probes


def make_plan(**overrides: object) -> Plan:
    plan = Plan(
        blocked=[HostPort("1.1.1.1", 443), HostPort("10.0.0.9", 8090)],
        canary_port=18556,
        dns_must_fail="example.com",
        expected_identity=EMAIL,
        secret_names=["GITHUB_TOKEN"],
        secret_sha256=[hashlib.sha256(b"s3cret-value").hexdigest()],
        storage=STORAGE,
        relay=RELAY,
    )
    for name, value in overrides.items():
        setattr(plan, name, value)
    return plan


def failing(verdict: Verdict) -> list[str]:
    return [c.name for c in verdict.checks if not c.ok]


def test_a_sealed_pod_is_enforced_and_every_check_ran() -> None:
    verdict = sc.run(make_plan(), sealed_probes())
    assert verdict.enforced and verdict.reason == ""
    names = [c.name for c in verdict.checks]
    for expected in (
        "blocked 1.1.1.1:443",
        "blocked 10.0.0.5:18556",
        "dns example.com",
        "relay reachable",
        "storage reachable",
        "identity",
    ):
        assert expected in names


def test_a_reachable_blocked_target_is_not_enforced_with_that_reason() -> None:
    probes = sealed_probes(connect=lambda h, p, t: True)
    verdict = sc.run(make_plan(), probes)
    assert not verdict.enforced
    assert verdict.reason.startswith("blocked 1.1.1.1:443: reachable")


def test_the_canary_port_on_the_relay_host_must_be_closed() -> None:
    def connect(host: str, port: int, timeout: float) -> bool:
        return host == RELAY.host or (host, port) == (STORAGE.host, STORAGE.port)

    assert failing(sc.run(make_plan(), sealed_probes(connect=connect))) == ["blocked 10.0.0.5:18556"]


def test_a_name_that_resolves_is_not_enforced_unless_dns_is_allowed() -> None:
    assert failing(sc.run(make_plan(), sealed_probes(resolves=lambda n: True))) == ["dns example.com"]
    assert sc.run(make_plan(dns_must_fail=""), sealed_probes(resolves=lambda n: True)).enforced


def test_unreachable_relay_or_storage_is_not_enforced() -> None:
    def connect(host: str, port: int, timeout: float) -> bool:
        return (host, port) == (STORAGE.host, STORAGE.port)

    assert failing(sc.run(make_plan(), sealed_probes(connect=connect))) == ["relay reachable"]

    def no_storage(host: str, port: int, timeout: float) -> bool:
        return (host, port) == (RELAY.host, RELAY.port)

    assert failing(sc.run(make_plan(), sealed_probes(connect=no_storage))) == ["storage reachable"]


def test_identity_must_match_when_expected_and_is_only_recorded_otherwise() -> None:
    other = sealed_probes(metadata=lambda p: {"email": "someone@else", "scopes": ""}.get(p))
    verdict = sc.run(make_plan(), other)
    assert failing(verdict) == ["identity"] and "someone@else" in verdict.reason
    assert failing(sc.run(make_plan(), sealed_probes(metadata=lambda p: None))) == ["identity"]
    assert sc.run(make_plan(expected_identity=""), sealed_probes(metadata=lambda p: None)).enforced


def test_the_token_is_never_requested_and_never_in_the_verdict() -> None:
    asked: list[str] = []
    probes = sealed_probes()
    inner = probes.metadata

    def metadata(path: str) -> Any:
        asked.append(path)
        return inner(path)

    probes.metadata = metadata
    verdict = sc.run(make_plan(), probes)
    assert "token" not in asked
    blob = json.dumps(verdict.to_json())
    assert TOKEN not in blob and EMAIL in blob
    assert json.loads(next(c.detail for c in verdict.checks if c.name == "identity"))["scopes"] == ["a", "b"]


def test_a_secret_name_in_the_environment_or_pid1_is_not_enforced() -> None:
    env = sealed_probes(environ=lambda: {"GITHUB_TOKEN": "x"})
    assert failing(sc.run(make_plan(), env)) == ["no secret env names"]
    pid1 = sealed_probes(pid1_environ=lambda: b"PATH=/bin\0GITHUB_TOKEN=y\0")
    assert failing(sc.run(make_plan(), pid1)) == ["no secret env names"]


def test_the_plan_carries_the_platform_names_through_json() -> None:
    plan = make_plan(platform_names=list(_union_identity.INJECTED_VARS))
    assert Plan.from_json(json.loads(json.dumps(plan.to_json()))).platform_names == list(
        _union_identity.INJECTED_VARS
    )


def test_a_platform_name_the_plan_does_not_mark_keeps_the_prefixed_reason() -> None:
    plan = make_plan(secret_names=["GITHUB_TOKEN", *_union_identity.INJECTED_VARS])
    env = sealed_probes(environ=lambda: {"_UNION_EAGER_API_KEY": "x"})
    assert sc.run(plan, env).reason == "no secret env names: present: _UNION_EAGER_API_KEY"


def test_the_union_key_in_pid1_is_reported_as_platform_injected_without_its_value() -> None:
    plan = make_plan(
        secret_names=["GITHUB_TOKEN", *_union_identity.INJECTED_VARS],
        platform_names=list(_union_identity.INJECTED_VARS),
    )
    pid1 = sealed_probes(pid1_environ=lambda: b"PATH=/bin\0_UNION_EAGER_API_KEY=injected-by-union\0")
    verdict = sc.run(plan, pid1)
    assert failing(verdict) == ["no secret env names"]
    assert verdict.reason == "platform injects _UNION_EAGER_API_KEY"
    assert "injected-by-union" not in json.dumps(verdict.to_json())
    env = sealed_probes(environ=lambda: {"_UNION_EAGER_API_KEY": "injected-by-union"})
    verdict = sc.run(plan, env)
    assert failing(verdict) == ["no secret env names"]
    assert verdict.reason == "platform injects _UNION_EAGER_API_KEY"
    assert "injected-by-union" not in json.dumps(verdict.to_json())


def test_other_secret_names_alongside_the_union_key_are_listed_after_it() -> None:
    plan = make_plan(
        secret_names=["GITHUB_TOKEN", *_union_identity.INJECTED_VARS],
        platform_names=list(_union_identity.INJECTED_VARS),
    )
    env = sealed_probes(environ=lambda: {"_UNION_EAGER_API_KEY": "x", "GITHUB_TOKEN": "y"})
    assert sc.run(plan, env).reason == "platform injects _UNION_EAGER_API_KEY; also present: GITHUB_TOKEN"


def test_an_ordinary_secret_name_keeps_the_prefixed_reason() -> None:
    env = sealed_probes(environ=lambda: {"GITHUB_TOKEN": "x"})
    assert sc.run(make_plan(), env).reason == "no secret env names: present: GITHUB_TOKEN"


def test_a_secret_value_by_hash_in_the_environment_or_pid1_is_found_without_leaking_it() -> None:
    env = sealed_probes(environ=lambda: {"INNOCENT_NAME": "s3cret-value"})
    verdict = sc.run(make_plan(), env)
    assert failing(verdict) == ["no secret values"] and "INNOCENT_NAME" in verdict.reason
    pid1 = sealed_probes(pid1_environ=lambda: b"_UNION_EAGER_API_KEY=s3cret-value\0")
    verdict = sc.run(make_plan(), pid1)
    assert failing(verdict) == ["no secret values"] and "_UNION_EAGER_API_KEY" in verdict.reason
    assert "s3cret-value" not in json.dumps(verdict.to_json())


def test_an_unreadable_pid1_environment_is_not_enforced() -> None:
    probes = sealed_probes(pid1_environ=lambda: None)
    verdict = sc.run(make_plan(), probes)
    assert failing(verdict) == ["PID 1 environment read"] and "unchecked" in verdict.reason


def test_a_service_account_token_file_is_not_enforced() -> None:
    probes = sealed_probes(exists=lambda path: path == sc.SERVICE_ACCOUNT_TOKEN)
    assert failing(sc.run(make_plan(sa_token_path=sc.SERVICE_ACCOUNT_TOKEN), probes)) == [
        "no service account token"
    ]


def test_plan_and_verdict_survive_json() -> None:
    plan = make_plan()
    assert Plan.from_json(json.loads(json.dumps(plan.to_json()))) == plan
    verdict = Verdict(False, "r", [Check("c", False, "d")])
    assert Verdict.from_json(json.loads(json.dumps(verdict.to_json()))) == verdict
    assert Plan.from_json({}) == Plan()


def test_an_unpinned_identity_is_reported_as_such_and_records_what_was_observed() -> None:
    verdict = sc.run(make_plan(expected_identity=""), sealed_probes())
    identity = next(c for c in verdict.checks if c.name == "identity")
    assert verdict.enforced and identity.ok
    assert identity.detail == f"not pinned (observed {EMAIL})"


def test_a_pinned_identity_is_reported_with_its_email_and_scopes() -> None:
    identity = next(c for c in sc.run(make_plan(), sealed_probes()).checks if c.name == "identity")
    assert identity.ok and "not pinned" not in identity.detail and EMAIL in identity.detail
