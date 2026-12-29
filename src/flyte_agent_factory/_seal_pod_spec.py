"""The pod a sealed role's engine runs in: its shape, and the checker that says it is what it claims.

A sealed role runs in its own pod, marked by the egress label (`factory-egress: none`), with no service
account token, no Flyte secret, no volume and a pod-security-standards *baseline* posture. What it may reach
is decided by the NetworkPolicy `_seal_netpol` renders for the same `PodShape`; the pod only carries the
label that policy selects. docs/seal-pod-design.md §6 and §7 say why each field is there.

Everything here is pure except `build_role_template` and `build_relay_template`, which hand Flyte a
`PodTemplate`. Like `_state_pod.StateVolumeTemplate`, they build the Kubernetes objects only when Flyte reads
`pod_spec`, so importing this module needs no `kubernetes` package.
"""

from __future__ import annotations

import copy
import inspect
import json
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import flyte

from ._profile_policy import DEFAULT_HOST_ALIASES, DEFAULT_METADATA_EGRESS

if TYPE_CHECKING:
    from kubernetes.client import V1PodSpec

    from ._profile import Profile

#: Flyte injects the task's image and command into the container with this name.
PRIMARY_CONTAINER = "primary"
#: The dead resolver of a `dns = "none"` pod: names resolve only through `hostAliases`.
DEAD_RESOLVER = "127.0.0.1"
#: A pod spec field that is `true` here breaks the sealed pod's isolation from the node (PSS baseline).
_HOST_NAMESPACE_FIELDS = ("hostNetwork", "hostPID", "hostIPC")
#: The SELinux types the pod-security-standards baseline allows ("" is no type set).
_BASELINE_SELINUX_TYPES = frozenset(
    {"", "container_t", "container_init_t", "container_kvm_t", "container_engine_t"}
)


@dataclass(frozen=True)
class PodShape:
    """What a sealed role's pod and its NetworkPolicy are built from: the `[seal]` keys, parsed.

    The fields are `_profile_policy.Seal`'s, minus `workspace_repo`; `egress_label` and `relay_label` are
    `key=value` strings and `host_aliases` is `((ip, (name, ...)), ...)`.
    """

    egress_label: str = "factory-egress=none"
    relay_label: str = "factory-seal-relay=true"
    relay_port: int = 18555
    namespace: str = "flyte"
    service_account: str = ""
    expected_identity: str = ""
    runtime_class: str = ""
    run_as_user: int = 1000
    dns: str = "none"
    host_aliases: tuple[tuple[str, tuple[str, ...]], ...] = DEFAULT_HOST_ALIASES
    storage_cidrs: tuple[str, ...] = ("199.36.153.8/30",)
    storage_port: int = 443
    metadata_egress: tuple[str, ...] = DEFAULT_METADATA_EGRESS
    probe_ttl_s: int = 3600
    author_sync_s: int = 300
    author_interruptible: bool = False

    @property
    def egress(self) -> tuple[str, str]:
        """The `(key, value)` of the label that puts a pod under the deny-egress policy."""
        return split_label(self.egress_label)

    @property
    def relay(self) -> tuple[str, str]:
        """The `(key, value)` of the label a relay (harness) pod carries."""
        return split_label(self.relay_label)


def split_label(label: str) -> tuple[str, str]:
    """Return `(key, value)` of a `key=value` label (the profile has validated its syntax)."""
    key, _, value = label.partition("=")
    return key, value


def build_shape_from_profile(profile: Profile | None) -> PodShape:
    """Return the shape `profile`'s `[seal]` asks for; the defaults when there is no profile."""
    if profile is None:
        return PodShape()
    seal = profile.seal
    return PodShape(
        **{name: getattr(seal, name) for name in PodShape.__dataclass_fields__},
    )


def build_role_pod_spec(shape: PodShape) -> dict[str, Any]:
    """Return the role pod as Kubernetes JSON: `{"metadata": {"labels": ...}, "spec": {...}}`.

    Carries no volume, no secret, no environment and no AppArmor profile (the runtime default applies).
    `runAsUser` is explicit because `runAsNonRoot` cannot be checked against an image's named `USER`.
    """
    key, value = shape.egress
    spec: dict[str, Any] = {
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "hostNetwork": False,
        "hostPID": False,
        "hostIPC": False,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": shape.run_as_user,
            "runAsGroup": shape.run_as_user,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [
            {
                "name": PRIMARY_CONTAINER,
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "privileged": False,
                    "capabilities": {"drop": ["ALL"]},
                },
            }
        ],
    }
    if shape.service_account:
        spec["serviceAccountName"] = shape.service_account
    if shape.runtime_class:
        spec["runtimeClassName"] = shape.runtime_class
    if shape.dns == "none":
        spec["dnsPolicy"] = "None"
        spec["dnsConfig"] = {"nameservers": [DEAD_RESOLVER]}
        if shape.host_aliases:
            spec["hostAliases"] = [{"ip": ip, "hostnames": list(names)} for ip, names in shape.host_aliases]
    else:
        spec["dnsPolicy"] = "ClusterFirst"
    return {"metadata": {"labels": {key: value}}, "spec": spec}


class NotAdmissibleError(ValueError):
    """The sealed role pod spec breaks what `admissible` requires; the role is not launched."""


#: The pre-1.30 per-container AppArmor annotation, still honoured by many clusters.
_APPARMOR_ANNOTATION_PREFIX = "container.apparmor.security.beta.kubernetes.io/"


def admissible(spec: dict[str, Any], shape: PodShape | None = None) -> list[str]:
    """Return the ways `spec` (a `build_role_pod_spec` result) breaks the pod-security-standards baseline.

    Empty means admissible. Beyond the baseline it also requires what the sealed pod promises: the egress
    label of `shape` (the default shape when not given) is present with its value, the DNS the shape
    decides (`dns = "none"`: `dnsPolicy: None`, only the dead resolver and exactly the shape's
    `hostAliases`; otherwise `ClusterFirst` with no `dnsConfig` or `hostAliases`), the service account
    token is not mounted, no volume of any kind, a non-root user (an explicit, non-zero
    `runAsUser`, at the pod or on every container), `allowPrivilegeEscalation: false` and `drop: [ALL]` on
    every container (ephemeral ones too), a seccomp profile that is not `Unconfined`, no AppArmor profile
    that is `Unconfined` (field or legacy annotation), no container
    environment drawn from a Secret (`secretKeyRef`, `envFrom.secretRef`), no `sysctls` at all, no
    `shareProcessNamespace`, `procMount` only `Default`, and an SELinux type the baseline allows with no
    custom SELinux user or role.
    """
    problems: list[str] = []
    pod = spec.get("spec") or {}
    labels = (spec.get("metadata") or {}).get("labels") or {}
    shape = shape or PodShape()
    key, value = shape.egress
    if labels.get(key) != value:
        problems.append(f"the egress label is missing or wrong: expected {key}={value}")
    _check_dns(pod, shape, problems)
    annotations = (spec.get("metadata") or {}).get("annotations") or {}
    for name, profile in annotations.items():
        if name.startswith(_APPARMOR_ANNOTATION_PREFIX) and str(profile) == "unconfined":
            problems.append(f"annotation {name} is unconfined")
    for field in _HOST_NAMESPACE_FIELDS:
        if pod.get(field):
            problems.append(f"{field} is true")
    if pod.get("shareProcessNamespace"):
        problems.append("shareProcessNamespace is true")
    if pod.get("automountServiceAccountToken") is not False:
        problems.append("automountServiceAccountToken is not false")
    if pod.get("volumes"):
        problems.append("the pod has volumes")
    context = pod.get("securityContext") or {}
    if context.get("runAsNonRoot") is not True:
        problems.append("pod runAsNonRoot is not true")
    if context.get("runAsUser") == 0:
        problems.append("pod runAsUser is 0")
    if context.get("sysctls"):
        problems.append("pod sets sysctls")
    _check_profiles(context, "pod", problems)
    containers = [
        *pod.get("containers", []),
        *pod.get("initContainers", []),
        *pod.get("ephemeralContainers", []),
    ]
    if not pod.get("containers"):
        problems.append("the pod has no containers")
    for container in containers:
        _check_container(container, context.get("runAsUser"), problems)
    return problems


def _check_dns(pod: dict[str, Any], shape: PodShape, problems: list[str]) -> None:
    """Add a problem for each way the pod's DNS differs from what `shape` decides (stated, not rebuilt)."""
    aliases = tuple((a.get("ip"), tuple(a.get("hostnames") or ())) for a in pod.get("hostAliases") or ())
    if shape.dns == "none":
        if pod.get("dnsPolicy") != "None":
            problems.append(f"dnsPolicy is {pod.get('dnsPolicy')!r}, expected 'None'")
        if pod.get("dnsConfig") != {"nameservers": [DEAD_RESOLVER]}:
            problems.append(f"dnsConfig is {pod.get('dnsConfig')!r}, expected only the dead resolver")
        if aliases != shape.host_aliases:
            problems.append("hostAliases differ from the shape's host aliases")
        return
    if pod.get("dnsPolicy") != "ClusterFirst":
        problems.append(f"dnsPolicy is {pod.get('dnsPolicy')!r}, expected 'ClusterFirst'")
    if "dnsConfig" in pod:
        problems.append("dnsConfig is set on a cluster-DNS pod")
    if "hostAliases" in pod:
        problems.append("hostAliases are set on a cluster-DNS pod")


def _check_profiles(context: dict[str, Any], where: str, problems: list[str]) -> None:
    if (context.get("seccompProfile") or {}).get("type") == "Unconfined":
        problems.append(f"{where} seccompProfile is Unconfined")
    if (context.get("appArmorProfile") or {}).get("type") == "Unconfined":
        problems.append(f"{where} appArmorProfile is Unconfined")
    selinux = context.get("seLinuxOptions") or {}
    if selinux.get("type", "") not in _BASELINE_SELINUX_TYPES:
        problems.append(f"{where} seLinuxOptions type {selinux['type']} is not baseline")
    if selinux.get("user") or selinux.get("role"):
        problems.append(f"{where} seLinuxOptions sets a user or role")


def _check_container(container: dict[str, Any], pod_user: int | None, problems: list[str]) -> None:
    name = container.get("name", "?")
    context = container.get("securityContext") or {}
    if context.get("privileged"):
        problems.append(f"container {name} is privileged")
    if context.get("allowPrivilegeEscalation") is not False:
        problems.append(f"container {name} allowPrivilegeEscalation is not false")
    user = context.get("runAsUser", pod_user)  # the container's own setting wins over the pod's
    if user is None:
        # `runAsNonRoot` alone cannot be checked against an image's named `USER`: it must be explicit.
        problems.append(f"container {name} has no runAsUser, in itself or the pod")
    elif user == 0:
        problems.append(f"container {name} runAsUser is 0")
    if context.get("runAsNonRoot") is False:
        problems.append(f"container {name} runAsNonRoot is false")
    if context.get("procMount", "Default") != "Default":
        problems.append(f"container {name} procMount is {context['procMount']}")
    capabilities = context.get("capabilities") or {}
    if "ALL" not in (capabilities.get("drop") or []):
        problems.append(f"container {name} does not drop ALL capabilities")
    added = set(capabilities.get("add") or [])
    if added:
        problems.append(f"container {name} adds capabilities {sorted(added)}")
    if container.get("volumeMounts"):
        problems.append(f"container {name} mounts volumes")
    for variable in container.get("env") or []:
        if (variable.get("valueFrom") or {}).get("secretKeyRef"):
            problems.append(f"container {name} env {variable.get('name', '?')} reads a secret")
    for source in container.get("envFrom") or []:
        if source.get("secretRef"):
            problems.append(f"container {name} envFrom reads a secret")
    for port in container.get("ports") or []:
        if port.get("hostPort"):
            problems.append(f"container {name} uses hostPort {port['hostPort']}")
    _check_profiles(context, f"container {name}", problems)


def _convert_to_v1_pod_spec(spec: dict[str, Any]) -> V1PodSpec:
    """Return `spec` (Kubernetes JSON) as a `V1PodSpec`, through the client's own deserializer."""
    from kubernetes.client import ApiClient

    client = ApiClient()
    text = json.dumps(spec)
    # The public `deserialize` changed between client releases (`kubernetes>=31` is allowed): older read the
    # `.data` of an HTTP response, newer ones take the body text and a content type.
    # Typed `Any` because the installed stubs describe only one of the two signatures.
    deserialize: Any = client.deserialize
    pod: V1PodSpec
    if "content_type" in inspect.signature(deserialize).parameters:
        pod = deserialize(text, "V1PodSpec", "application/json")
    else:
        pod = deserialize(SimpleNamespace(data=text), "V1PodSpec")
    return pod


class _LazyPodTemplate(flyte.PodTemplate):
    """A `PodTemplate` whose `V1PodSpec` is built when Flyte first reads it (see the module docstring)."""

    def __init__(self, pod_json: dict[str, Any], labels: dict[str, str]) -> None:
        self._spec: V1PodSpec | None = None
        self._pod_json = pod_json
        super().__init__(primary_container_name=PRIMARY_CONTAINER, labels=labels)

    @property
    def pod_spec(self) -> V1PodSpec:
        if self._spec is None:
            self._spec = _convert_to_v1_pod_spec(self._pod_json)
        return self._spec

    @pod_spec.setter
    def pod_spec(self, value: V1PodSpec | None) -> None:
        self._spec = value

    def __getstate__(self) -> dict[str, Any]:
        # A script run pickles the task, template included, into its code bundle. Drop the built `V1PodSpec`
        # so unpickling needs no `kubernetes`: the spec is rebuilt from the JSON when something reads it.
        state = dict(self.__dict__)
        state["_spec"] = None
        return state

    def __repr__(self) -> str:
        # The dataclass repr would read `pod_spec`, and so import `kubernetes`.
        return f"{type(self).__name__}(labels={self.labels})"


def build_role_template(shape: PodShape) -> flyte.PodTemplate:
    """Return the pod template of `sealed_env`: the role pod, which must be `admissible`."""
    pod = build_role_pod_spec(shape)
    problems = admissible(pod, shape)
    if problems:
        # A raise, not an assert: the check must hold under `python -O` too.
        raise NotAdmissibleError(f"the sealed role pod is not admissible: {problems}")
    return _LazyPodTemplate(copy.deepcopy(pod["spec"]), dict(pod["metadata"]["labels"]))


def build_relay_template(shape: PodShape) -> flyte.PodTemplate:
    """Return the template of a pod that hosts a relay: just the label role pods are let reach."""
    key, value = shape.relay
    # A bare primary container: Flyte serializes a template with no containers at all as an invalid pod.
    return _LazyPodTemplate({"containers": [{"name": PRIMARY_CONTAINER}]}, {key: value})
