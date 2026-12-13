"""Nonsecret Kubernetes target for a Gemini credential."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Target:
    """One key in an existing Kubernetes Secret."""

    backend: str
    namespace: str
    name: str
    key: str


def valid(namespace: str, name: str, key: str) -> bool:
    """Check the target locally; the Kubernetes client does not validate these names."""
    label = r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?"
    return (
        isinstance(namespace, str)
        and len(namespace) <= 63
        and bool(re.fullmatch(label, namespace))
        and isinstance(name, str)
        and len(name) <= 253
        and all(len(part) <= 63 and re.fullmatch(label, part) for part in name.split("."))
        and isinstance(key, str)
        and len(key) <= 253
        and key not in (".", "..", "state", "holder", "operation", "expires", "holder_pod")
        and bool(re.fullmatch(r"[A-Za-z0-9._-]+", key))
    )
