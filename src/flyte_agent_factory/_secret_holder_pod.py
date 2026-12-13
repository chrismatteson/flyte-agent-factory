"""Pod identity of a lease holder, and the proof of death it makes possible.

A holder records which pod and container it runs in when it acquires the account. A recoverer later asks the
Kubernetes API whether that container can still be running. Everything `agy` starts lives inside the
holder's container, so once that container has restarted, or its pod is gone, no descendant can still use the
credential. Any API error or ambiguity means "not proven": recovery then stays manual.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._gemini_secret import _get_field

log = logging.getLogger(__name__)

_NAMESPACE_FILE = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")
_LABEL = r"[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?"
_MAX_RESTARTS = 10**9


@dataclass(frozen=True)
class PodIdentity:
    """Which container of which pod holds the lease."""

    namespace: str
    pod: str
    uid: str
    container: str
    restarts: int

    def encode(self) -> str:
        return json.dumps(
            [self.namespace, self.pod, self.uid, self.container, self.restarts], separators=(",", ":")
        )


def parse(text: str) -> PodIdentity | None:
    """Decode a recorded identity; "" is no identity. A malformed record raises ValueError."""
    if not text:
        return None
    fields = json.loads(text)
    if not isinstance(fields, list) or len(fields) != 5:
        raise ValueError("malformed pod identity")
    namespace, pod, uid, container, restarts = fields
    if (
        not all(isinstance(x, str) and len(x) <= 253 for x in (namespace, pod, uid, container))
        or not re.fullmatch(_LABEL, namespace)
        or not re.fullmatch(_LABEL, pod)
        or not re.fullmatch(r"[0-9A-Za-z-]+", uid)
        or not re.fullmatch(_LABEL, container)
        or not isinstance(restarts, int)
        or isinstance(restarts, bool)
        or not 0 <= restarts <= _MAX_RESTARTS
    ):
        raise ValueError("malformed pod identity")
    identity = PodIdentity(namespace, pod, uid, container, restarts)
    if identity.encode() != text:
        raise ValueError("malformed pod identity")
    return identity


def _container_restarts(pod: Any, container: str) -> int | None:
    for status in _get_field(_get_field(pod, "status"), "container_statuses") or []:
        if _get_field(status, "name") == container:
            count = _get_field(status, "restart_count")
            return count if isinstance(count, int) and not isinstance(count, bool) else None
    return None


def discover(pods: Any, env: Mapping[str, str]) -> PodIdentity | None:
    """Read this pod through the API; None when it cannot be identified, which leaves recovery manual.

    POD_NAMESPACE, POD_NAME and POD_UID are the downward API's; HOSTNAME is the pod name in an ordinary
    pod. A pod with several containers needs POD_CONTAINER to say which one runs the agent.
    """
    from kubernetes.client.exceptions import ApiException
    from urllib3.exceptions import HTTPError

    try:
        namespace = env.get("POD_NAMESPACE") or _NAMESPACE_FILE.read_text().strip()
        name = env.get("POD_NAME") or env.get("HOSTNAME", "")
        pod = pods.read_namespaced_pod(name, namespace)
        uid = _get_field(_get_field(pod, "metadata"), "uid")
        if env.get("POD_UID") and env["POD_UID"] != uid:
            raise ValueError("POD_UID does not match the pod read from the API")
        statuses = _get_field(_get_field(pod, "status"), "container_statuses") or []
        container = env.get("POD_CONTAINER") or (
            _get_field(statuses[0], "name") if len(statuses) == 1 else ""
        )
        restarts = _container_restarts(pod, container)
        if restarts is None:
            raise ValueError("agent container not found in the pod status")
        identity = PodIdentity(namespace, name, uid, container, restarts)
        parse(identity.encode())
        return identity
    except (
        ApiException,
        HTTPError,
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        LookupError,
        RuntimeError,
    ) as exc:
        # Any failure means "unknown": never block the start on it.
        log.warning("Gemini holder pod identity unavailable; crash recovery will be manual: %s", exc)
        return None


def holder_is_dead(pods: Any, recorded: str) -> bool:
    """Return True only when the API shows the recorded container cannot still be running."""
    from kubernetes.client.exceptions import ApiException
    from urllib3.exceptions import HTTPError

    try:
        identity = parse(recorded)
    except ValueError:
        return False
    if identity is None:
        return False
    try:
        pod = pods.read_namespaced_pod(identity.pod, identity.namespace)
    except ApiException as exc:
        return bool(exc.status == 404)
    except (HTTPError, OSError, ValueError, TypeError, LookupError, RuntimeError):
        return False
    try:
        uid = _get_field(_get_field(pod, "metadata"), "uid")
        if not isinstance(uid, str) or not uid:
            return False
        if uid != identity.uid:
            return True
        if _get_field(_get_field(pod, "status"), "phase") in ("Succeeded", "Failed"):
            return True
        restarts = _container_restarts(pod, identity.container)
        return restarts is not None and restarts > identity.restarts
    except (AttributeError, TypeError, LookupError, RuntimeError):
        return False
