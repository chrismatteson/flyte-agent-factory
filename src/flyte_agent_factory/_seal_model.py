"""The model route of a sealed run, as pure policy.

It says where each engine's requests go, how the credential is put on them, which requests are refused and
which tool calls a request carries.

The role pod holds only a per-role key (as the engine's own "token"); `_seal_relay` forwards model requests
to the one upstream per engine and swaps the key for the real credential. Nothing here does I/O.

Refusing request bodies closes the hole that a script in the pod could call the model API itself with a
hosted tool (web search, code execution, a remote MCP server): those run at the provider and would give the
role the web. Only tools the engine runs locally (function/custom/local shell) are allowed through.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

#: The most a model request body may be. Claude Code sends the whole conversation each turn.
MAX_BODY_BYTES = 32 * 1024 * 1024
#: Longest tool type or model name copied into a refusal reason or a log line: the role chooses them.
_REASON_CHARS = 64

#: Dropped on the way to the upstream: hop-by-hop headers, the role's own credentials (`x-api-key`,
#: `cookie`), and the framing the relay sets itself.
_DROPPED_HEADERS = frozenset(
    {
        "connection", "keep-alive", "proxy-connection", "proxy-authorization", "proxy-authenticate",
        "te", "trailer", "upgrade", "expect", "host", "content-length", "transfer-encoding",
        "authorization", "x-api-key", "cookie", "chatgpt-account-id",
    }
)  # fmt: skip

_ANTHROPIC_TOOL_TYPES = frozenset({"custom"})
_CODEX_TOOL_TYPES = frozenset({"function", "custom", "local_shell"})
#: Codex tools that run a shell command, and the argument that holds it; the guard knows them as `Bash`.
_CODEX_SHELL_TOOLS = {
    "shell": "command",
    "local_shell": "command",
    "shell_command": "command",
    "exec_command": "cmd",
}


@dataclass(frozen=True)
class Credential:
    """What the relay puts on a request in place of the role's key. Never logged, never in a repr."""

    bearer: str = field(repr=False)
    #: Codex only: the ChatGPT workspace the token belongs to (`chatgpt-account-id`).
    account_id: str = field(default="", repr=False)


@dataclass(frozen=True)
class Upstream:
    """One engine's model endpoint: a fixed https host and the relay paths that map onto it."""

    base_url: str
    #: relay path (what the engine sends the relay) -> path on `base_url`
    routes: Mapping[str, str]


UPSTREAMS: dict[str, Upstream] = {
    "claude": Upstream(
        "https://api.anthropic.com",
        {"/v1/messages": "/v1/messages", "/v1/messages/count_tokens": "/v1/messages/count_tokens"},
    ),
    # Codex's custom provider has `base_url = <relay>/codex` and posts to `<base_url>/responses`.
    "codex": Upstream("https://chatgpt.com", {"/codex/responses": "/backend-api/codex/responses"}),
}


def rewrite_headers(
    engine: str, headers: Iterable[tuple[str, str]], credential: Credential
) -> list[tuple[str, str]]:
    """Return the headers to send upstream: the role's, minus its own credentials, plus the real one.

    `headers` have lowercase names. `anthropic-beta`, `anthropic-version`, `content-type` and the rest pass
    through; the relay adds `Host` and the body framing itself.
    """
    kept = [(name, value) for name, value in headers if name not in _DROPPED_HEADERS]
    kept.append(("authorization", f"Bearer {credential.bearer}"))
    if engine == "codex" and credential.account_id:
        kept.append(("chatgpt-account-id", credential.account_id))
    return kept


def _shorten(value: object) -> str:
    return str(value).replace("\n", " ")[:_REASON_CHARS]


def _read_tool_list(value: object) -> list[object] | None:
    """Return `value` if it is a list of tool definitions, else None."""
    return value if isinstance(value, list) else None


def _refuse_anthropic(body: Mapping[str, Any]) -> str | None:
    for key in ("mcp_servers", "container"):
        if key in body:
            return f"hosted-{key}"
    if "tools" not in body:
        return None
    tools = _read_tool_list(body["tools"])
    if tools is None:
        return "malformed-tools"
    for tool in tools:
        if not isinstance(tool, Mapping):
            return "malformed-tools"
        kind = tool.get("type")
        if kind is not None and kind not in _ANTHROPIC_TOOL_TYPES:
            return f"server-tool:{_shorten(kind)}"
    return None


def _refuse_codex_tools(tools: object) -> str | None:
    listed = _read_tool_list(tools)
    if listed is None:
        return "malformed-tools"
    for tool in listed:
        if not isinstance(tool, Mapping):
            return "malformed-tools"
        kind = tool.get("type")
        if kind not in _CODEX_TOOL_TYPES:
            return f"tool-type:{_shorten(kind)}"
    return None


def _refuse_codex(body: Mapping[str, Any]) -> str | None:
    if "tools" in body and (reason := _refuse_codex_tools(body["tools"])):
        return reason
    items = body.get("input")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, Mapping) and item.get("type") == "additional_tools":
                if reason := _refuse_codex_tools(item.get("tools", [])):
                    return reason
    return None


class _DuplicateKey(ValueError):
    pass


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Refuse a repeated key at any depth: parsers disagree on which wins, and this one is the checker."""
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise _DuplicateKey(next(k for k in keys if keys.count(k) > 1))
    return dict(pairs)


def find_body_refusal(engine: str, body: bytes, headers: Iterable[tuple[str, str]] = ()) -> str | None:
    """Return why a model request must not be forwarded, or None to forward it.

    `headers` (lowercase names) are only looked at for `content-encoding`: a compressed body cannot be
    inspected, so it is refused rather than passed on unread.
    """
    if any(name == "content-encoding" and value.strip().lower() != "identity" for name, value in headers):
        return "content-encoding"
    if len(body) > MAX_BODY_BYTES:
        return "body-too-large"
    try:
        document = json.loads(body, object_pairs_hook=_reject_duplicate_keys)
    except _DuplicateKey:
        return "duplicate-key"
    except ValueError:  # includes UnicodeDecodeError
        return "not-json"
    if not isinstance(document, dict):
        return "not-json"
    if engine == "claude":
        return _refuse_anthropic(document)
    if engine == "codex":
        return _refuse_codex(document)
    return f"unknown-engine:{_shorten(engine)}"


def read_model_name(body: bytes) -> str:
    """Return the `model` of a request body for the log ('' when there is none); never raises."""
    try:
        document = json.loads(body)
    except ValueError:
        return ""
    value = document.get("model") if isinstance(document, dict) else None
    return _shorten(value) if isinstance(value, str) else ""


def _coerce_mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _extract_claude_calls(document: Mapping[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    calls = []
    messages = document.get("messages")
    for message in messages if isinstance(messages, list) else []:
        content = message.get("content") if isinstance(message, Mapping) else None
        for block in content if isinstance(content, list) else []:
            if isinstance(block, Mapping) and block.get("type") == "tool_use":
                calls.append(
                    (
                        str(block.get("id", "")),
                        str(block.get("name", "")),
                        _coerce_mapping(block.get("input")),
                    )
                )
    return calls


def _build_shell_input(argument: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Return a `Bash` tool input for a Codex shell call, whose command may be an argv list."""
    command = arguments.get(argument)
    if isinstance(command, list):
        command = shlex.join(str(part) for part in command)
    shell_input = {"command": command if isinstance(command, str) else ""}
    if isinstance(arguments.get("workdir"), str):
        shell_input["cwd"] = arguments["workdir"]
    return shell_input


def _parse_codex_arguments(text: object) -> dict[str, Any]:
    try:
        return _coerce_mapping(json.loads(text)) if isinstance(text, str) else {}
    except ValueError:
        return {}


def _extract_codex_calls(document: Mapping[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    calls = []
    items = document.get("input")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, Mapping):
            continue
        kind = item.get("type")
        call_id = str(item.get("call_id") or item.get("id") or "")
        if kind == "function_call":
            name, arguments = str(item.get("name", "")), _parse_codex_arguments(item.get("arguments"))
        elif kind == "custom_tool_call":
            name, arguments = str(item.get("name", "")), {"input": item.get("input", "")}
        elif kind == "local_shell_call":
            name, arguments = "local_shell", _coerce_mapping(item.get("action"))
        else:
            continue
        if name in _CODEX_SHELL_TOOLS:
            calls.append((call_id, "Bash", _build_shell_input(_CODEX_SHELL_TOOLS[name], arguments)))
        else:
            calls.append((call_id, name, arguments))
    return calls


def extract_tool_calls(engine: str, body: bytes) -> Sequence[tuple[str, str, dict[str, Any]]]:
    """Return the `(id, name, input)` of every tool call already in the conversation a request carries.

    Claude: `tool_use` blocks of `messages`. Codex: `function_call`, `custom_tool_call` and
    `local_shell_call` items of `input`; its shell tools are returned as `Bash` with a `command` string, the
    shape `_seal_guard.decide` judges. A body that does not parse has none.
    """
    try:
        document = json.loads(body)
    except ValueError:
        return []
    if not isinstance(document, dict):
        return []
    if engine == "claude":
        return _extract_claude_calls(document)
    if engine == "codex":
        return _extract_codex_calls(document)
    return []
