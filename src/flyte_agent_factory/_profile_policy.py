"""The profile's `[gardening]`, `[judgement]`, `[seal]` and `[gemini]` tables."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from . import _names
from . import _policy as _model_policy

ENGINES = ("claude", "codex", "gemini")

NO_GEMINI_FOR_CAP = (
    "[concurrency] per_engine names gemini, but the profile has no [gemini] "
    "(add its account, or remove the cap)"
)


def find_gemini_pins(policy: Mapping[str, str]) -> list[str]:
    """Return the pin keys of `policy` set to gemini (`DELEGATE_ENGINE`, `JUDGE_ENGINE` and so on).

    `QA_DIFFERENT_ENGINE` is a switch and `ADMITTED_ENGINE` a note, not pins. A key may carry the
    `AGENT_FACTORY_` prefix, as a launch's normalised policy does.
    """
    pins = {k.removeprefix(_names.PREFIX): v for k, v in policy.items()}
    return sorted(
        k
        for k, v in pins.items()
        if k.endswith("_ENGINE")
        and k not in ("QA_DIFFERENT_ENGINE", "ADMITTED_ENGINE")
        and normalize_engine(v) == "gemini"
    )


def word_gemini_pins(keys: list[str]) -> str:
    """Why a profile without `[gemini]` cannot pin `keys` to gemini."""
    return (
        f"{', '.join(keys)} pins gemini, but the profile has no [gemini] (add its account, or remove the pin)"
    )


def find_pin_problem(merged: Mapping[str, str], slot_env: str, has_codex: bool, has_gemini: bool) -> str:
    """Return why a slot's merged policy pins an engine the profile has no credential for, or "".

    `has_gemini` is whether the profile has `[gemini]`.
    """
    if merged.get("COORDINATOR_ENGINE") == "codex" and not has_codex:
        return (
            f"[[slots]] {slot_env} pins COORDINATOR_ENGINE=codex but has no codex_login "
            "and the profile has no codex_token"
        )
    if not has_gemini and (pins := find_gemini_pins(merged)):
        return word_gemini_pins(pins)
    return ""


def normalize_engine(value: str) -> str:
    """Return an engine name as `ENGINES` spells it (a pin may be written ` Codex `)."""
    return value.strip().lower()


class PolicyError(ValueError):
    """A policy table is invalid. `_profile.parse` turns it into a `ProfileError`."""


@dataclass(frozen=True)
class Gardening:
    """How hard the weekly gardening project (`_gardening`) is guaranteed a slot."""

    min_runs_per_week: int = 1
    max_days_between: int = 7
    escalate_on_regression: bool = True
    max_open_issues: int = 10


#: The aliases a sealed pod's `/etc/hosts` carries instead of a resolver: Google's private VIP for the storage
#: and auth APIs, the GCE metadata server by its name. (`dns = "none"`: a role pod resolves nothing else.)
DEFAULT_HOST_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("199.36.153.8", ("storage.googleapis.com", "www.googleapis.com", "oauth2.googleapis.com")),
    ("169.254.169.254", ("metadata.google.internal",)),
)
DEFAULT_METADATA_EGRESS = ("169.254.169.254/32:80", "169.254.169.252/32:988")


@dataclass(frozen=True)
class Seal:
    """`[seal]`: where sealed benchmark projects live, and the shape of the pod a sealed role runs in.

    `workspace_repo = "owner/name"` is the empty benchmark repo, never the regular workspace repo: its history
    holds earlier attempts a sealed project must not see. The other keys are read by `_seal_pod_spec` (the
    pod) and `_seal_netpol` (the NetworkPolicy that enforces it); docs/k8s-native-seal-cluster.md says what
    each means on a cluster.
    """

    workspace_repo: str = ""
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


_OWNER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
_DNS_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")
_DNS_NAME = re.compile(rf"{_DNS_LABEL.pattern}(\.{_DNS_LABEL.pattern})*")


def valid_namespace(value: str) -> bool:
    """Say whether `value` is a namespace name: a DNS-1123 label of at most 63 characters."""
    return len(value) <= 63 and _DNS_LABEL.fullmatch(value) is not None


#: A Kubernetes label key (optionally `prefix/`) or value: alphanumerics with `-_.` inside, 63 characters.
_LABEL_PART = re.compile(r"[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?")


def _read_seal_str(table: Mapping[str, Any], key: str, default: str) -> str:
    value = table.get(key, default)
    if not isinstance(value, str):
        raise PolicyError(f"[seal] {key} must be a string, got {value!r}")
    return value


def _read_seal_int(table: Mapping[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise PolicyError(f"[seal] {key} must be an integer from {low} to {high}, got {value!r}")
    return value


def _read_seal_bool(table: Mapping[str, Any], key: str) -> bool:
    value = table.get(key, False)
    if not isinstance(value, bool):
        raise PolicyError(f"[seal] {key} must be true or false, got {value!r}")
    return value


def _read_seal_str_list(table: Mapping[str, Any], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    value = table.get(key, list(default))
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise PolicyError(f"[seal] {key} must be a list of strings, got {value!r}")
    return tuple(value)


def _read_seal_label(table: Mapping[str, Any], key: str, default: str) -> str:
    value = _read_seal_str(table, key, default)
    name, sep, label_value = value.partition("=")
    prefix, _, short = name.rpartition("/")
    if not (
        sep
        and _LABEL_PART.fullmatch(short)
        and _LABEL_PART.fullmatch(label_value)
        and (not prefix or _DNS_NAME.fullmatch(prefix))
    ):
        raise PolicyError(f"[seal] {key} must be key=value, a Kubernetes label, got {value!r}")
    return value


def split_host_port(value: str) -> tuple[str, int]:
    """Return `(host, port)` of `host:port`; raise ValueError when the port is not 1-65535."""
    host, _, port = value.rpartition(":")
    if not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"not host:port: {value!r}")
    return host, int(port)


def _parse_seal_host_aliases(value: object) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Parse `host_aliases = { "<ip>" = ["name", ...] }` (an IP and the names `/etc/hosts` pins to it)."""
    if not isinstance(value, Mapping):
        raise PolicyError(f"[seal] host_aliases must be a table of ip = [names], got {value!r}")
    aliases = []
    for ip, names in value.items():
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            raise PolicyError(f"[seal] host_aliases key must be an IP address, got {ip!r}") from None
        if (
            not isinstance(names, list)
            or not names
            or not all(isinstance(n, str) and _DNS_NAME.fullmatch(n) for n in names)
        ):
            raise PolicyError(f"[seal] host_aliases[{ip!r}] must be a list of host names, got {names!r}")
        aliases.append((ip, tuple(names)))
    return tuple(aliases)


def parse_seal(table: Mapping[str, Any]) -> Seal:
    """Parse `[seal]`; every key is validated, an unknown key is an error."""
    unknown = sorted(set(table) - set(Seal.__dataclass_fields__))
    if unknown:
        raise PolicyError(f"unknown key(s) in [seal]: {', '.join(unknown)}")
    repo = table.get("workspace_repo", "")
    if not isinstance(repo, str) or (repo and not _OWNER_NAME.fullmatch(repo)):
        raise PolicyError(f"[seal] workspace_repo must be owner/name, got {repo!r}")
    default = Seal()
    dns = _read_seal_str(table, "dns", default.dns)
    if dns not in ("none", "cluster"):
        raise PolicyError(f'[seal] dns must be "none" or "cluster", got {dns!r}')
    namespace = _read_seal_str(table, "namespace", default.namespace)
    if not valid_namespace(namespace):
        raise PolicyError(f"[seal] namespace must be a DNS-1123 label, got {namespace!r}")
    for key in ("service_account", "runtime_class"):
        value = _read_seal_str(table, key, "")
        if value and not _DNS_NAME.fullmatch(value):
            raise PolicyError(f"[seal] {key} must be a DNS-1123 name or empty, got {value!r}")
    storage_cidrs = _read_seal_str_list(table, "storage_cidrs", default.storage_cidrs)
    if not storage_cidrs:
        raise PolicyError("[seal] storage_cidrs must not be empty: a sealed role has to reach its bucket")
    for cidr in storage_cidrs:
        try:
            ipaddress.ip_network(cidr)
        except ValueError:
            raise PolicyError(f"[seal] storage_cidrs must hold CIDRs, got {cidr!r}") from None
    metadata_egress = _read_seal_str_list(table, "metadata_egress", default.metadata_egress)
    for entry in metadata_egress:
        try:
            ipaddress.ip_network(split_host_port(entry)[0])
        except ValueError:
            raise PolicyError(f"[seal] metadata_egress entries must be cidr:port, got {entry!r}") from None
    return Seal(
        workspace_repo=repo,
        egress_label=_read_seal_label(table, "egress_label", default.egress_label),
        relay_label=_read_seal_label(table, "relay_label", default.relay_label),
        relay_port=_read_seal_int(
            table, "relay_port", default.relay_port, 1024, 65534
        ),  # the probe uses port + 1
        namespace=namespace,
        service_account=_read_seal_str(table, "service_account", ""),
        expected_identity=_read_seal_str(table, "expected_identity", ""),
        runtime_class=_read_seal_str(table, "runtime_class", ""),
        run_as_user=_read_seal_int(table, "run_as_user", default.run_as_user, 1, 2**31 - 1),
        dns=dns,
        host_aliases=(
            _parse_seal_host_aliases(table["host_aliases"])
            if "host_aliases" in table
            else default.host_aliases
        ),
        storage_cidrs=storage_cidrs,
        storage_port=_read_seal_int(table, "storage_port", default.storage_port, 1, 65535),
        metadata_egress=metadata_egress,
        probe_ttl_s=_read_seal_int(table, "probe_ttl_s", default.probe_ttl_s, 1, 86400 * 7),
        author_sync_s=_read_seal_int(table, "author_sync_s", default.author_sync_s, 1, 86400),
        author_interruptible=_read_seal_bool(table, "author_interruptible"),
    )


@dataclass(frozen=True)
class JudgementPolicy:
    """Extras to the judge's built-in rules (`_judgement`); a profile adds to them and cannot remove any."""

    owner_reserved: tuple[str, ...] = ()
    standing_direction: tuple[str, ...] = ()


def parse_gardening(table: Mapping[str, Any]) -> Gardening:
    """Parse `[gardening]`, refusing unknown keys and out-of-range values."""
    unknown = sorted(set(table) - set(Gardening.__dataclass_fields__))
    if unknown:
        raise PolicyError(f"unknown key(s) in [gardening]: {', '.join(unknown)}")
    values = dict(table)
    for key, minimum in (("min_runs_per_week", 0), ("max_days_between", 1), ("max_open_issues", 0)):
        value = values.get(key, getattr(Gardening, key))
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise PolicyError(f"[gardening] {key} must be an integer of at least {minimum}")
    if not isinstance(values.get("escalate_on_regression", True), bool):
        raise PolicyError("[gardening] escalate_on_regression must be a boolean")
    return Gardening(**values)


def parse_judgement(table: Mapping[str, Any]) -> JudgementPolicy:
    """Parse `[judgement]`: each key a list of non-empty strings, stripped."""
    unknown = sorted(set(table) - set(JudgementPolicy.__dataclass_fields__))
    if unknown:
        raise PolicyError(f"unknown key(s) in [judgement]: {', '.join(unknown)}")
    lists: dict[str, tuple[str, ...]] = {}
    for key, value in table.items():
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
            raise PolicyError(f"[judgement] {key} must be a list of non-empty strings")
        lists[key] = tuple(v.strip() for v in value)
    return JudgementPolicy(**lists)


def parse_gemini(data: Mapping[str, Any]) -> str:
    """Parse the optional Gemini reporting account."""
    if "gemini" not in data:
        return ""
    table = data["gemini"]
    if table is None:
        raise PolicyError("missing table [gemini]")
    if not isinstance(table, dict):
        raise PolicyError("[gemini] must be a table")
    # `_profile.parse` drops a legacy [gemini.credential] table with a warning before this runs.
    unknown = sorted(set(table) - {"account", "mode", "project", "location"})
    if unknown:
        raise PolicyError(f"unknown key(s) in [gemini]: {', '.join(unknown)}")
    if "account" not in table:
        raise PolicyError("missing key 'account' in [gemini]")
    account = table["account"]
    if not isinstance(account, str) or not account.strip():
        raise PolicyError("[gemini] account must be a non-empty string")
    account = account.strip()
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", account):
        raise PolicyError(
            "[gemini] account must be a nonsecret identifier "
            "(lowercase letters, digits, hyphens; at most 64 characters)"
        )
    return account


def parse_gemini_mode(data: Mapping[str, Any]) -> tuple[str, str, str]:
    """Validate the selected authentication mode and its nonsecret metadata."""
    table = data.get("gemini", {})
    mode = table.get("mode", "subscription")
    if not isinstance(mode, str) or mode not in ("subscription", "api_key", "adc"):
        raise PolicyError("[gemini] mode must be subscription, api_key or adc")
    if mode in ("subscription", "api_key"):
        if "project" in table or "location" in table:
            raise PolicyError("[gemini] project and location are only valid for adc")
        return mode, "", ""
    project, location = table.get("project"), table.get("location")
    if not isinstance(project, str) or not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project):
        raise PolicyError("[gemini] adc requires a valid project identifier")
    if not isinstance(location, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", location):
        raise PolicyError("[gemini] adc requires a valid location identifier")
    return mode, project, location


def find_gemini_problem(key: str, value: str) -> str:
    """Why a Gemini model or thinking policy value is malformed, or "" when it is fine (or not one)."""
    value = value.strip()
    if key.endswith("_GEMINI_MODEL") and value and not _model_policy._MODEL_ID.fullmatch(value):
        return "is not a valid model"
    if key.endswith("_GEMINI_THINKING") and value.lower() not in ("", *_model_policy.GEMINI_THINKING):
        return f"is not a thinking level; use one of: {', '.join(_model_policy.GEMINI_THINKING)}"
    return ""
