"""The model-route policy: header swap, body filter and tool-call extraction. Pure, offline."""

from __future__ import annotations

import json

import pytest

from flyte_agent_factory import _seal_guard, _seal_model
from flyte_agent_factory._seal_model import Credential, extract_tool_calls, find_body_refusal, rewrite_headers

CREDENTIAL = Credential("real-bearer", account_id="acct-1")


def body(**fields: object) -> bytes:
    return json.dumps(fields).encode()


# --- upstreams ----------------------------------------------------------------------------------------


def test_every_upstream_is_a_fixed_https_host_and_maps_only_its_listed_paths():
    assert set(_seal_model.UPSTREAMS) == {"claude", "codex"}
    claude, codex = _seal_model.UPSTREAMS["claude"], _seal_model.UPSTREAMS["codex"]
    assert claude.base_url == "https://api.anthropic.com"
    assert dict(claude.routes) == {
        "/v1/messages": "/v1/messages",
        "/v1/messages/count_tokens": "/v1/messages/count_tokens",
    }
    assert codex.base_url == "https://chatgpt.com"
    assert dict(codex.routes) == {"/codex/responses": "/backend-api/codex/responses"}


# --- headers --------------------------------------------------------------------------------------------


def test_the_roles_bearer_is_replaced_and_anthropic_beta_is_kept():
    headers = [
        ("authorization", "Bearer the-pods-key"),
        ("anthropic-beta", "claude-code-20250219,oauth-2025-04-20"),
        ("anthropic-version", "2023-06-01"),
        ("content-type", "application/json"),
        ("x-api-key", "also-the-key"),
        ("cookie", "a=b"),
    ]
    out = dict(rewrite_headers("claude", headers, CREDENTIAL))
    assert out["authorization"] == "Bearer real-bearer"
    assert out["anthropic-beta"] == "claude-code-20250219,oauth-2025-04-20"
    assert out["anthropic-version"] == "2023-06-01" and out["content-type"] == "application/json"
    assert "x-api-key" not in out and "cookie" not in out
    assert "the-pods-key" not in repr(rewrite_headers("claude", headers, CREDENTIAL))
    assert "chatgpt-account-id" not in out  # Codex only


def test_hop_by_hop_and_framing_headers_are_dropped():
    headers = [
        (name, "x")
        for name in (
            "connection", "keep-alive", "proxy-authorization", "te", "trailer", "upgrade", "expect", "host",
            "content-length", "transfer-encoding", "accept",
        )
    ]  # fmt: skip
    assert [name for name, _ in rewrite_headers("claude", headers, CREDENTIAL)] == ["accept", "authorization"]


def test_codex_gets_the_account_id_and_the_roles_own_is_replaced():
    headers = [
        ("authorization", "Bearer key"),
        ("chatgpt-account-id", "attacker"),
        ("originator", "codex_cli"),
    ]
    out = rewrite_headers("codex", headers, CREDENTIAL)
    assert [value for name, value in out if name == "chatgpt-account-id"] == ["acct-1"]
    assert ("originator", "codex_cli") in out


def test_a_credential_never_shows_in_its_repr():
    assert "real-bearer" not in repr(CREDENTIAL) and "acct-1" not in repr(CREDENTIAL)


# --- body filter: both engines ---------------------------------------------------------------------------


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_a_body_that_is_not_a_json_object_is_refused(engine):
    assert find_body_refusal(engine, b"not json") == "not-json"
    assert find_body_refusal(engine, b"[1, 2]") == "not-json"
    assert find_body_refusal(engine, b"\xff\xfe") == "not-json"


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_a_content_encoded_request_is_refused_whatever_the_body(engine):
    assert find_body_refusal(engine, body(a=1), [("content-encoding", "gzip")]) == "content-encoding"
    assert find_body_refusal(engine, body(a=1), [("content-encoding", "identity")]) is None


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_a_body_over_the_cap_is_refused(engine, monkeypatch):
    monkeypatch.setattr(_seal_model, "MAX_BODY_BYTES", 100)
    assert find_body_refusal(engine, body(pad="x" * 200)) == "body-too-large"
    assert find_body_refusal(engine, body(pad="x")) is None


def test_the_cap_is_32_mib():
    assert _seal_model.MAX_BODY_BYTES == 32 * 1024 * 1024


def test_an_unknown_engine_has_no_model_route():
    assert find_body_refusal("gemini", body(a=1)) == "unknown-engine:gemini"


# --- body filter: Anthropic ------------------------------------------------------------------------------


def test_a_plain_claude_request_passes():
    tools = [{"name": "Bash", "description": "d", "input_schema": {}}, {"type": "custom", "name": "x"}]
    assert find_body_refusal("claude", body(model="m", messages=[], tools=tools, stream=True)) is None
    assert find_body_refusal("claude", body(model="m", messages=[])) is None


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"mcp_servers": [{"url": "https://x"}]}, "hosted-mcp_servers"),
        ({"container": {"id": "c"}}, "hosted-container"),
        (
            {"tools": [{"type": "web_search_20250305", "name": "web_search"}]},
            "server-tool:web_search_20250305",
        ),
        ({"tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}]}, "server-tool:web_fetch_20250910"),
        (
            {"tools": [{"type": "code_execution_20250522", "name": "c"}]},
            "server-tool:code_execution_20250522",
        ),
        ({"tools": [{"name": "ok"}, {"type": "bash_20250124", "name": "bash"}]}, "server-tool:bash_20250124"),
        ({"tools": "web_search"}, "malformed-tools"),
        ({"tools": ["web_search"]}, "malformed-tools"),
    ],
)
def test_claude_hosted_tools_are_refused(fields, reason):
    assert find_body_refusal("claude", body(model="m", messages=[], **fields)) == reason


def test_a_long_tool_type_is_cut_in_the_reason():
    reason = find_body_refusal("claude", body(tools=[{"type": "t" * 500}]))
    assert reason is not None and len(reason) < 100


# --- body filter: Codex ----------------------------------------------------------------------------------


def test_codex_allows_function_custom_and_local_shell_tools():
    tools = [
        {"type": "function", "name": "f"},
        {"type": "custom", "name": "apply_patch"},
        {"type": "local_shell"},
    ]
    assert find_body_refusal("codex", body(model="m", input=[], tools=tools)) is None


@pytest.mark.parametrize(
    "kind", ["web_search", "web_search_preview", "file_search", "code_interpreter", "mcp", "image_generation"]
)
def test_codex_refuses_every_other_tool_type(kind):
    assert (
        find_body_refusal("codex", body(tools=[{"type": "function", "name": "f"}, {"type": kind}]))
        == f"tool-type:{kind}"
    )


def test_codex_refuses_a_tool_with_no_type_and_malformed_tool_lists():
    assert find_body_refusal("codex", body(tools=[{"name": "f"}])) == "tool-type:None"
    assert find_body_refusal("codex", body(tools="x")) == "malformed-tools"
    assert find_body_refusal("codex", body(tools=[1])) == "malformed-tools"


def test_codex_checks_additional_tools_inside_input_items():
    ok = {"type": "additional_tools", "tools": [{"type": "function", "name": "f"}]}
    bad = {"type": "additional_tools", "tools": [{"type": "web_search"}]}
    assert find_body_refusal("codex", body(input=[{"type": "message"}, ok])) is None
    assert find_body_refusal("codex", body(input=[{"type": "message"}, bad])) == "tool-type:web_search"


# --- tool calls for the guard -----------------------------------------------------------------------------


def test_claude_tool_use_blocks_in_the_conversation_are_extracted():
    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "ok"},
                {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls"}},
                {"type": "tool_use", "id": "toolu_2", "name": "Read", "input": {"file_path": "/a"}},
            ],
        },
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "x"}]},
    ]
    assert extract_tool_calls("claude", body(messages=messages)) == [
        ("toolu_1", "Bash", {"command": "ls"}),
        ("toolu_2", "Read", {"file_path": "/a"}),
    ]


def test_codex_function_custom_and_local_shell_calls_are_extracted():
    items = [
        {"type": "message", "role": "user", "content": []},
        {
            "type": "function_call",
            "call_id": "c1",
            "name": "read_file",
            "arguments": json.dumps({"path": "/a"}),
        },
        {"type": "custom_tool_call", "call_id": "c2", "name": "apply_patch", "input": "*** Begin Patch"},
        {"type": "local_shell_call", "call_id": "c3", "action": {"type": "exec", "command": ["ls", "-la"]}},
        {
            "type": "function_call",
            "call_id": "c4",
            "name": "shell",
            "arguments": json.dumps({"command": ["cat", "a b"]}),
        },
        {"type": "function_call_output", "call_id": "c1", "output": "x"},
    ]
    assert extract_tool_calls("codex", body(input=items)) == [
        ("c1", "read_file", {"path": "/a"}),
        ("c2", "apply_patch", {"input": "*** Begin Patch"}),
        ("c3", "Bash", {"command": "ls -la"}),
        ("c4", "Bash", {"command": "cat 'a b'"}),
    ]


def test_extraction_survives_garbage():
    assert extract_tool_calls("claude", b"nope") == []
    assert extract_tool_calls("claude", body(messages="x")) == []
    assert extract_tool_calls(
        "claude", body(messages=[{"content": [{"type": "tool_use", "id": 1, "input": 3}]}])
    ) == [("1", "", {})]
    assert extract_tool_calls(
        "codex", body(input=[{"type": "function_call", "name": "f", "arguments": "{bad"}])
    ) == [("", "f", {})]
    assert extract_tool_calls("gemini", body(messages=[])) == []


def test_extracted_codex_shell_calls_are_judged_by_the_guard_like_claudes_bash():
    config = {"task_project": "task", "forbidden_paths": ["/forbidden/**"]}
    items = [
        {"type": "local_shell_call", "call_id": "c", "action": {"command": ["cat", "/forbidden/answer.txt"]}}
    ]
    ((_, name, tool_input),) = extract_tool_calls("codex", body(input=items))
    decision = _seal_guard.decide(name, tool_input, config, cwd="/work")
    assert not decision.allow


def test_the_model_name_is_logged_short_and_never_raises():
    assert _seal_model.read_model_name(body(model="claude-x")) == "claude-x"
    assert _seal_model.read_model_name(body(model="m" * 500)) == "m" * 64
    assert _seal_model.read_model_name(b"x") == "" and _seal_model.read_model_name(body(model=3)) == ""


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize(
    "raw",
    [
        b'{"model": "a", "model": "b"}',
        b'{"a": {"tools": [], "tools": [1]}}',
        b'{"messages": [{"role": "user", "role": "system"}]}',
    ],
    ids=["top-level", "nested", "inside-a-list"],
)
def test_a_body_with_a_duplicate_key_at_any_depth_is_refused(engine, raw):
    assert find_body_refusal(engine, raw) == "duplicate-key"
