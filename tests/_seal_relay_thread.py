"""A real `Relay` on its own event-loop thread, for tests with blocking clients (`http.client`, `git`).

`RelayThread` listens on an ephemeral TCP port on 127.0.0.1 and registers roles; `RelayHandle` is what a
test holds for one role: its port, its key and its log, and a small keyed HTTP client. The relay is the real
one, aimed at fake upstreams through its test-only constructor arguments.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from flyte_agent_factory import _seal_model
from flyte_agent_factory._seal_relay import Claim, Relay, RelayRole
from flyte_agent_factory._seal_spec import SealSpec

CREDENTIAL = "real-oauth-credential-9f3a"


async def no_session(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, role: RelayRole) -> None:
    """A session hook for tests that never claim: closes the connection."""
    writer.close()


def make_role(
    root: Path, spec: SealSpec, role_id: str = "r1", *, kind: str = "author", **overrides: Any
) -> RelayRole:
    """Return a role logging under `root / role_id`, with the fake credential."""
    fields: dict[str, Any] = {
        "role_id": role_id,
        "spec": spec,
        "kind": kind,
        "engine": "claude",
        "log_dir": root / role_id,
        "credential": lambda: _seal_model.Credential(CREDENTIAL),
        "push_auth": None,
        "bridge_dir": None,
        "on_session": no_session,
    }
    fields.update(overrides)
    return RelayRole(**fields)


class RelayHandle:
    """One registered role as a client sees it."""

    def __init__(self, port: int, claim: Claim, role: RelayRole) -> None:
        self.port, self.claim, self.role = port, claim, role
        self.key = claim.key
        self.log = role.log_dir / "proxy.jsonl"
        self.guard_log = role.log_dir / "guard.jsonl"

    def request(
        self,
        method: str,
        target: str,
        headers: dict[str, str] | None = None,
        body: Any = None,
        *,
        keyed: bool = True,
        **kwargs: Any,
    ) -> tuple[http.client.HTTPResponse, bytes]:
        """Send one request; a path target gets the `/k/<key>` prefix unless `keyed=False`.

        Returns once the relay has logged the request: the log line is written just after the response
        goes out, so a client that read it straight away could otherwise see the log one line short.
        """
        if keyed and target.startswith("/"):
            target = f"/k/{self.key}{target}"
        before = len(self.lines())
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        connection.request(method, target, body=body, headers=headers or {}, **kwargs)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        self.wait_for_lines(before + 1)
        return response, data

    def lines(self) -> list[dict[str, Any]]:
        """The `proxy.jsonl` lines so far."""
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def wait_for_lines(self, count: int, seconds: float = 5.0) -> list[dict[str, Any]]:
        """Return the log once it has `count` lines (or what it has after `seconds`)."""
        deadline = time.monotonic() + seconds
        while len(lines := self.lines()) < count and time.monotonic() < deadline:
            time.sleep(0.01)
        return lines


class RelayThread:
    """Context manager: `with RelayThread(**relay_kwargs) as relays:` then `relays.add(role)` per role."""

    def __init__(self, **relay_kwargs: Any) -> None:
        self.relay = Relay(advertise_host="127.0.0.1", **relay_kwargs)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="test-relay", daemon=True)

    def call(self, function: Callable[..., Any], *args: Any) -> Any:
        """Run a plain function on the relay's loop and return its result."""
        return asyncio.run_coroutine_threadsafe(self._run(function, *args), self._loop).result(timeout=30)

    @staticmethod
    async def _run(function: Callable[..., Any], *args: Any) -> Any:
        return function(*args)

    def __enter__(self) -> RelayThread:
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self.relay.start("127.0.0.1", 0), self._loop).result(timeout=30)
        return self

    def add(self, role: RelayRole) -> RelayHandle:
        """Register `role` and return its handle."""
        claim = self.call(self.relay.register, role)
        return RelayHandle(self.relay.port, claim, role)

    def __exit__(self, *exc: object) -> None:
        asyncio.run_coroutine_threadsafe(self.relay.stop(), self._loop).result(timeout=30)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=10)
        self._loop.close()
