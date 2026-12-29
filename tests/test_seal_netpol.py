"""`_seal_netpol` and `ops/seal_netpol.py`: the NetworkPolicy that enforces the sealed egress label."""

from __future__ import annotations

import dataclasses
import importlib.util
import json
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from flyte_agent_factory import _profile_policy, _seal_netpol
from flyte_agent_factory._seal_pod_spec import PodShape

ROOT = Path(__file__).resolve().parents[1]
COMMITTED = ROOT / "docs/seal/networkpolicy-gke.yaml"
SHAPE = PodShape()


def _ops():
    spec = importlib.util.spec_from_file_location("seal_netpol", ROOT / "ops/seal_netpol.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _rules(shape: PodShape = SHAPE) -> list[dict[str, Any]]:
    return cast(list[dict[str, Any]], _seal_netpol.render(shape, "flyte")["spec"]["egress"])


def test_it_is_an_egress_only_policy_on_the_egress_label():
    policy = _seal_netpol.render(SHAPE, "work")
    assert policy["apiVersion"] == "networking.k8s.io/v1" and policy["kind"] == "NetworkPolicy"
    assert policy["metadata"] == {"name": "factory-sealed-egress", "namespace": "work"}
    assert policy["spec"]["podSelector"] == {"matchLabels": {"factory-egress": "none"}}
    assert policy["spec"]["policyTypes"] == ["Egress"]


def test_the_rules_are_exactly_storage_metadata_and_the_relay():
    ports = [(r["to"], [(p["protocol"], p["port"]) for p in r["ports"]]) for r in _rules()]
    assert ports == [
        ([{"ipBlock": {"cidr": "199.36.153.8/30"}}], [("TCP", 443)]),
        ([{"ipBlock": {"cidr": "169.254.169.254/32"}}], [("TCP", 80)]),
        ([{"ipBlock": {"cidr": "169.254.169.252/32"}}], [("TCP", 988)]),
        ([{"podSelector": {"matchLabels": {"factory-seal-relay": "true"}}}], [("TCP", 18555)]),
    ]


def test_no_rule_reaches_a_namespace_or_dns():
    text = yaml.safe_dump(_seal_netpol.render(SHAPE, "flyte"))
    assert "namespaceSelector" not in text
    assert all(p["port"] != 53 for r in _rules() for p in r["ports"])


def test_dns_cluster_adds_only_kube_dns_in_kube_system():
    *rest, dns = _rules(dataclasses.replace(SHAPE, dns="cluster"))
    assert rest == _rules()
    assert dns == {
        "to": [
            {
                "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
            }
        ],
        "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
    }


def test_the_profile_values_reach_the_rules():
    shape = dataclasses.replace(
        SHAPE,
        egress_label="x/sealed=1",
        relay_label="x/relay=yes",
        relay_port=20001,
        storage_cidrs=("10.0.0.0/24", "10.0.1.0/24"),
        storage_port=8443,
        metadata_egress=("169.254.169.254/32:80", "169.254.170.23/32:80"),
    )
    policy = _seal_netpol.render(shape, "ns")
    assert policy["spec"]["podSelector"]["matchLabels"] == {"x/sealed": "1"}
    assert [
        (r["to"][0].get("ipBlock", {}).get("cidr"), r["ports"][0]["port"]) for r in _rules(shape)[:-1]
    ] == [
        ("10.0.0.0/24", 8443),
        ("10.0.1.0/24", 8443),
        ("169.254.169.254/32", 80),
        ("169.254.170.23/32", 80),
    ]
    assert _rules(shape)[-1] == {
        "to": [{"podSelector": {"matchLabels": {"x/relay": "yes"}}}],
        "ports": [{"protocol": "TCP", "port": 20001}],
    }


def test_the_yaml_round_trips():
    policy = _seal_netpol.render(SHAPE, "flyte")
    text = _seal_netpol.dump_yaml(policy)
    assert yaml.safe_load(text) == policy
    assert "factory-seal-relay: 'true'" in text  # a string, not a YAML boolean


def test_the_policy_is_a_valid_networkpolicy_object():
    from kubernetes.client import ApiClient

    for shape in (SHAPE, dataclasses.replace(SHAPE, dns="cluster")):
        text = _seal_netpol.dump_yaml(_seal_netpol.render(shape, "flyte"))
        policy = ApiClient().deserialize(
            json.dumps(yaml.safe_load(text)), "V1NetworkPolicy", "application/json"
        )
        assert policy.spec.policy_types == ["Egress"]
        assert ApiClient().sanitize_for_serialization(policy) == yaml.safe_load(text)


def test_the_committed_manifest_is_what_the_renderer_prints():
    assert COMMITTED.read_text() == _seal_netpol.dump_yaml(_seal_netpol.render(SHAPE, "flyte"))


def test_the_cli_prints_the_committed_manifest(capsys):
    assert _ops().main([]) == 0
    assert capsys.readouterr().out == COMMITTED.read_text()


def test_the_cli_takes_a_profile_and_a_namespace(tmp_path, capsys):
    profile = tmp_path / "p.toml"
    profile.write_text(
        (ROOT / "tests/profiles/work.toml").read_text()
        + '\n[seal]\nnamespace = "union"\nrelay_port = 20002\n'
    )
    assert _ops().main(["--profile", str(profile)]) == 0
    policy = yaml.safe_load(capsys.readouterr().out)
    assert policy["metadata"]["namespace"] == "union"
    assert policy["spec"]["egress"][-1]["ports"][0]["port"] == 20002
    assert _ops().main(["--profile", str(profile), "--namespace", "other"]) == 0
    assert yaml.safe_load(capsys.readouterr().out)["metadata"]["namespace"] == "other"


def test_the_cli_reports_an_unreadable_profile(tmp_path, capsys):
    assert _ops().main(["--profile", str(tmp_path / "missing.toml")]) == 2
    assert "seal_netpol:" in capsys.readouterr().err


@pytest.mark.parametrize("namespace", ["Bad NS;x", "", "UPPER", "-lead", "trail-", "a.b", "x" * 64])
def test_the_cli_refuses_a_namespace_that_is_not_a_dns_label(capsys, namespace):
    assert _ops().main([f"--namespace={namespace}"]) == 2
    out, err = capsys.readouterr()
    assert out == "" and "--namespace must be a DNS-1123 label" in err


def test_the_cli_and_the_profile_share_one_namespace_check():
    assert _profile_policy.valid_namespace("x" * 63)
    assert not _profile_policy.valid_namespace("x" * 64)
    assert _ops()._profile_policy.valid_namespace is _profile_policy.valid_namespace


def test_the_cluster_doc_names_the_policy_and_the_command():
    text = (ROOT / "docs/k8s-native-seal-cluster.md").read_text()
    for needle in ("ops/seal_netpol.py", "docs/seal/networkpolicy-gke.yaml", "factory-egress"):
        assert needle in text


@pytest.mark.parametrize("dns", ["none", "cluster"])
def test_no_rendering_has_a_catch_all_or_unconfigured_cidr(dns):
    shape = dataclasses.replace(SHAPE, dns=dns)
    allowed = set(shape.storage_cidrs) | {entry.rsplit(":", 1)[0] for entry in shape.metadata_egress}
    cidrs = [peer["ipBlock"]["cidr"] for r in _rules(shape) for peer in r["to"] if "ipBlock" in peer]
    assert cidrs and set(cidrs) <= allowed
    assert not {"0.0.0.0/0", "::/0"} & set(cidrs)
    assert all(
        "namespaceSelector" not in peer or peer.get("podSelector") == {"matchLabels": {"k8s-app": "kube-dns"}}
        for r in _rules(shape)
        for peer in r["to"]
    )
