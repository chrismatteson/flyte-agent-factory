"""The Gemini design stays inside the Antigravity terms (owner-provided, 2026-12-02; see docs/engines.md).

(a) only `agy` uses the OAuth token: no module that touches it can reach a network endpoint;
(b) `agy` runs unmodified as a subagent: pinned path, headless `-p`, no override flags or env;
(c) one owner: a profile can name exactly one `[gemini]` account.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from flyte_agent_factory import _gemini_credentials, _images, _profile, _unprivileged, _usage
from flyte_agent_factory._gemini import _CLI, GeminiProcess
from tests.test_images import _layer_values

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "flyte_agent_factory"

# Everything that reads, moves or leases the token, plus every Gemini module and script.
AUDITED = sorted(
    {
        *SRC.glob("_gemini*.py"),
        *SRC.glob("gemini_lease.py"),
        *(
            SRC / f"{name}.py"
            for name in (
                "_secret_account_lease",
                "_account_lease",
                "_secret_credentials",
                "_secret_recovery",
                "_secret_holder_pod",
                "_secret_operation_journal",
                "_account_safety",
            )
        ),
        *(ROOT / "scripts").glob("*gemini*"),
    }
)

#: Imports that could carry the token to a server. Matched on the module or any submodule.
NETWORK_MODULES = (
    "urllib.request",
    "http.client",
    "socket",
    "requests",
    "httpx",
    "aiohttp",
    "google.auth",
    "google.oauth2",
    "googleapiclient",
    "grpc",
    "ssl",
)
#: Whitelist 1, imports: module -> why it is not a path for the token to reach Google.
ALLOWED_NETWORK_IMPORTS = {
    "kubernetes": "the Kubernetes client talks to the cluster API, which is where the lease Secret lives",
}
#: Whitelist 2, host literals: module -> (the hosts it may name, why it is not a call). Add an entry only for
#: code that parses or recognises the URL `agy` prints, never one that fetches it.
ALLOWED_HOST_LITERALS: dict[str, tuple[tuple[str, ...], str]] = {
    "_gemini_login.py": (
        ("accounts.google.com", "antigravity.google"),
        "recognises the sign-in link agy prints and the callback URL the owner pastes back; it opens neither",
    ),
}
HOST_LITERALS = ("googleapis.com", "oauth2.googleapis", "accounts.google.com", "antigravity.google")


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(), filename=str(path))


def _imports(tree: ast.Module) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module)
            # `from google import auth` is `google.auth`.
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def test_audit_covers_the_token_modules():
    names = {p.name for p in AUDITED}
    assert {
        "_gemini.py",
        "_gemini_credentials.py",
        "_secret_account_lease.py",
        "check_gemini_token.py",
    } <= names
    assert len(AUDITED) >= 15


@pytest.mark.parametrize("path", AUDITED, ids=lambda p: p.name)
def test_no_network_client_is_imported(path):
    for name in _imports(_tree(path)):
        top = name.split(".")[0]
        if top in ALLOWED_NETWORK_IMPORTS:
            continue
        for banned in NETWORK_MODULES:
            assert not (name == banned or name.startswith(banned + ".")), f"{path.name} imports {name}"


@pytest.mark.parametrize("path", AUDITED, ids=lambda p: p.name)
def test_no_google_endpoint_literal(path):
    allowed = ALLOWED_HOST_LITERALS.get(path.name, ((), ""))[0]
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for host in HOST_LITERALS:
                if host in allowed:
                    continue
                assert host not in node.value, f"{path.name} names {host}"


def test_whitelists_are_used_and_explained():
    # A stale whitelist entry silently widens the scan.
    importers = {p.name for p in AUDITED if any(i.split(".")[0] == "kubernetes" for i in _imports(_tree(p)))}
    assert importers, "the kubernetes whitelist entry is unused"
    assert all(ALLOWED_NETWORK_IMPORTS.values()) and all(why for _, why in ALLOWED_HOST_LITERALS.values())
    assert set(ALLOWED_HOST_LITERALS) <= {p.name for p in AUDITED}
    by_name = {p.name: p for p in AUDITED}
    for name, (hosts, _) in ALLOWED_HOST_LITERALS.items():
        text = by_name[name].read_text()
        assert all(host in text for host in hosts), f"stale host whitelist for {name}"


# (b) agy runs unmodified, headless, as a subagent.

#: The only flags a turn passes; each is an `agy` option, none replaces its prompt, tools or endpoint.
EXPECTED_FLAGS = ["--print-timeout", "-p", "--output-format", "--model", "--effort", "--conversation"]
#: Words that would mark an override of the harness if they ever appeared in a flag.
OVERRIDE_WORDS = (
    "system",
    "instruction",
    "tool",
    "endpoint",
    "base-url",
    "base_url",
    "proxy",
    "api",
    "host",
    "url",
)


async def _argv_and_env(tmp_path, monkeypatch, **kwargs):
    seen: dict[str, Any] = {}

    async def capture(label, *argv, **options):
        seen["argv"], seen["env"] = list(argv), options["env"]
        raise OSError("stop before launch")

    monkeypatch.setattr(_unprivileged, "spawn", capture)
    process = GeminiProcess(cwd=tmp_path, pending_file=tmp_path / "pending.json", **kwargs)
    with pytest.raises(OSError, match="stop before launch"):
        await process.submit("do the task")
    return seen


async def test_turn_runs_the_pinned_agy_headless_without_overrides(tmp_path, monkeypatch):
    seen = await _argv_and_env(
        tmp_path, monkeypatch, env={"HOME": "/h"}, model="m", effort="high", conversation_id="c1"
    )
    # shim_argv: python -I -c SHIM go ready proof grace reap, then agy's own argv.
    agy = seen["argv"][9:]
    assert agy[0] == _CLI == "/opt/antigravity/agy"
    assert agy[0].startswith("/")
    assert "-p" in agy and agy[agy.index("-p") + 1] == "do the task"
    flags = [a for a in agy[1:] if a.startswith("-") and a != "do the task"]
    assert flags == EXPECTED_FLAGS
    for flag in flags:
        assert not any(word in flag for word in OVERRIDE_WORDS), flag


async def test_turn_without_optional_settings_passes_only_the_base_flags(tmp_path, monkeypatch):
    seen = await _argv_and_env(tmp_path, monkeypatch, env={})
    assert seen["argv"][10:] == [
        "--print-timeout",
        "900s",
        "-p",
        "do the task",
        "--output-format",
        "stream-json",
    ]


POISON = {
    "HTTPS_PROXY": "http://proxy",
    "HTTP_PROXY": "http://proxy",
    "ALL_PROXY": "http://proxy",
    "https_proxy": "http://proxy",
    "OPENAI_BASE_URL": "http://other",
    "ANTHROPIC_BASE_URL": "http://other",
    "GOOGLE_API_BASE_URL": "http://other",
    "GEMINI_BASE_URL": "http://other",
    "GOOGLE_GEMINI_BASE_URL": "http://other",
    "AGY_API_ENDPOINT": "http://other",
    "AGY_MODEL_URL": "http://other",
    "SSL_CERT_FILE": "/x",
    "NODE_OPTIONS": "--require /x",
    "LANG": "C",
}


def test_agy_env_has_no_base_url_or_proxy_override(tmp_path):
    env = _gemini_credentials.process_env(POISON, tmp_path)
    for key in env:
        upper = key.upper()
        assert not (upper.endswith(("_BASE_URL", "_ENDPOINT", "_MODEL_URL")) or "PROXY" in upper), key
    assert env["HOME"] == str(tmp_path)
    assert env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"


async def test_the_env_reaching_agy_is_what_process_env_built(tmp_path, monkeypatch):
    env = _gemini_credentials.process_env(POISON, tmp_path)
    seen = await _argv_and_env(tmp_path, monkeypatch, env={**env, "PYTHONPATH": "/x", "LD_PRELOAD": "/x"})
    assert seen["env"] == env


def test_image_installs_agy_by_checksum_and_never_patches_it():
    # test_images.test_antigravity_install_is_opt_in_and_checks_the_archive runs the install and shows a wrong
    # digest fails it. Here: the pinned digest is in the command that fetches agy, and nothing rewrites it.
    assert re.fullmatch(r"[0-9a-f]{64}", _images.ANTIGRAVITY_SHA256)
    commands = _layer_values(_images.with_antigravity(_images.agent_image()), "commands")
    install = next(c for c in commands if "agy_cli_linux_x64.tar.gz" in c)
    assert f"{_images.ANTIGRAVITY_SHA256}  /tmp/antigravity.tgz" in install and "sha256sum -c" in install
    for command in commands:
        if "antigravity" in command and command is not install:
            assert not re.search(r"\b(patchelf|sed -i|patch|perl -pi|truncate)\b", command)
    assert not re.search(r"\b(patchelf|sed -i|patch|perl -pi)\b", install)


# Roles that may pin Gemini (docs/engines.md).

PIN_KEYS = [
    "COORDINATOR_ENGINE",
    "AUTHOR_ENGINE",
    "DELEGATE_ENGINE",
    "PLANNER_ENGINE",
    "CONTRACT_ENGINE",
    "ARBITER_ENGINE",
    "JUDGEMENT_ENGINE",
    "JUDGE_ENGINE",
    "CORRECTNESS_ENGINE",
    "COMPLETENESS_ENGINE",
    "CRAFT_ENGINE",
    "CORRECTNESS_CHECK_ENGINE",
    "COMPLETENESS_CHECK_ENGINE",
]
#: `*_ENGINE` policy keys that are not a role's pin: a planner-written admission, and a QA switch.
NOT_PINS = {"ADMITTED_ENGINE", "QA_DIFFERENT_ENGINE"}


def test_pin_list_is_every_engine_policy_key():
    """No pin is missing from the documented list, and none is listed that the factory does not read."""
    from flyte_agent_factory._policy import POLICY_KEYS

    assert set(PIN_KEYS) == {k for k in POLICY_KEYS if k.endswith("_ENGINE")} - NOT_PINS


def test_doc_table_lists_every_pin_that_accepts_gemini():
    doc = (ROOT / "docs" / "engines.md").read_text()
    section = doc.split("### Roles that may pin Gemini")[1].split("\n## ")[0]
    for key in PIN_KEYS:
        assert f"`{key}`" in section, key


@pytest.mark.parametrize("key", PIN_KEYS)
def test_every_listed_pin_accepts_gemini_in_a_profile(key):
    from flyte_agent_factory import _factory_base

    text = _factory_base.PROFILE.text.replace("[policy]\n", f'[policy]\n{key} = "gemini"\n', 1)
    assert f'{key} = "gemini"' in text
    # A Gemini pin needs the account and its credential (C24): without them the parse refuses it.
    with pytest.raises(_profile.ProfileError, match="gemini"):
        _profile.parse(text)
    text += (
        '\n[gemini]\naccount = "account-a"\n[gemini.credential]\nbackend = "kubernetes"\n'
        'namespace = "agents"\nname = "gemini.login"\nkey = "token.json"\n'
    )
    _profile.parse(text)
    with pytest.raises(_profile.ProfileError):
        _profile.parse(text.replace('"gemini"', '"gemin"', 1))


@pytest.mark.parametrize(
    ("purpose", "key"),
    [
        ("planner", "PLANNER_ENGINE"),
        ("contract", "CONTRACT_ENGINE"),
        ("arbiter", "ARBITER_ENGINE"),
        ("judgement", "JUDGEMENT_ENGINE"),
        ("correctness", "JUDGE_ENGINE"),
        ("craft", "CRAFT_ENGINE"),
        ("completeness-check", "COMPLETENESS_CHECK_ENGINE"),
    ],
)
def test_usage_pins_gemini_per_purpose(monkeypatch, purpose, key):
    monkeypatch.setenv(f"AGENT_FACTORY_{key}", "gemini")
    assert _usage._static_engine(purpose) == ("gemini", True)


def test_every_reviewer_call_is_a_workspace_subagent():
    # No caller reaches an engine except through `_call_reviewer`, which starts the sub-agent action; that
    # action runs `agy -p` in a work directory (`_gemini_worker`). A one-shot completion path would show up
    # as a module outside this set calling an engine directly.
    callers = {
        p.name for p in SRC.glob("*.py") if "_call_reviewer(" in p.read_text() and p.name != "_reviewer.py"
    }
    assert callers == {
        "_check_findings.py",
        "_contract.py",
        "_judgement.py",
        "_review.py",
        "_session_setup.py",
    }
    for name in callers:
        for node in ast.walk(_tree(SRC / name)):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "_call_reviewer":
                keywords = {k.arg for k in node.keywords}
                assert "workdir" in keywords, f"{name}: a reviewer call without a workspace"


# (c) a single owner.


@pytest.mark.parametrize(
    "text",
    [
        # A second table is a TOML redefinition.
        '[gemini]\naccount = "account-a"\n[gemini]\naccount = "account-b"',
        '[[gemini]]\naccount = "account-a"\n[[gemini]]\naccount = "account-b"',
        '[gemini]\naccounts = ["account-a", "account-b"]',
        '[gemini]\naccount = ["account-a", "account-b"]',
    ],
)
def test_a_profile_cannot_name_two_gemini_accounts(text):
    from tests.test_profile_gemini import parse

    with pytest.raises(Exception):  # noqa: B017 -- TOML redefinition and ProfileError are both a rejection
        parse(text)
