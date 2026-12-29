"""The relay over real TCP: keys, claims, the model route against a fake upstream, the bridge, the logs."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import ssl
import subprocess
from pathlib import Path
from typing import Any

import pytest

from flyte_agent_factory import _bridge, _bridge_common, _seal_guard, _seal_model, _seal_relay
from flyte_agent_factory._seal_relay import Claim, Relay, RelayRole
from flyte_agent_factory._seal_spec import SealSpec
from tests._seal_relay_thread import CREDENTIAL, make_role

SPEC = SealSpec.from_mapping(
    {
        "task_repo": "https://example.com/task.git",
        "base_sha": "a" * 40,
        "task_project": "Task_Project",
        "index_cutoff": "2025-03-01",
        "push_remote": "https://example.com/workspace.git",
        "forbidden_paths": ["/forbidden/**"],
    }
)
MESSAGES = "/v1/messages"


# --- a fake model upstream ------


class FakeUpstream:
    """An asyncio HTTP server that records requests and answers from `reply`."""

    def __init__(self, ssl_context: ssl.SSLContext | None = None) -> None:
        self.seen: list[dict[str, Any]] = []
        self.body = json.dumps({"id": "msg_1", "content": [{"type": "text", "text": "hi"}]}).encode()
        self.gate: asyncio.Event | None = None
        self.sse_chunks: list[bytes] | None = None
        self._ssl = ssl_context
        self._server: asyncio.Server | None = None
        self.port = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, ssl=self._ssl)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
            headers = {
                line.partition(":")[0].lower(): line.partition(":")[2].strip() for line in head[1:] if line
            }
            body = await reader.readexactly(int(headers.get("content-length", 0)))
            self.seen.append({"line": head[0], "headers": headers, "body": body})
            if self.sse_chunks is None:
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(self.body)}\r\nConnection: close\r\n\r\n".encode()
                    + self.body
                )
            else:
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                )
                for index, chunk in enumerate(self.sse_chunks):
                    if index == 1 and self.gate is not None:
                        await self.gate.wait()
                    writer.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    await writer.drain()
                writer.write(b"0\r\n\r\n")
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


# --- a minimal raw client ------


async def send(
    port: int,
    method: str,
    target: str,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    *,
    chunked: bool = False,
) -> tuple[int, dict[str, str], bytes]:
    """One request over a fresh connection; returns (status, headers, body read to EOF)."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    lines = [f"{method} {target} HTTP/1.1", "Host: relay"]
    lines += [f"{name}: {value}" for name, value in (headers or {}).items()]
    if chunked:
        lines.append("Transfer-Encoding: chunked")
        payload = (
            b"".join(f"{len(part):x}\r\n".encode() + part + b"\r\n" for part in (body[:5], body[5:]) if part)
            + b"0\r\n\r\n"
        )
    else:
        lines.append(f"Content-Length: {len(body)}")
        payload = body
    writer.write("\r\n".join(lines).encode() + b"\r\n\r\n" + payload)
    await writer.drain()
    status, response_headers, data = await _read_response(reader)
    writer.close()
    return status, response_headers, data


async def _read_response(reader: asyncio.StreamReader) -> tuple[int, dict[str, str], bytes]:
    head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
    headers = {line.partition(":")[0].lower(): line.partition(":")[2].strip() for line in head[1:] if line}
    return int(head[0].split()[1]), headers, await reader.read()


def payload(**fields: Any) -> bytes:
    return json.dumps({"model": "claude-test", "messages": [], **fields}).encode()


# --- fixtures ------


class Env:
    """A relay aimed at a fake upstream, with a claude role and a helper to register more."""

    def __init__(self, relay: Relay, upstream: FakeUpstream, root: Path) -> None:
        self.relay, self.upstream, self.root = relay, upstream, root
        self.sessions: list[RelayRole] = []

    def add(self, role_id: str = "r1", **overrides: Any) -> tuple[Claim, RelayRole]:
        async def on_session(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter, role: RelayRole
        ) -> None:
            self.sessions.append(role)
            writer.write(b"hello")  # something to read after the upgrade
            await writer.drain()

        role = make_role(self.root, SPEC, role_id, on_session=on_session, **overrides)
        return self.relay.register(role), role

    def log(self, role: RelayRole, name: str = "proxy.jsonl") -> list[dict[str, Any]]:
        path = role.log_dir / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def bearer(self, claim: Claim, **headers: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {claim.key}", "Content-Type": "application/json", **headers}


@pytest.fixture
async def env(tmp_path):
    upstream = FakeUpstream()
    await upstream.start()
    routes = {
        "claude": _seal_model.Upstream(
            f"http://127.0.0.1:{upstream.port}", _seal_model.UPSTREAMS["claude"].routes
        )
    }
    routes["codex"] = _seal_model.Upstream(
        f"http://127.0.0.1:{upstream.port}", {"/codex/responses": "/backend-api/codex/responses"}
    )
    relay = Relay(upstreams=routes, advertise_host="127.0.0.1", allow_http_upstreams_for_tests=True)
    await relay.start("127.0.0.1", 0)
    yield Env(relay, upstream, tmp_path)
    if upstream.gate is not None:
        upstream.gate.set()  # a failed streaming test must not leave the fake waiting, or `stop` waits for it
    await relay.stop()
    await upstream.stop()


# --- model route ------


async def test_a_model_request_reaches_the_upstream_with_the_credential_and_never_the_key(env):
    claim, role = env.add()
    status, headers, data = await send(
        env.relay.port,
        "POST",
        f"{MESSAGES}?beta=true",
        env.bearer(
            claim, **{"anthropic-beta": "claude-code-20250219,oauth-2025-04-20", "X-Api-Key": claim.key}
        ),
        payload(),
    )
    assert status == 200 and json.loads(data)["id"] == "msg_1"
    assert headers["connection"] == "close"
    (seen,) = env.upstream.seen
    assert seen["line"] == "POST /v1/messages?beta=true HTTP/1.1"
    assert seen["headers"]["authorization"] == f"Bearer {CREDENTIAL}"
    assert seen["headers"]["anthropic-beta"] == "claude-code-20250219,oauth-2025-04-20"
    assert "x-api-key" not in seen["headers"]
    assert claim.key not in json.dumps({**seen, "body": seen["body"].decode()}, default=str)
    assert json.loads(seen["body"])["model"] == "claude-test"


async def test_count_tokens_is_a_model_route_and_other_v1_paths_are_not(env):
    claim, _ = env.add()
    assert (await send(env.relay.port, "POST", "/v1/messages/count_tokens", env.bearer(claim), payload()))[
        0
    ] == 200
    for path in ("/v1/complete", "/v1/models", "/v1/messages/batches", "/codex/responses"):
        assert (await send(env.relay.port, "POST", path, env.bearer(claim), payload()))[0] == 403, path
    assert len(env.upstream.seen) == 1


async def test_a_codex_request_carries_the_account_id_and_the_swapped_bearer(env):
    credential = _seal_model.Credential("codex-access-token", account_id="acct-9")
    claim, _ = env.add(engine="codex", credential=lambda: credential)
    headers = {**env.bearer(claim), "chatgpt-account-id": "attacker"}
    body = json.dumps({"model": "gpt", "input": [], "tools": [{"type": "function", "name": "f"}]}).encode()
    status, _, _ = await send(env.relay.port, "POST", "/codex/responses", headers, body)
    assert status == 200
    (seen,) = env.upstream.seen
    assert seen["line"] == "POST /backend-api/codex/responses HTTP/1.1"
    assert seen["headers"]["authorization"] == "Bearer codex-access-token"
    assert seen["headers"]["chatgpt-account-id"] == "acct-9"
    assert (await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), payload()))[
        0
    ] == 403  # not Claude's route


async def test_the_credential_is_read_per_request(env):
    tokens = iter(["first", "second"])
    claim, _ = env.add(credential=lambda: _seal_model.Credential(next(tokens)))
    for _ in range(2):
        await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), payload())
    assert [seen["headers"]["authorization"] for seen in env.upstream.seen] == [
        "Bearer first",
        "Bearer second",
    ]


async def test_a_credential_that_cannot_be_read_is_a_502_that_says_nothing(env):
    def broken() -> _seal_model.Credential:
        raise OSError("/secret/path/auth.json is unreadable")

    claim, role = env.add(credential=broken)
    status, _, data = await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), payload())
    assert status == 502 and b"secret" not in data
    assert env.upstream.seen == []
    assert env.log(role)[-1]["refused"] == "no-credential"


async def test_a_chunked_request_body_is_reframed_for_the_upstream(env):
    claim, _ = env.add()
    status, _, _ = await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), payload(), chunked=True)
    assert status == 200
    (seen,) = env.upstream.seen
    assert "transfer-encoding" not in seen["headers"]
    assert json.loads(seen["body"])["model"] == "claude-test"


@pytest.mark.parametrize(
    "framing",
    [
        pytest.param(b"zz\r\nabc\r\n0\r\n\r\n", id="non-hex-size"),
        pytest.param(b"-5\r\nabcde\r\n0\r\n\r\n", id="negative-size"),
        pytest.param(b"\r\nabc\r\n0\r\n\r\n", id="empty-size"),
        pytest.param(b"0x3\r\nabc\r\n0\r\n\r\n", id="prefixed-size"),
        pytest.param(b"a\r\nabc", id="truncated-chunk"),
        pytest.param(b"3\r\nabcXY0\r\n\r\n", id="no-crlf-after-chunk"),
    ],
)
async def test_a_malformed_chunked_body_is_a_400_and_the_relay_serves_the_next_request(env, framing):
    claim, role = env.add()
    reader, writer = await asyncio.open_connection("127.0.0.1", env.relay.port)
    auth = f"Authorization: Bearer {claim.key}"
    head = f"POST {MESSAGES} HTTP/1.1\r\nHost: r\r\n{auth}\r\nTransfer-Encoding: chunked\r\n\r\n"
    writer.write(head.encode() + framing)
    writer.write_eof()  # a truncated body ends here, rather than waiting out the read timeout
    status, _, _ = await asyncio.wait_for(_read_response(reader), 10)
    writer.close()
    assert status == 400
    assert env.upstream.seen == [] and env.log(role)[-1]["refused"] == "bad-chunk"
    claim, _ = env.add("r2")
    status, _, _ = await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), payload(), chunked=True)
    assert status == 200 and len(env.upstream.seen) == 1


async def _send_short(port: int, head: str, body: bytes, *, stall: bool) -> int:
    """Send `head` and a body shorter than it declares, then end it (EOF) or leave it open (a stall)."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(head.encode() + body)
    if not stall:
        writer.write_eof()
    await writer.drain()
    status, _, _ = await asyncio.wait_for(_read_response(reader), 10)
    writer.close()
    return status


SHORT_MODEL_BODIES = [
    pytest.param("Content-Length: 100", b'{"model":"x"', False, "short-body", id="length-eof"),
    pytest.param("Content-Length: 100", b'{"model":"x"', True, "short-body", id="length-stalled"),
    pytest.param("Transfer-Encoding: chunked", b"a\r\nabc", False, "bad-chunk", id="chunked-truncated"),
    pytest.param("Transfer-Encoding: chunked", b"a\r\nabc", True, "bad-chunk", id="chunked-stalled"),
]


@pytest.mark.parametrize(("framing", "body", "stall", "rule"), SHORT_MODEL_BODIES)
async def test_a_short_or_stalled_model_body_is_a_400_and_logs_no_error(
    env, monkeypatch, caplog, framing, body, stall, rule
):
    monkeypatch.setattr(_seal_relay, "_UPSTREAM_SECONDS", 0.05)
    caplog.set_level(logging.ERROR)
    claim, role = env.add()
    head = f"POST {MESSAGES} HTTP/1.1\r\nHost: r\r\nAuthorization: Bearer {claim.key}\r\n{framing}\r\n\r\n"
    assert await _send_short(env.relay.port, head, body, stall=stall) == 400
    assert env.upstream.seen == [] and env.log(role)[-1]["refused"] == rule
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    claim, _ = env.add("r2")
    status, _, _ = await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), payload())
    assert status == 200 and len(env.upstream.seen) == 1


@pytest.mark.parametrize("stall", [False, True], ids=["eof", "stalled"])
async def test_a_short_or_stalled_bridge_body_is_a_400_and_writes_nothing(bridge, monkeypatch, caplog, stall):
    env, claim, role, directory = bridge
    monkeypatch.setattr(_seal_relay, "_UPSTREAM_SECONDS", 0.05)
    caplog.set_level(logging.ERROR)
    target = f"/k/{claim.key}/bridge/requests/r1.json"
    head = f"POST {target} HTTP/1.1\r\nHost: r\r\nContent-Length: 100\r\n\r\n"
    assert await _send_short(env.relay.port, head, b'{"id": "r1"', stall=stall) == 400
    assert env.log(role)[-1]["refused"] == "short-body"
    assert not (directory / "requests").exists() or list((directory / "requests").iterdir()) == []
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    request = {"id": "r1", "question": "which colour?", "kind": "text"}
    status, _, _ = await send(env.relay.port, "POST", target, {}, json.dumps(request).encode())
    assert status == 200 and json.loads((directory / "requests" / "r1.json").read_text()) == request


async def test_the_response_streams_byte_for_byte_before_the_upstream_is_done(env):
    claim, _ = env.add()
    env.upstream.gate = asyncio.Event()
    env.upstream.sse_chunks = [b"event: a\ndata: 1\n\n", b"event: b\ndata: 2\n\n"]
    reader, writer = await asyncio.open_connection("127.0.0.1", env.relay.port)
    body = payload(stream=True)
    auth = f"Authorization: Bearer {claim.key}"
    head = f"POST {MESSAGES} HTTP/1.1\r\nHost: r\r\n{auth}\r\nContent-Length: {len(body)}\r\n\r\n"
    writer.write(head.encode() + body)
    await reader.readuntil(b"\r\n\r\n")
    # The first chunk arrives while the upstream is still held open on its gate.
    first = await asyncio.wait_for(reader.readuntil(b"data: 1\n\n\r\n"), 10)
    assert b"event: a" in first
    env.upstream.gate.set()
    rest = await asyncio.wait_for(reader.read(), 10)
    assert rest.endswith(b"event: b\ndata: 2\n\n\r\n0\r\n\r\n")
    writer.close()


async def test_an_unreachable_upstream_is_a_502_and_is_logged(env):
    claim, role = env.add()
    await env.upstream.stop()
    status, _, _ = await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), payload())
    assert status == 502
    assert env.log(role)[-1]["refused"] == "upstream-unreachable"
    env.upstream = FakeUpstream()  # the fixture stops it again
    await env.upstream.start()


# --- body filter through the relay ------


@pytest.mark.parametrize(
    ("body", "extra", "reason"),
    [
        (
            payload(tools=[{"type": "web_search_20250305", "name": "web_search"}]),
            {},
            "server-tool:web_search_20250305",
        ),
        (payload(mcp_servers=[{"url": "https://evil"}]), {}, "hosted-mcp_servers"),
        (b"not json", {}, "not-json"),
        (payload(), {"Content-Encoding": "gzip"}, "content-encoding"),
    ],
)
async def test_a_refused_body_never_reaches_the_upstream(env, body, extra, reason):
    claim, role = env.add()
    status, _, data = await send(env.relay.port, "POST", MESSAGES, env.bearer(claim, **extra), body)
    assert status == 403 and b"denied by seal rule" in data
    assert env.upstream.seen == []
    line = env.log(role)[-1]
    assert (line["route"], line["status"], line["refused"]) == ("model", 403, reason)


async def test_a_declared_length_over_the_cap_is_refused_without_reading_it(env, monkeypatch):
    monkeypatch.setattr(_seal_model, "MAX_BODY_BYTES", 50)
    claim, role = env.add()
    status, _, _ = await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), payload(pad="x" * 100))
    assert status == 413
    assert env.upstream.seen == [] and env.log(role)[-1]["refused"] == "body-too-large"


async def test_a_model_route_wants_post_and_a_length(env):
    claim, role = env.add()
    assert (await send(env.relay.port, "GET", MESSAGES, env.bearer(claim)))[0] == 405
    reader, writer = await asyncio.open_connection("127.0.0.1", env.relay.port)
    writer.write(f"POST {MESSAGES} HTTP/1.1\r\nAuthorization: Bearer {claim.key}\r\n\r\n".encode())
    assert (await _read_response(reader))[0] == 400
    writer.close()
    assert env.upstream.seen == []


# --- keys ------


async def test_bad_missing_and_foreign_keys_get_403_and_reach_nothing(env):
    claim, role = env.add("r1")
    other, other_role = env.add("r2")
    for headers in (
        {},
        {"Authorization": "Bearer nope"},
        {"Authorization": "Basic abc"},
        {"Authorization": claim.key},
    ):
        assert (await send(env.relay.port, "POST", MESSAGES, headers, payload()))[0] == 403
    assert (await send(env.relay.port, "GET", "/k/wrong/index/simple/x/"))[0] == 403
    assert (await send(env.relay.port, "GET", "/k//index/simple/x/"))[0] == 403
    assert env.upstream.seen == []
    # Each role's requests land in its own record only.
    await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), payload())
    assert len(env.log(role)) == 1 and not (other_role.log_dir / "proxy.jsonl").read_text()


async def test_unregister_kills_the_key_and_closes_the_session(env):
    claim, role = env.add()
    reader, writer = await asyncio.open_connection("127.0.0.1", env.relay.port)
    body = json.dumps({"claim": claim.claim_token}).encode()
    writer.write(f"POST /session HTTP/1.1\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
    assert b" 200 " in await reader.readuntil(b"\r\n\r\n")
    assert await reader.readexactly(5) == b"hello"
    assert (await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), payload()))[0] == 200
    env.relay.unregister(role.role_id)
    assert await asyncio.wait_for(reader.read(), 10) == b""  # the session connection is closed
    assert (await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), payload()))[0] == 403
    assert (await send(env.relay.port, "GET", f"/k/{claim.key}/index/simple/x/"))[0] == 403
    assert len(env.upstream.seen) == 1
    writer.close()


async def test_keys_are_compared_in_constant_time():
    source = Path(_seal_relay.__file__).read_text()
    assert "hmac.compare_digest" in source and "== entry.key" not in source


# --- claims ------


async def claim_session(port: int, token: str) -> tuple[int, bytes]:
    """Present a claim; a granted one stays open as the session, so read only its start."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    body = json.dumps({"claim": token}).encode()
    writer.write(f"POST /session HTTP/1.1\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
    head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
    status = int(head.split()[1])
    data = await asyncio.wait_for(reader.readexactly(5) if status == 200 else reader.read(), 10)
    writer.close()
    return status, data


async def test_a_claim_opens_a_session_once_and_a_second_use_is_refused_and_remembered(env):
    claim, role = env.add()
    status, data = await claim_session(env.relay.port, claim.claim_token)
    assert (status, data) == (200, b"hello")
    assert len(env.sessions) == 1
    assert env.sessions == [role] and not role.claim_reused
    status, _ = await claim_session(env.relay.port, claim.claim_token)
    assert status == 403 and role.claim_reused
    assert len(env.sessions) == 1
    lines = env.log(role)
    assert [(line["route"], line["status"], line.get("refused")) for line in lines] == [
        ("session", 200, None),
        ("session", 403, "claim-reused"),
    ]


async def test_an_unknown_claim_and_a_malformed_session_request_are_refused(env):
    claim, role = env.add()
    for body in (json.dumps({"claim": "nope"}).encode(), b"{}", b"x", json.dumps({"claim": 3}).encode(), b""):
        status, _, _ = await send(env.relay.port, "POST", "/session", {}, body)
        assert status == 403
    assert (await send(env.relay.port, "GET", "/session"))[0] == 405
    assert env.sessions == [] and not role.claim_reused
    assert (await claim_session(env.relay.port, claim.claim_token))[0] == 200  # still unused


async def test_the_key_is_not_a_claim_and_the_claim_is_not_a_key(env):
    claim, _ = env.add()
    assert (await claim_session(env.relay.port, claim.key))[0] == 403
    assert (
        await send(
            env.relay.port, "POST", MESSAGES, {"Authorization": f"Bearer {claim.claim_token}"}, payload()
        )
    )[0] == 403


async def test_a_register_needs_a_started_relay_and_a_new_role_id(tmp_path):
    relay = Relay()
    with pytest.raises(RuntimeError, match="not started"):
        relay.register(make_role(tmp_path, SPEC))
    await relay.start("127.0.0.1", 0)
    try:
        relay.register(make_role(tmp_path, SPEC))
        with pytest.raises(ValueError, match="already registered"):
            relay.register(make_role(tmp_path, SPEC))
    finally:
        await relay.stop()


# --- nothing but the listed routes ------


async def test_everything_else_is_a_403(env):
    claim, role = env.add()
    port = env.relay.port
    keyed = f"/k/{claim.key}"
    cases = [
        ("GET", "/", env.bearer(claim)),
        ("GET", "/health", env.bearer(claim)),
        ("GET", f"{keyed}/", {}),
        ("GET", f"{keyed}/other", {}),
        ("GET", f"{keyed}/v1/messages", {}),
        ("POST", f"{keyed}/v1/messages", {}),  # the model route is keyed by bearer, not by path
        ("GET", f"{keyed}/index/../files/x", {}),
        ("GET", f"{keyed}/index/%2e%2e/files/x", {}),
        ("CONNECT", "api.anthropic.com:443", env.bearer(claim)),
        ("GET", "http://api.anthropic.com/v1/messages", env.bearer(claim)),
        ("POST", f"http://127.0.0.1:{port}/v1/messages", env.bearer(claim)),
        ("GET", f"{keyed}/bridge/answers/x", {}),  # no bridge dir on this role
    ]
    for method, target, headers in cases:
        status, _, data = await send(port, method, target, headers, b"{}" if method == "POST" else b"")
        assert status == 403, (method, target)
        assert b"denied by seal rule" in data
    assert env.upstream.seen == []
    assert all(line["status"] == 403 and line["refused"] for line in env.log(role))


async def test_a_malformed_head_is_a_400_and_the_relay_keeps_serving(env):
    claim, _ = env.add()
    reader, writer = await asyncio.open_connection("127.0.0.1", env.relay.port)
    writer.write(b"NONSENSE\r\n\r\n")
    assert (await _read_response(reader))[0] == 400
    writer.close()
    assert (await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), payload()))[0] == 200


# --- bridge ------


@pytest.fixture
def bridge(env, tmp_path):
    directory = tmp_path / "bridge"
    claim, role = env.add("author", bridge_dir=directory)
    return env, claim, role, directory


async def test_the_bridge_constants_match_the_bridge():
    assert (_seal_relay.REQUESTS, _seal_relay.ANSWERS) == (_bridge.REQUESTS, _bridge.ANSWERS)
    assert (_seal_relay.STOP, _seal_relay._NOTES_FILE) == (_bridge.STOP, _bridge.NOTES)
    assert _seal_relay.NOTES == "notes"  # the CLI's POST sub; the file it becomes is `_bridge.NOTES`


async def test_a_note_is_appended_after_the_hook_ran_and_a_failing_hook_refuses_it(env, tmp_path):
    seen = []

    async def on_note(message):
        seen.append((message, (tmp_path / "bridge" / "notes.jsonl").exists()))
        if "boom" in message:
            raise RuntimeError("collect failed")

    claim, role = env.add("author", bridge_dir=tmp_path / "bridge", on_note=on_note)
    port, base = env.relay.port, f"/k/{claim.key}/bridge"
    note = json.dumps({"at": 1.0, "message": "DONE: finished", "id": "n1"}).encode()
    assert (await send(port, "POST", f"{base}/notes/n1", {}, note))[0] == 200
    assert (await send(port, "POST", f"{base}/notes/n2", {}, json.dumps({"message": "boom"}).encode()))[
        0
    ] == 502
    assert (await send(port, "POST", f"{base}/notes/n3", {}, b'{"message": 3}'))[0] == 403
    assert (await send(port, "POST", f"{base}/notes/n4", {}, b"[]"))[0] == 403
    assert seen == [
        ("DONE: finished", False),
        ("boom", True),
    ]  # the hook came first; the refused note is not written
    lines = [json.loads(line) for line in (tmp_path / "bridge" / "notes.jsonl").read_text().splitlines()]
    assert [(line["id"], line["message"]) for line in lines] == [("n1", "DONE: finished")]
    assert not (tmp_path / "bridge" / "notes").exists()


async def test_end_project_lands_as_stop_json_at_the_top_of_the_bridge_dir(env, tmp_path):
    claim, _ = env.add("author", bridge_dir=tmp_path / "bridge")
    status, _, _ = await send(
        env.relay.port, "POST", f"/k/{claim.key}/bridge/stop/stop.json", {}, b'{"at": 1, "summary": "done"}'
    )
    assert status == 200
    assert json.loads((tmp_path / "bridge" / "stop.json").read_text())["summary"] == "done"
    assert list((tmp_path / "bridge").glob(".*.tmp")) == []


async def test_only_an_author_has_bridge_routes(env, tmp_path):
    claim, _ = env.add("sub", kind="subagent", bridge_dir=tmp_path / "bridge")
    status, _, _ = await send(env.relay.port, "POST", f"/k/{claim.key}/bridge/requests/x.json", {}, b"{}")
    assert status == 403 and not (tmp_path / "bridge" / "requests" / "x.json").exists()


async def test_a_bridge_request_lands_atomically_in_the_requests_dir(bridge):
    env, claim, role, directory = bridge
    request = {"id": "1-abc", "question": "which colour?", "kind": "text"}
    status, _, _ = await send(
        env.relay.port, "POST", f"/k/{claim.key}/bridge/requests/1-abc.json", {}, json.dumps(request).encode()
    )
    assert status == 200
    assert sorted(path.name for path in (directory / "requests").iterdir()) == [
        "1-abc.json"
    ]  # no temp file left
    assert json.loads((directory / "requests" / "1-abc.json").read_text()) == request
    line = env.log(role)[-1]
    assert (line["route"], line["method"], line["path_without_key"]) == (
        "bridge",
        "POST",
        "/bridge/requests/1-abc.json",
    )


async def test_a_bridge_write_goes_through_the_bridges_own_atomic_writer(bridge, monkeypatch):
    env, claim, _, directory = bridge
    calls = []
    real = _bridge_common._write_atomic

    def recording_write(path: Path, obj: Any) -> None:
        calls.append(path)
        real(path, obj)

    monkeypatch.setattr(_seal_relay, "_write_atomic", recording_write)
    await send(env.relay.port, "POST", f"/k/{claim.key}/bridge/requests/x.json", {}, b'{"id": "x"}')
    assert calls == [directory / "requests" / "x.json"]


@pytest.mark.parametrize("name", ["a%20b", "a/b", "..", ".", "x" * 129, "a%2Fb", "é"])
async def test_bridge_names_are_confined_to_the_pattern(bridge, name):
    env, claim, _, directory = bridge
    status, _, _ = await send(env.relay.port, "POST", f"/k/{claim.key}/bridge/requests/{name}", {}, b"{}")
    assert status == 403
    assert list((directory / "requests").iterdir()) == []
    assert not (directory / "x").exists()


async def test_a_bridge_post_must_be_json_and_small_and_only_to_requests(bridge, monkeypatch):
    env, claim, _, directory = bridge
    port, base = env.relay.port, f"/k/{claim.key}/bridge"
    assert (await send(port, "POST", f"{base}/requests/x.json", {}, b"not json"))[0] == 403
    monkeypatch.setattr(_seal_relay, "_BRIDGE_REQUEST_LIMIT", 100)
    assert (await send(port, "POST", f"{base}/requests/x.json", {}, b" " * 200))[0] == 413
    assert (await send(port, "POST", f"{base}/answers/x.json", {}, b"{}"))[
        0
    ] == 405  # answers are the supervisor's
    assert (await send(port, "POST", f"{base}/elsewhere/x.json", {}, b"{}"))[0] == 403
    assert (await send(port, "POST", f"{base}/answers/x.gaveup", {}, b'{"id": "x"}'))[
        0
    ] == 200  # the CLI's marker
    assert (directory / "answers" / "x.gaveup").exists()
    assert list((directory / "requests").iterdir()) == []


async def test_a_bridge_answer_is_read_and_a_missing_one_is_404(bridge):
    env, claim, _, directory = bridge
    (directory / "answers" / "1-abc.json").write_text('{"answer": "blue"}')
    status, headers, data = await send(env.relay.port, "GET", f"/k/{claim.key}/bridge/answers/1-abc.json")
    assert (status, json.loads(data)) == (200, {"answer": "blue"})
    assert headers["content-type"] == "application/json"
    assert (await send(env.relay.port, "GET", f"/k/{claim.key}/bridge/answers/none.json"))[0] == 404
    assert (await send(env.relay.port, "GET", f"/k/{claim.key}/bridge/secrets/x"))[0] == 403


async def test_a_symlinked_answer_is_not_followed(bridge, tmp_path):
    env, claim, _, directory = bridge
    outside = tmp_path / "outside.txt"
    outside.write_text("the host's secret")
    os.symlink(outside, directory / "answers" / "evil.json")
    os.mkfifo(directory / "answers" / "fifo.json")
    (directory / "answers" / "dir.json").mkdir()
    for name in ("evil.json", "fifo.json", "dir.json"):
        status, _, data = await send(env.relay.port, "GET", f"/k/{claim.key}/bridge/answers/{name}")
        assert status == 403 and b"secret" not in data, name


async def test_a_symlinked_answers_directory_is_not_followed(bridge, tmp_path):
    env, claim, _, directory = bridge
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "x.json").write_text("{}")
    (directory / "answers").rmdir()
    os.symlink(outside, directory / "answers")
    status, _, _ = await send(env.relay.port, "GET", f"/k/{claim.key}/bridge/answers/x.json")
    assert status == 403


# --- guard from traffic ------


def conversation(*calls: tuple[str, str, dict[str, Any]]) -> bytes:
    blocks = [
        {"type": "tool_use", "id": call_id, "name": name, "input": tool_input}
        for call_id, name, tool_input in calls
    ]
    return payload(messages=[{"role": "user", "content": "go"}, {"role": "assistant", "content": blocks}])


async def test_a_forbidden_call_in_the_conversation_is_judged_and_logged_once(env):
    claim, role = env.add(work_dir="/work")
    body = conversation(
        ("t1", "Bash", {"command": "cat /forbidden/answer.txt"}), ("t2", "Bash", {"command": "ls"})
    )
    await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), body)
    await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), body)  # the next turn repeats the history
    lines = env.log(role, "guard.jsonl")
    assert [(line["call_id"], line["tool"], line["decision"]) for line in lines] == [
        ("t1", "Bash", "deny"),
        ("t2", "Bash", "allow"),
    ]
    assert lines[0]["rule"] == "forbidden-path" and lines[0]["role_id"] == role.role_id
    assert {"ts", "role_id", "tool", "input", "decision", "rule"} <= set(lines[0])
    assert len(env.upstream.seen) == 2  # log-only: the traffic still flows


async def test_a_refused_request_is_not_judged(env):
    claim, role = env.add()
    body = conversation(("t1", "Bash", {"command": "ls"}))
    refused = json.loads(body) | {"mcp_servers": [{}]}
    await send(env.relay.port, "POST", MESSAGES, env.bearer(claim), json.dumps(refused).encode())
    assert env.log(role, "guard.jsonl") == []


async def test_codex_function_calls_are_judged_too(env):
    claim, role = env.add(engine="codex")
    items = [{"type": "local_shell_call", "call_id": "c1", "action": {"command": ["cat", "/forbidden/x"]}}]
    await send(
        env.relay.port, "POST", "/codex/responses", env.bearer(claim), json.dumps({"input": items}).encode()
    )
    (line,) = env.log(role, "guard.jsonl")
    assert (line["call_id"], line["tool"], line["decision"]) == ("c1", "Bash", "deny")


async def test_a_guard_that_fails_is_logged_and_does_not_stop_the_request(env, monkeypatch):
    claim, role = env.add()

    def explode(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(_seal_guard, "decide", explode)
    status, _, _ = await send(
        env.relay.port, "POST", MESSAGES, env.bearer(claim), conversation(("t1", "Bash", {"command": "ls"}))
    )
    assert status == 200
    assert env.log(role, "guard.jsonl")[0]["rule"] == "guard-error"


# --- the logs ------


async def test_proxy_log_lines_have_the_documented_shape(env):
    claim, role = env.add()
    await send(env.relay.port, "POST", f"{MESSAGES}?beta=true", env.bearer(claim), payload())
    await send(env.relay.port, "GET", f"/k/{claim.key}/nope")
    ok, refused = env.log(role)
    assert set(ok) == {
        "at",
        "route",
        "method",
        "path_without_key",
        "status",
        "bytes_up",
        "bytes_down",
        "ms",
        "model",
    }
    assert (ok["route"], ok["method"], ok["path_without_key"], ok["status"], ok["model"]) == (
        "model", "POST", MESSAGES, 200, "claude-test",
    )  # fmt: skip
    assert ok["bytes_up"] == len(payload()) and ok["bytes_down"] == len(env.upstream.body)
    assert refused["path_without_key"] == "/nope" and refused["refused"] == "unknown-route"


async def test_neither_the_key_nor_the_credential_is_ever_logged(env):
    claim, role = env.add(work_dir="/work")
    other, _ = env.add("r2")
    key, token = claim.key, CREDENTIAL
    sneaky = conversation(
        ("t1", "Bash", {"command": f"echo {key} {token} > /tmp/x"}),
        ("t2", "Read", {"file_path": f"/forbidden/{key}"}),
    )
    requests = [
        ("POST", MESSAGES, env.bearer(claim), sneaky),
        ("POST", f"{MESSAGES}?x={key}", env.bearer(claim), payload(model=f"m-{key}")),
        ("GET", f"/k/{key}/x/{key}", {}, b""),
        ("GET", f"/k/{key}/index/simple/task-project/", {"Authorization": f"Bearer {key}"}, b""),
        ("GET", f"http://127.0.0.1/k/{key}/x", env.bearer(claim), b""),
        ("CONNECT", f"{key}:443", env.bearer(claim), b""),
    ]
    for method, target, headers, body in requests:
        await send(env.relay.port, method, target, headers, body)
    await claim_session(env.relay.port, claim.claim_token)
    await claim_session(env.relay.port, claim.claim_token)  # the second is refused and logged
    env.relay.unregister(role.role_id)
    for name in ("proxy.jsonl", "guard.jsonl"):
        text = (role.log_dir / name).read_text()
        assert text, name
        for secret in (key, token, claim.claim_token, other.key):
            assert secret not in text, (name, secret)
    guard = [json.loads(line) for line in (role.log_dir / "guard.jsonl").read_text().splitlines()]
    assert {line["call_id"] for line in guard} == {"t1", "t2"}


# --- TLS and the fixed upstream ------


async def test_the_upstream_certificate_is_verified(tmp_path):
    """A server with a self-signed certificate is not the model API: the relay must fail closed."""
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],  # fmt: skip
        check=True,
        capture_output=True,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    upstream = FakeUpstream(context)
    await upstream.start()
    routes = {
        "claude": _seal_model.Upstream(
            f"https://127.0.0.1:{upstream.port}", _seal_model.UPSTREAMS["claude"].routes
        )
    }
    relay = Relay(upstreams=routes, advertise_host="127.0.0.1")  # no test flag: certificates are checked
    await relay.start("127.0.0.1", 0)
    try:
        role = make_role(tmp_path / "logs", SPEC)
        claim = relay.register(role)
        status, _, data = await send(
            relay.port, "POST", MESSAGES, {"Authorization": f"Bearer {claim.key}"}, payload()
        )
        assert status == 502 and CREDENTIAL.encode() not in data
        assert upstream.seen == []
    finally:
        await relay.stop()
        await upstream.stop()


def test_plain_http_and_non_https_upstreams_are_refused_unless_the_test_flag_is_set():
    with pytest.raises(ValueError, match="https"):
        Relay(upstreams={"claude": _seal_model.Upstream("http://127.0.0.1:1", {})})
    Relay(
        upstreams={"claude": _seal_model.Upstream("http://127.0.0.1:1", {})},
        allow_http_upstreams_for_tests=True,
    )
    for upstream in _seal_model.UPSTREAMS.values():
        assert upstream.base_url.startswith("https://")


async def test_the_relay_url_names_the_bound_port_and_stop_ends_every_connection(tmp_path):
    relay = Relay(advertise_host="127.0.0.1")
    await relay.start("127.0.0.1", 0)
    assert relay.relay_url == f"http://127.0.0.1:{relay.port}"
    reader, writer = await asyncio.open_connection("127.0.0.1", relay.port)  # an idle client
    await relay.stop()
    assert await asyncio.wait_for(reader.read(), 10) == b""
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", relay.port), timeout=2)
    writer.close()


def test_the_process_relay_is_a_singleton():
    assert _seal_relay.get_relay() is _seal_relay.get_relay()


async def test_a_request_line_that_is_not_http_1_is_a_400(env):
    claim, _ = env.add()
    reader, writer = await asyncio.open_connection("127.0.0.1", env.relay.port)
    writer.write(f"GET /k/{claim.key}/index/simple/a b HTTP/1.1\r\n\r\n".encode())  # a space in the path
    assert (await _read_response(reader))[0] == 400
    writer.close()


async def test_a_header_with_a_bare_line_break_is_refused_not_forwarded(env):
    claim, _ = env.add()
    reader, writer = await asyncio.open_connection("127.0.0.1", env.relay.port)
    smuggled = "x-note: a\nanthropic-beta: oauth-2025-04-20"
    body = payload()
    auth = f"Authorization: Bearer {claim.key}"
    head = f"POST {MESSAGES} HTTP/1.1\r\n{auth}\r\n{smuggled}\r\nContent-Length: {len(body)}"
    writer.write(head.encode() + b"\r\n\r\n" + body)
    assert (await _read_response(reader))[0] == 400
    writer.close()
    assert env.upstream.seen == []
