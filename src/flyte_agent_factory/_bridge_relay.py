"""The bridge CLIs' second transport: HTTP to the sealed author's relay instead of files in the bridge dir.

A sealed author runs in a pod that shares no disk with the supervisor, so `ask-human`, `flyte-note`,
`ci-status` and the rest cannot write `requests/` themselves. When `AGENT_FACTORY_BRIDGE_RELAY` is set (to
`<relay>/k/<key>/bridge`, by `_seal_role`) they POST each request, and GET each answer, through the relay
(`_seal_relay`'s bridge routes), which writes and reads the real bridge dir in the project pod. Without it
nothing changes: the CLIs use files. The supervisor side is the same either way.

Stdlib only and no import from `_bridge`: the CLIs run in a pod that has nothing but the code bundle.
`http.client` rather than `urllib.request`: the latter honours proxy variables, and this is a direct call.
"""

from __future__ import annotations

import http.client
import json
import os
import urllib.parse
from typing import Any

RELAY_ENV = "AGENT_FACTORY_BRIDGE_RELAY"
_TIMEOUT_S = 30.0


def read_bridge_url() -> str:
    """Return the relay's bridge URL, or "" when this process uses files."""
    return os.environ.get(RELAY_ENV, "")


def _connect(sub: str, name: str) -> tuple[http.client.HTTPConnection, str]:
    url = urllib.parse.urlsplit(read_bridge_url())
    if url.scheme != "http" or not url.hostname:
        raise OSError(f"{RELAY_ENV} is not an http URL")
    # Quoted: a name is one path segment, whatever the caller built it from.
    path = f"{url.path.rstrip('/')}/{urllib.parse.quote(sub, safe='')}/{urllib.parse.quote(name, safe='')}"
    return http.client.HTTPConnection(url.hostname, url.port or 80, timeout=_TIMEOUT_S), path


def put(sub: str, name: str, obj: Any) -> None:
    """POST `obj` as `<sub>/<name>`; `OSError` when the relay refuses it or cannot be reached."""
    connection, path = _connect(sub, name)
    try:
        connection.request("POST", path, json.dumps(obj), {"Content-Type": "application/json"})
        response = connection.getresponse()
        detail = response.read(512).decode("utf-8", "replace").strip()
        if response.status != 200:
            raise OSError(f"the relay refused {sub}/{name}: {response.status} {detail}")
    finally:
        connection.close()


def get(sub: str, name: str) -> bytes | None:
    """Return `<sub>/<name>`'s bytes, or None when there is none yet (or the relay cannot be asked).

    A caller polls for an answer, so "not there" and "could not ask" read the same: look again later. A pod
    whose relay is gone ends within the channel's bound, which is what stops a poll that cannot succeed.
    """
    connection, path = _connect(sub, name)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        data = response.read()
        return data if response.status == 200 else None
    except (OSError, http.client.HTTPException):
        return None
    finally:
        connection.close()
