"""The NetworkPolicy that makes the egress label mean something: render it for a `PodShape`.

Pods carrying the egress label may reach exactly: the object store, the metadata server, and the relay pods by
label on the relay port. No DNS rule unless `[seal] dns = "cluster"`; no namespace selector, so no Flyte API,
no kube API and nothing else in the cluster. docs/seal-pod-design.md §11; docs/k8s-native-seal-cluster.md says
who applies it.
"""

from __future__ import annotations

from typing import Any

import yaml

from ._profile_policy import split_host_port
from ._seal_pod_spec import PodShape

POLICY_NAME = "factory-sealed-egress"


def _render_ip_rule(cidr: str, port: int) -> dict[str, Any]:
    return {"to": [{"ipBlock": {"cidr": cidr}}], "ports": [{"protocol": "TCP", "port": port}]}


def render(shape: PodShape, namespace: str) -> dict[str, Any]:
    """Return the NetworkPolicy (`networking.k8s.io/v1`) for pods with `shape.egress_label` in `namespace`."""
    egress_key, egress_value = shape.egress
    relay_key, relay_value = shape.relay
    rules: list[dict[str, Any]] = [_render_ip_rule(cidr, shape.storage_port) for cidr in shape.storage_cidrs]
    for entry in shape.metadata_egress:
        cidr, port = split_host_port(entry)
        rules.append(_render_ip_rule(cidr, port))
    rules.append(
        {
            "to": [{"podSelector": {"matchLabels": {relay_key: relay_value}}}],
            "ports": [{"protocol": "TCP", "port": shape.relay_port}],
        }
    )
    if shape.dns == "cluster":
        rules.append(
            {
                "to": [
                    {
                        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                        "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
                    }
                ],
                "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
            }
        )
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": POLICY_NAME, "namespace": namespace},
        "spec": {
            "podSelector": {"matchLabels": {egress_key: egress_value}},
            "policyTypes": ["Egress"],
            "egress": rules,
        },
    }


def dump_yaml(policy: dict[str, Any]) -> str:
    """Return `policy` as the YAML `kubectl apply -f -` reads, keys in the order `render` built them."""
    return yaml.safe_dump(policy, sort_keys=False, default_flow_style=False)
