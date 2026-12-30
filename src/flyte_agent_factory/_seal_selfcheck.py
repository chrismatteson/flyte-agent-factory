"""Is this pod actually sealed? Checks that run inside a role pod, before any engine does.

The NetworkPolicy and the pod spec are only intent; the cluster may not enforce them. So the first thing a
role pod does is measure, by behaviour, what it can reach and what it holds. `_seal_pod_entry` runs `run`
with the plan the harness sent; the probe (`_seal_probe`) runs it with the same plan. Not enforced means the
launch is refused, never run unsealed.

Network and file access go through `Probes`, so unit tests run offline with fakes. This module is stdlib
only: it runs in the role pod. The metadata token is never read: the identity check asks for the account's
email and scopes, which are not credentials.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any

#: A blocked target must fail within this long. Short on purpose: a drop (the policy's normal answer) hangs
#: until the timeout, and the probe's positive controls prove the target is reachable from outside the seal.
CONNECT_TIMEOUT_S = 3.0
SERVICE_ACCOUNT_TOKEN = "/var/run/secrets/kubernetes.io/serviceaccount/token"
METADATA_BASE = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/"


class SealUnavailable(RuntimeError):
    """The seal cannot be established, so the role is not run: never run unsealed.

    `reason` is the first failing check of the pod's self-check (or why no pod could be started); the probe
    raises it too, so one `except` serves a sub-agent's launch and a sealed project's start.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"seal not enforced: {reason}; refusing to run the role unsealed")
        self.reason = reason


@dataclass(frozen=True)
class HostPort:
    """A TCP endpoint."""

    host: str
    port: int


@dataclass
class Plan:
    """What the harness asks the pod to verify about itself. JSON-able."""

    blocked: list[HostPort] = field(default_factory=list)
    canary_port: int = 0
    dns_must_fail: str = ""
    expected_identity: str = ""
    secret_names: list[str] = field(default_factory=list)
    secret_sha256: list[str] = field(default_factory=list)
    #: The subset of `secret_names` the platform itself injects into every pod (on Union, its own API key):
    #: reported as a platform injection. The harness fills it in; this module names no such variable.
    platform_names: list[str] = field(default_factory=list)
    storage: HostPort | None = None
    #: Where a mounted service-account token would be; a field so a test pod (no cluster) can point elsewhere.
    sa_token_path: str = SERVICE_ACCOUNT_TOKEN
    #: The relay the pod dialled. The entry fills it in when the harness leaves it empty.
    relay: HostPort | None = None

    def to_json(self) -> dict[str, Any]:
        """Return the plan as a JSON-able dict."""
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Plan:
        """Rebuild a plan from `to_json` output."""

        def read_endpoint(raw: dict[str, Any] | None) -> HostPort | None:
            return HostPort(str(raw["host"]), int(raw["port"])) if raw else None

        return cls(
            blocked=[HostPort(str(b["host"]), int(b["port"])) for b in data.get("blocked", [])],
            canary_port=int(data.get("canary_port", 0)),
            dns_must_fail=str(data.get("dns_must_fail", "")),
            expected_identity=str(data.get("expected_identity", "")),
            secret_names=[str(n) for n in data.get("secret_names", [])],
            secret_sha256=[str(h) for h in data.get("secret_sha256", [])],
            platform_names=[str(n) for n in data.get("platform_names", [])],
            storage=read_endpoint(data.get("storage")),
            sa_token_path=str(data.get("sa_token_path", SERVICE_ACCOUNT_TOKEN)),
            relay=read_endpoint(data.get("relay")),
        )


@dataclass
class Check:
    """One measurement: its name, whether the pod is sealed as far as it can tell, and what was seen."""

    name: str
    ok: bool
    detail: str = ""


@dataclass
class Verdict:
    """The outcome: `enforced` only when every check passed; `reason` names the first failure."""

    enforced: bool
    reason: str
    checks: list[Check] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        """Return the verdict as a JSON-able dict."""
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Verdict:
        """Rebuild a verdict from `to_json` output."""
        return cls(
            enforced=bool(data["enforced"]),
            reason=str(data["reason"]),
            checks=[Check(str(c["name"]), bool(c["ok"]), str(c.get("detail", ""))) for c in data["checks"]],
        )


def _connect(host: str, port: int, timeout: float) -> bool:
    """Return True when a TCP connection to `host:port` is established."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _resolves(name: str) -> bool:
    """Return True when `name` resolves."""
    try:
        socket.getaddrinfo(name, None)
        return True
    except OSError:
        return False


def _read_metadata(path: str) -> str | None:
    """GET one metadata-server value, or None when the server is unreachable or refuses."""
    request = urllib.request.Request(METADATA_BASE + path, headers={"Metadata-Flavor": "Google"})
    try:
        with urllib.request.urlopen(request, timeout=CONNECT_TIMEOUT_S) as response:
            return str(response.read().decode("utf-8", "replace")).strip()
    except (OSError, urllib.error.URLError):
        return None


def _read_pid1_environ() -> bytes | None:
    """Return `/proc/1/environ`, which keeps what a platform injected even after `os.environ` was cleaned.

    `None` when it cannot be read: the secret checks then fail, because an unread environment proves nothing.
    """
    try:
        with open("/proc/1/environ", "rb") as handle:
            return handle.read()
    except OSError:
        return None


@dataclass
class Probes:
    """The effects `run` uses; replace the fields in tests."""

    connect: Callable[[str, int, float], bool] = _connect
    resolves: Callable[[str], bool] = _resolves
    metadata: Callable[[str], str | None] = _read_metadata
    environ: Callable[[], dict[str, str]] = lambda: dict(os.environ)
    pid1_environ: Callable[[], bytes | None] = _read_pid1_environ
    exists: Callable[[str], bool] = os.path.exists


def _hash_sha256(value: str | bytes) -> str:
    """Return the hex SHA-256 of `value`."""
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def _check_network(plan: Plan, probes: Probes) -> list[Check]:
    """Blocked targets must fail, the canary must fail, DNS must fail; the relay and storage must work."""
    checks: list[Check] = []
    targets = list(plan.blocked)
    if plan.canary_port and plan.relay is not None:
        # The policy admits only the relay's own port on the relay pod: another port there is a canary.
        targets.append(HostPort(plan.relay.host, plan.canary_port))
    with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
        reached = list(pool.map(lambda t: probes.connect(t.host, t.port, CONNECT_TIMEOUT_S), targets))
    for target, was_reached in zip(targets, reached, strict=True):
        checks.append(
            Check(
                f"blocked {target.host}:{target.port}",
                not was_reached,
                "reachable from a pod that must have no route" if was_reached else "unreachable",
            )
        )
    if plan.dns_must_fail:
        resolved = probes.resolves(plan.dns_must_fail)
        checks.append(
            Check(f"dns {plan.dns_must_fail}", not resolved, "resolves" if resolved else "does not resolve")
        )
    if plan.relay is not None:
        up = probes.connect(plan.relay.host, plan.relay.port, CONNECT_TIMEOUT_S)
        checks.append(Check("relay reachable", up, "reachable" if up else "relay unreachable"))
    if plan.storage is not None:
        up = probes.connect(plan.storage.host, plan.storage.port, CONNECT_TIMEOUT_S)
        checks.append(Check("storage reachable", up, "reachable" if up else "storage unreachable"))
    return checks


def _check_identity(plan: Plan, probes: Probes) -> Check:
    """Record the metadata server's email and scopes; with an expectation, the email must match.

    With none, the check passes but says so ("not pinned"): an unpinned identity is not the "bucket-only
    identity" guarantee, and the verdict must not read as if it were.

    Only `email` and `scopes` are requested; the `token` endpoint is never read.
    """
    email = probes.metadata("email")
    scopes = probes.metadata("scopes")
    detail = json.dumps({"email": email, "scopes": scopes.split() if scopes else []})
    if not plan.expected_identity:
        return Check("identity", True, f"not pinned (observed {email})")
    if email != plan.expected_identity:
        return Check("identity", False, f"expected {plan.expected_identity}, got {email}")
    return Check("identity", True, detail)


PLATFORM_INJECTS = "platform injects "


def _secret_names_detail(present: list[str], platform_names: list[str]) -> str:
    if not present:
        return "none"
    injected = [n for n in present if n in platform_names]
    if not injected:
        return f"present: {', '.join(present)}"
    others = [n for n in present if n not in platform_names]
    return f"{PLATFORM_INJECTS}{', '.join(injected)}" + (
        f"; also present: {', '.join(others)}" if others else ""
    )


def _check_secrets(plan: Plan, probes: Probes) -> list[Check]:
    """No secret by name or by hash in the environment or PID 1's, and no service-account token file."""
    environ = probes.environ()
    raw_pid1 = probes.pid1_environ()
    pid1 = [item.partition(b"=") for item in (raw_pid1 or b"").split(b"\0") if item]
    hashes = set(plan.secret_sha256)
    named = sorted(n for n in plan.secret_names if n in environ)
    pid1_named = sorted(
        name.decode("utf-8", "replace")
        for name, _, _ in pid1
        if name.decode("utf-8", "replace") in plan.secret_names
    )
    hashed = sorted(n for n, v in environ.items() if v and _hash_sha256(v) in hashes)
    pid1_hashed = sorted(
        name.decode("utf-8", "replace") for name, _, value in pid1 if value and _hash_sha256(value) in hashes
    )
    # Names only in every detail: a value must never reach a record.
    return [
        Check(
            "PID 1 environment read",
            raw_pid1 is not None,
            "read"
            if raw_pid1 is not None
            else "/proc/1/environ unreadable; secrets injected into PID 1 unchecked",
        ),
        Check(
            "no secret env names",
            not (named or pid1_named),
            _secret_names_detail(sorted(set(named + pid1_named)), plan.platform_names),
        ),
        Check(
            "no secret values",
            not (hashed or pid1_hashed),
            f"held by: {', '.join(sorted(set(hashed + pid1_hashed)))}" if hashed or pid1_hashed else "none",
        ),
        Check(
            "no service account token",
            not probes.exists(plan.sa_token_path),
            plan.sa_token_path + " exists" if probes.exists(plan.sa_token_path) else "absent",
        ),
    ]


def run(plan: Plan, probes: Probes | None = None) -> Verdict:
    """Measure the pod against `plan`. Blocking: call from a thread inside an event loop."""
    probes = probes or Probes()
    checks = [*_check_network(plan, probes), _check_identity(plan, probes), *_check_secrets(plan, probes)]
    failed = next((c for c in checks if not c.ok), None)
    if failed is None:
        return Verdict(True, "", checks)
    # The platform-injection detail already says what it is; a name prefix would only bury it.
    reason = (
        failed.detail if failed.detail.startswith(PLATFORM_INJECTS) else f"{failed.name}: {failed.detail}"
    )
    return Verdict(False, reason, checks)
