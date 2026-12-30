"""`_seal_pod_spec`: the sealed role pod's shape, its admission checker and the Flyte templates."""

from __future__ import annotations

import copy
import dataclasses
import json
import sys
from typing import Any, cast

import pytest
from flyte import PodTemplate

from flyte_agent_factory import _profile, _seal_pod_spec
from flyte_agent_factory._profile_policy import Seal
from flyte_agent_factory._seal_pod_spec import PodShape, admissible, build_role_pod_spec

SHAPE = PodShape()


def _spec(shape: PodShape = SHAPE) -> dict[str, Any]:
    spec: dict[str, Any] = build_role_pod_spec(shape)["spec"]
    return spec


def _container(spec: dict[str, Any]) -> dict[str, Any]:
    container: dict[str, Any] = spec["containers"][0]
    return container


def test_the_spec_carries_the_egress_label_and_no_token():
    pod = build_role_pod_spec(SHAPE)
    assert pod["metadata"]["labels"] == {"factory-egress": "none"}
    assert pod["spec"]["automountServiceAccountToken"] is False
    assert pod["spec"]["enableServiceLinks"] is False


def test_the_egress_label_is_configurable():
    shape = dataclasses.replace(SHAPE, egress_label="example.org/sealed=yes")
    assert build_role_pod_spec(shape)["metadata"]["labels"] == {"example.org/sealed": "yes"}


def test_the_spec_is_non_root_baseline():
    spec = _spec()
    assert spec["securityContext"] == {
        "runAsNonRoot": True,
        "runAsUser": 1000,
        "runAsGroup": 1000,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    assert _container(spec)["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "privileged": False,
        "capabilities": {"drop": ["ALL"]},
    }
    assert not any(spec[f] for f in ("hostNetwork", "hostPID", "hostIPC"))


def test_the_run_as_user_follows_the_shape():
    spec = _spec(dataclasses.replace(SHAPE, run_as_user=4242))
    assert spec["securityContext"]["runAsUser"] == spec["securityContext"]["runAsGroup"] == 4242


def test_nothing_is_mounted_and_no_secret_or_environment_is_set():
    text = json.dumps(build_role_pod_spec(SHAPE))
    spec = _spec()
    assert "volumes" not in spec and "volumeMounts" not in _container(spec)
    assert "env" not in _container(spec)
    for word in ("hostPath", "secret", "Unconfined", "appArmor", "token"):
        assert word not in text.replace("automountServiceAccountToken", "")


def test_service_account_and_runtime_class_only_when_set():
    assert "serviceAccountName" not in _spec() and "runtimeClassName" not in _spec()
    spec = _spec(dataclasses.replace(SHAPE, service_account="sealed-role", runtime_class="gvisor"))
    assert spec["serviceAccountName"] == "sealed-role"
    assert spec["runtimeClassName"] == "gvisor"


def test_dns_none_uses_a_dead_resolver_and_pinned_hosts():
    spec = _spec()
    assert spec["dnsPolicy"] == "None"
    assert spec["dnsConfig"] == {"nameservers": ["127.0.0.1"]}
    aliases = {a["ip"]: a["hostnames"] for a in spec["hostAliases"]}
    assert aliases["199.36.153.8"] == [
        "storage.googleapis.com",
        "www.googleapis.com",
        "oauth2.googleapis.com",
    ]
    assert aliases["169.254.169.254"] == ["metadata.google.internal"]


def test_dns_cluster_uses_the_cluster_resolver_and_no_aliases():
    spec = _spec(dataclasses.replace(SHAPE, dns="cluster"))
    assert spec["dnsPolicy"] == "ClusterFirst"
    assert "dnsConfig" not in spec and "hostAliases" not in spec


def test_our_spec_is_admissible():
    assert admissible(build_role_pod_spec(SHAPE)) == []
    assert (
        admissible(build_role_pod_spec(dataclasses.replace(SHAPE, service_account="a", runtime_class="b")))
        == []
    )


def _mutated(mutate) -> list[str]:
    pod = copy.deepcopy(build_role_pod_spec(SHAPE))
    mutate(pod)
    return admissible(pod)


VIOLATIONS = {
    "hostNetwork": lambda p: p["spec"].update(hostNetwork=True),
    "hostPID": lambda p: p["spec"].update(hostPID=True),
    "hostIPC": lambda p: p["spec"].update(hostIPC=True),
    "automountServiceAccountToken": lambda p: p["spec"].pop("automountServiceAccountToken"),
    "volumes": lambda p: p["spec"].update(volumes=[{"name": "v", "hostPath": {"path": "/"}}]),
    "pod runAsNonRoot": lambda p: p["spec"]["securityContext"].update(runAsNonRoot=False),
    "pod runAsUser is 0": lambda p: p["spec"]["securityContext"].update(runAsUser=0),
    "pod seccompProfile is Unconfined": lambda p: p["spec"]["securityContext"].update(
        seccompProfile={"type": "Unconfined"}
    ),
    "pod appArmorProfile is Unconfined": lambda p: p["spec"]["securityContext"].update(
        appArmorProfile={"type": "Unconfined"}
    ),
    "privileged": lambda p: p["spec"]["containers"][0]["securityContext"].update(privileged=True),
    "allowPrivilegeEscalation": lambda p: p["spec"]["containers"][0]["securityContext"].update(
        allowPrivilegeEscalation=True
    ),
    "container primary runAsUser is 0": lambda p: p["spec"]["containers"][0]["securityContext"].update(
        runAsUser=0
    ),
    "does not drop ALL": lambda p: p["spec"]["containers"][0]["securityContext"].update(
        capabilities={"drop": ["NET_RAW"]}
    ),
    "adds capabilities": lambda p: p["spec"]["containers"][0]["securityContext"]["capabilities"].update(
        add=["NET_BIND_SERVICE"]
    ),
    "mounts volumes": lambda p: p["spec"]["containers"][0].update(
        volumeMounts=[{"name": "v", "mountPath": "/v"}]
    ),
    "hostPort": lambda p: p["spec"]["containers"][0].update(ports=[{"containerPort": 1, "hostPort": 1}]),
    "container primary appArmorProfile is Unconfined": lambda p: p["spec"]["containers"][0][
        "securityContext"
    ].update(appArmorProfile={"type": "Unconfined"}),
    "label is missing": lambda p: p["metadata"].update(labels={}),
    "annotation container.apparmor.security.beta.kubernetes.io/primary is unconfined": lambda p: p[
        "metadata"
    ].update(annotations={"container.apparmor.security.beta.kubernetes.io/primary": "unconfined"}),
    "env TOKEN reads a secret": lambda p: p["spec"]["containers"][0].update(
        env=[{"name": "TOKEN", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}}]
    ),
    "envFrom reads a secret": lambda p: p["spec"]["containers"][0].update(
        envFrom=[{"secretRef": {"name": "s"}}]
    ),
    "no containers": lambda p: p["spec"].update(containers=[]),
    "shareProcessNamespace": lambda p: p["spec"].update(shareProcessNamespace=True),
    "pod sets sysctls": lambda p: p["spec"]["securityContext"].update(
        sysctls=[{"name": "kernel.shm_rmid_forced", "value": "0"}]
    ),
    "procMount is Unmasked": lambda p: p["spec"]["containers"][0]["securityContext"].update(
        procMount="Unmasked"
    ),
    "pod seLinuxOptions type spc_t": lambda p: p["spec"]["securityContext"].update(
        seLinuxOptions={"type": "spc_t"}
    ),
    "container primary seLinuxOptions sets a user or role": lambda p: p["spec"]["containers"][0][
        "securityContext"
    ].update(seLinuxOptions={"user": "system_u"}),
    "container i allowPrivilegeEscalation": lambda p: p["spec"].update(initContainers=[{"name": "i"}]),
    "dnsPolicy is 'ClusterFirst'": lambda p: p["spec"].update(dnsPolicy="ClusterFirst"),
    "dnsPolicy is 'Default'": lambda p: p["spec"].update(dnsPolicy="Default"),
    "dnsPolicy is None": lambda p: p["spec"].pop("dnsPolicy"),
    "dnsConfig is {'nameservers': ['8.8.8.8']}": lambda p: p["spec"].update(
        dnsConfig={"nameservers": ["8.8.8.8"]}
    ),
    "hostAliases differ": lambda p: p["spec"].pop("hostAliases"),
}


@pytest.mark.parametrize("needle", VIOLATIONS)
def test_admissible_flags_each_violation(needle):
    problems = _mutated(VIOLATIONS[needle])
    assert any(needle in problem for problem in problems), problems


def test_admissible_flags_a_privileged_sidecar_not_only_the_primary():
    def add(p):
        p["spec"]["containers"].append({"name": "side", "securityContext": {"privileged": True}})

    assert any("side is privileged" in p for p in _mutated(add))


def test_admissible_flags_a_pod_with_no_run_as_user():
    def remove(p):
        for context in (p["spec"]["securityContext"], p["spec"]["containers"][0]["securityContext"]):
            context.pop("runAsUser", None)

    assert any("no runAsUser" in p for p in _mutated(remove))


def test_admissible_accepts_a_run_as_user_set_only_on_the_pod():
    def move(p):
        p["spec"]["containers"][0]["securityContext"].pop("runAsUser", None)
        p["spec"]["securityContext"]["runAsUser"] = 1000

    assert _mutated(move) == []


def test_admissible_flags_a_privileged_ephemeral_container():
    def add(p):
        p["spec"]["ephemeralContainers"] = [{"name": "debug", "securityContext": {"privileged": True}}]

    assert any("debug is privileged" in p for p in _mutated(add))


def test_the_default_shape_is_admissible():
    assert admissible(build_role_pod_spec(_seal_pod_spec.build_shape_from_profile(None))) == []


def test_admissible_flags_an_empty_spec():
    assert admissible({}) != []


def test_role_template_refuses_an_inadmissible_pod(monkeypatch):
    monkeypatch.setattr(_seal_pod_spec, "admissible", lambda spec, shape=None: ["bad"])
    with pytest.raises(_seal_pod_spec.NotAdmissibleError, match="not admissible"):
        _seal_pod_spec.build_role_template(SHAPE)


def test_role_template_builds_the_kubernetes_spec_lazily_and_serializes():
    template = _seal_pod_spec.build_role_template(dataclasses.replace(SHAPE, service_account="sealed-role"))
    assert template.labels == {"factory-egress": "none"}
    assert template.primary_container_name == "primary"
    assert "factory-egress" in repr(template)
    spec = template.pod_spec
    assert spec is not None
    assert spec.automount_service_account_token is False
    assert spec.service_account_name == "sealed-role"
    assert spec.dns_policy == "None"
    assert spec.host_aliases is not None
    assert spec.host_aliases[0].hostnames is not None
    assert spec.host_aliases[0].hostnames[0] == "storage.googleapis.com"
    context = spec.containers[0].security_context
    assert context is not None and context.capabilities is not None
    assert context.capabilities.drop == ["ALL"]
    k8s = template.to_k8s_pod()
    assert k8s.primary_container_name == "primary"
    assert dict(k8s.metadata.labels) == {"factory-egress": "none"}


def test_the_template_does_not_import_kubernetes_until_read():
    code = (
        "import sys; from flyte_agent_factory import _seal_pod_spec as m;"
        "t = m.build_role_template(m.PodShape()); assert 'kubernetes' not in sys.modules; t.pod_spec;"
        "assert 'kubernetes' in sys.modules"
    )
    import subprocess
    from pathlib import Path

    src = str(Path(__file__).resolve().parents[1] / "src")
    subprocess.run([sys.executable, "-c", code], check=True, env={"PYTHONPATH": src})


def test_relay_template_is_labels_only():
    template = _seal_pod_spec.build_relay_template(SHAPE)
    assert template.labels == {"factory-seal-relay": "true"}
    assert template.annotations is None
    spec = template.pod_spec
    assert spec is not None
    assert [c.name for c in spec.containers] == ["primary"]
    assert not any((spec.volumes, spec.service_account_name, spec.security_context, spec.containers[0].env))
    assert template.to_k8s_pod().metadata.labels["factory-seal-relay"] == "true"
    assert _seal_pod_spec.build_relay_template(
        dataclasses.replace(SHAPE, relay_label="x/relay=1")
    ).labels == {"x/relay": "1"}


def test_the_shape_is_the_profiles_seal_table():
    text = (
        (_profile.PROFILES_DIR.parent / "tests/profiles/work.toml").read_text()
        + '\n[seal]\negress_label = "a=b"\nrelay_port = 20000\nservice_account = "sealed"\ndns = "cluster"\n'
    )
    shape = _seal_pod_spec.build_shape_from_profile(_profile.parse(text, "x.toml"))
    assert (shape.egress_label, shape.relay_port, shape.service_account, shape.dns) == (
        "a=b", 20000, "sealed", "cluster",
    )  # fmt: skip
    assert _seal_pod_spec.build_shape_from_profile(None) == PodShape()
    seal_keys = set(Seal.__dataclass_fields__) - {"workspace_repo"}
    assert set(PodShape.__dataclass_fields__) == seal_keys


def test_sealed_env_holds_no_secret_and_carries_the_role_template():
    from flyte_agent_factory import agent

    env = agent.sealed_env
    assert not env.secrets
    assert isinstance(env.pod_template, PodTemplate)
    assert env.pod_template.labels == {"factory-egress": "none"}
    names = " ".join(env.env_vars or {}).upper()
    for word in ("TOKEN", "SECRET", "KEY", "PASSWORD", "CREDENTIAL"):
        assert word not in names


def test_sealed_role_pod_reaches_the_entry_lazily(monkeypatch):
    import asyncio
    import types

    from flyte_agent_factory import agent

    calls = []

    async def main(relay, claim):
        calls.append((relay, claim))
        return 0

    monkeypatch.setitem(sys.modules, "flyte_agent_factory._seal_pod_entry", types.SimpleNamespace(main=main))
    monkeypatch.setattr(
        "flyte_agent_factory._seal_pod_entry",
        sys.modules["flyte_agent_factory._seal_pod_entry"],
        raising=False,
    )
    assert asyncio.run(agent.run_sealed_role_pod.func("http://10.0.0.1:18555", "claim")) == 0
    assert calls == [("http://10.0.0.1:18555", "claim")]


def test_role_template_pickles_without_the_built_pod_spec() -> None:
    # A script run ships the task pickled; the built V1PodSpec would need `kubernetes` to unpickle.
    import pickle

    template = _seal_pod_spec.build_role_template(_seal_pod_spec.PodShape())
    built = template.pod_spec
    assert built is not None
    state = cast(dict[str, Any], template.__getstate__())
    assert state["_spec"] is None
    again = pickle.loads(pickle.dumps(template))
    assert again.labels == template.labels
    assert again.pod_spec.to_dict() == built.to_dict()


@pytest.mark.parametrize("labels", [{"other": "x"}, {"factory-egress": "allow"}, {"factory-egress": ""}])
def test_admissible_requires_the_shapes_egress_label_key_and_value(labels):
    problems = _mutated(lambda p: p["metadata"].update(labels=labels))
    assert any("egress label is missing" in problem for problem in problems), problems


def test_admissible_checks_the_label_of_the_shape_it_is_given():
    shape = dataclasses.replace(SHAPE, egress_label="sealed=yes")
    spec = build_role_pod_spec(shape)
    assert admissible(spec, shape) == []
    assert admissible(spec) != []  # the default shape's label is not on it


CLUSTER_DNS = dataclasses.replace(SHAPE, dns="cluster")


def _set(field: str, value: Any):
    return lambda spec: spec.update({field: value})


def _first_alias(change):
    return lambda spec: change(spec["hostAliases"][0])


DNS_MUTATIONS = [
    pytest.param(
        SHAPE, _set("dnsConfig", {"nameservers": ["127.0.0.1", "8.8.8.8"]}), "dnsConfig", id="2nd-ns"
    ),
    pytest.param(SHAPE, _set("dnsConfig", {"nameservers": ["10.0.0.10"]}), "dnsConfig", id="live-resolver"),
    pytest.param(
        SHAPE,
        _set("dnsConfig", {"nameservers": ["127.0.0.1"], "searches": ["svc.cluster.local"]}),
        "dnsConfig",
        id="search-domains",
    ),
    pytest.param(SHAPE, lambda spec: spec.pop("dnsConfig"), "dnsConfig", id="no-dnsConfig"),
    pytest.param(SHAPE, lambda spec: spec["hostAliases"].pop(), "hostAliases", id="one-alias-fewer"),
    pytest.param(
        SHAPE,
        lambda spec: spec["hostAliases"].append({"ip": "203.0.113.9", "hostnames": ["x.example"]}),
        "hostAliases",
        id="one-alias-more",
    ),
    pytest.param(SHAPE, _first_alias(lambda a: a.update(ip="203.0.113.7")), "hostAliases", id="alias-ip"),
    pytest.param(
        SHAPE,
        _first_alias(lambda a: a["hostnames"].append("evil.example")),
        "hostAliases",
        id="hostname-added",
    ),
    pytest.param(
        CLUSTER_DNS,
        _set("hostAliases", [{"ip": "203.0.113.7", "hostnames": ["x.example"]}]),
        "hostAliases",
        id="cluster-aliases-added",
    ),
    pytest.param(
        CLUSTER_DNS, _set("dnsConfig", {"nameservers": ["8.8.8.8"]}), "dnsConfig", id="cluster-resolver-added"
    ),
    pytest.param(CLUSTER_DNS, _set("dnsPolicy", "None"), "dnsPolicy", id="cluster-dnsPolicy-None"),
]


@pytest.mark.parametrize(("shape", "mutate", "needle"), DNS_MUTATIONS)
def test_admissible_flags_dns_that_differs_from_the_shape(shape, mutate, needle):
    pod = copy.deepcopy(build_role_pod_spec(shape))
    assert admissible(pod, shape) == []
    mutate(pod["spec"])
    problems = admissible(pod, shape)
    assert any(needle in problem for problem in problems), problems


def test_admissible_reads_the_dns_of_the_shape_it_is_given():
    spec = build_role_pod_spec(CLUSTER_DNS)
    assert admissible(spec, CLUSTER_DNS) == []
    assert any("dnsPolicy" in problem for problem in admissible(spec))  # the default shape wants "None"
