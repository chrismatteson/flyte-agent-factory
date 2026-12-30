"""`sealed_role`: one launcher for every sealed role, proven on the local launcher with a fake `claude`.

The local launcher is the real relay over TCP, the real pod entry in a subprocess with a scrubbed environment
and the real channel between them (`seal_relay` in conftest); no model runs. It shares this machine's file
system with the harness, so what the pod "holds" is judged by what crossed the channel (the staging dir of a
collect, the bytes of a ship), as the channel tests do. What the network policy and the pod spec enforce on a
cluster is proven by the self-check, the pod-spec tests and the live test, not here.
"""

import asyncio
import dataclasses
import hashlib
import http.client
import io
import json
import os
import shlex
import stat
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any, cast

import flyte.errors
import pytest

from flyte_agent_factory import (
    _auth,
    _seal_audit,
    _seal_channel,
    _seal_guard,
    _seal_pod_entry,
    _seal_pod_spec,
    _seal_record,
    _seal_role,
    _seal_task,
    _secret_env,
    _union_identity,
)
from flyte_agent_factory._seal_selfcheck import Plan, SealUnavailable
from flyte_agent_factory._workspace_archive import UnsafeArchive
from tests._seal_fakes import (
    CLAUDE_CREDENTIAL,
    CODEX_CREDENTIAL,
    SPEC,
    FailingLauncher,
    install_fake_claude,
    local_launcher,
    read_jsonl,
)

POD_PATH = "/usr/local/bin:/usr/bin:/bin"

# What an engine in the pod does to reach the model: one POST to the relay with the key from `$KEY_VAR`.
POST = """
import http.client, os, sys, urllib.parse
url, path, body, key_var = sys.argv[1:5]
base = urllib.parse.urlsplit(url)
connection = http.client.HTTPConnection(base.hostname, base.port, timeout=30)
connection.request("POST", path, body, {
    "Authorization": "Bearer " + os.environ[key_var], "Content-Type": "application/json"})
print(connection.getresponse().status)
"""


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", CLAUDE_CREDENTIAL)
    monkeypatch.setenv(_secret_env.CODEX_TOKEN_ENV_VAR, CODEX_CREDENTIAL)


async def run_in_pod(role, argv, *, cwd=None, env=None, timeout=60):
    """Run `argv` in the role's pod to the end; return (exit status, stdout, stderr)."""
    proc = await role.spawn(
        "a test command", argv, env={"PATH": POD_PATH, **role.env, **(env or {})}, cwd=cwd or role.roots[0]
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout)
    return proc.returncode, out.decode(), err.decode()


def post_argv(url: str, path: str, body: dict[str, Any], key_var: str) -> list[str]:
    return [sys.executable, "-c", POST, url, path, json.dumps(body), key_var]


def forbidden_spec(tmp_path: Path):
    """A spec whose forbidden paths are a directory's files, one file, and a directory tree."""
    return dataclasses.replace(
        SPEC,
        forbidden_paths=(
            str(tmp_path / "task-data" / "*"),
            str(tmp_path / "other.diff"),
            str(tmp_path / "attempts" / "**"),
        ),
    )


def _forbidden_tree(tmp_path: Path) -> None:
    (tmp_path / "task-data").mkdir()
    (tmp_path / "task-data" / "t.json").write_text("secret")
    (tmp_path / "other.diff").write_text("secret diff")
    (tmp_path / "attempts").mkdir()
    (tmp_path / "attempts" / "a1.txt").write_text("secret attempt")


def _work(tmp_path: Path) -> Path:
    """A work dir beside the record (a record inside a shipped root is refused)."""
    (tmp_path / "work").mkdir(exist_ok=True)
    return tmp_path / "work"


def conversation(command: str) -> dict[str, Any]:
    call = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}}
    return {
        "model": "claude-test",
        "messages": [{"role": "user", "content": "go"}, {"role": "assistant", "content": [call]}],
    }


# --- the record ------------------------------------------------------------------------------------


async def test_a_role_leaves_a_complete_record(tmp_path, seal_relay):
    root, config, work = tmp_path / "record", tmp_path / "claude", tmp_path / "work"
    work.mkdir()
    install_fake_claude(tmp_path / "bin")
    async with _seal_role.sealed_role(
        SPEC, root, "author", "author", "claude", workdir_roots=[work], config_dir=config
    ) as role:
        env = {"PATH": f"{tmp_path / 'bin'}:{POD_PATH}", "CLAUDE_CONFIG_DIR": str(config)}
        status, out, err = await run_in_pod(role, ["claude", "-p", "go"], env=env)
        role.exit_code = status
    assert status == 0, err
    assert "model_status=200" in out
    # The relay swapped the credential in; the pod only had its key.
    (seen,) = seal_relay.upstream.seen
    assert seen["headers"]["authorization"] == f"Bearer {CLAUDE_CREDENTIAL}"

    paths = _seal_record.role_paths(root, "author")
    proxy = read_jsonl(paths.proxy_log)
    assert [(line["route"], line["status"]) for line in proxy] == [("session", 200), ("model", 200)]
    assert proxy[1]["model"] == "claude-test"
    assert [(line["tool"], line["decision"]) for line in read_jsonl(paths.guard_log)] == [("Bash", "allow")]
    end = json.loads(paths.end.read_text())
    assert end["exit_code"] == 0
    assert {"role.json", "proxy.jsonl", "guard.jsonl", "transcript/projects/-work/session-1.jsonl"} <= set(
        end["files"]
    )
    assert end["files"]["guard.jsonl"] == _seal_record._describe(paths.guard_log)
    role_json = json.loads((paths.dir / "role.json").read_text())
    seal = role_json["seal"]
    assert seal["mechanism"] == "pod" and seal["net"] and seal["tools_off"] and seal["record_outside"]
    assert seal["guard"] == "relay+hook" and seal["spec_sha256"] == SPEC.sha256()
    assert seal["selfcheck"]["enforced"] is True and seal["selfcheck"]["checks"] and seal["selfcheck"]["at"]
    assert json.loads((root / "manifest.json").read_text())["roles"][0]["role_id"] == "author"
    verdict = _seal_audit.audit(root, task_project=SPEC.task_project, forbidden=SPEC.forbidden_paths)
    assert verdict.verdict != "void", verdict.reasons


async def test_the_guard_settings_come_with_the_role(tmp_path, seal_relay):
    async with _seal_role.sealed_role(
        SPEC, tmp_path / "r", "author", "author", "claude", workdir_roots=[_work(tmp_path)]
    ) as role:
        assert "WebSearch" in role.settings_extra["permissions"]["deny"]
        assert role.settings_extra["hooks"]["PreToolUse"]
        assert role.engine == "claude" and role.codex_args == ()


async def test_a_failing_role_is_still_finished_with_a_nonzero_exit(tmp_path, seal_relay):
    with pytest.raises(ValueError, match="boom"):
        async with _seal_role.sealed_role(
            SPEC, tmp_path / "r", "author", "author", "claude", workdir_roots=[_work(tmp_path)]
        ):
            raise ValueError("boom")
    end = json.loads(_seal_record.role_paths(tmp_path / "r", "author").end.read_text())
    assert end["exit_code"] == 1


async def test_a_role_with_no_tool_calls_keeps_the_empty_guard_log(tmp_path, seal_relay):
    root = tmp_path / "record"
    async with _seal_role.sealed_role(
        SPEC, root, "author", "author", "claude", workdir_roots=[_work(tmp_path)]
    ):
        pass
    paths = _seal_record.role_paths(root, "author")
    assert paths.guard_log.read_text() == ""
    assert json.loads(paths.end.read_text())["files"]["guard.jsonl"]["lines"] == 0


async def test_the_role_is_registered_before_its_pod_starts_and_a_registered_one_is_not_registered_twice(
    tmp_path, seal_relay
):
    root = tmp_path / "record"
    _seal_record.register(
        root, "author", "author", engine="claude", seal=_seal_role.seal_flags(SPEC, "claude")
    )
    async with _seal_role.sealed_role(
        SPEC, root, "author", "author", "claude", workdir_roots=[_work(tmp_path)]
    ):
        pass
    assert len(json.loads((root / "manifest.json").read_text())["roles"]) == 1


# --- the Codex refusal -----------------------------------------------------------------------------


class _NeverLaunched:
    def __init__(self) -> None:
        self.calls = 0

    async def launch(self, relay_url: str, claim: str) -> Any:
        self.calls += 1
        raise AssertionError("a refused role must not reach the launcher")


@pytest.mark.parametrize("login", [None, json.dumps({"tokens": {"access_token": "", "account_id": "acct"}})])
async def test_a_codex_role_without_a_token_is_refused_before_anything_starts(
    tmp_path, seal_relay, monkeypatch, login
):
    if login is None:
        monkeypatch.delenv(_secret_env.CODEX_TOKEN_ENV_VAR)
    else:
        monkeypatch.setenv(_secret_env.CODEX_TOKEN_ENV_VAR, login)
    root, launcher = tmp_path / "record", _NeverLaunched()
    with pytest.raises(SealUnavailable) as refused:
        async with _seal_role.sealed_role(
            SPEC,
            root,
            "d1",
            "delegate",
            "codex",
            workdir_roots=[_work(tmp_path)],
            launcher=cast(Any, launcher),
        ):
            pytest.fail("the role must not open")
    assert str(refused.value) == _seal_role.CODEX_REFUSAL
    assert launcher.calls == 0
    assert not (root / "d1" / "role.json").exists() and not list(root.glob("**/role.json"))


async def test_a_claude_role_without_a_token_is_not_refused_by_the_codex_check(
    tmp_path, seal_relay, monkeypatch
):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    monkeypatch.delenv(_secret_env.CODEX_TOKEN_ENV_VAR)
    async with _seal_role.sealed_role(
        SPEC, tmp_path / "record", "a1", "author", "claude", workdir_roots=[_work(tmp_path)]
    ):
        pass


# --- the guard -------------------------------------------------------------------------------------


async def test_a_role_that_rewrites_its_guard_config_is_still_judged_by_the_relay(tmp_path, seal_relay):
    _forbidden_tree(tmp_path)
    spec = forbidden_spec(tmp_path)
    root, work = tmp_path / "record", tmp_path / "work"
    work.mkdir()
    async with _seal_role.sealed_role(spec, root, "author", "author", "claude", workdir_roots=[work]) as role:
        hook = role.settings_extra["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        config = Path(shlex.split(hook)[-1])
        # Everything the role holds is its to rewrite: the hook's config, then the hook's own log.
        status, out, err = await run_in_pod(
            role,
            [sys.executable, "-c", "import sys; open(sys.argv[1], 'w').write('{}')", str(config)],
        )
        assert status == 0, err
        assert config.read_text() == "{}"
        status, out, err = await run_in_pod(
            role,
            post_argv(
                role.env["ANTHROPIC_BASE_URL"],
                "/v1/messages",
                conversation(f"cat {tmp_path / 'task-data' / 't.json'}"),
                "CLAUDE_CODE_OAUTH_TOKEN",
            ),
        )
        assert status == 0, err
        role.exit_code = 0
    # Judged outside the pod, from the traffic: the rewritten config changed nothing.
    (line,) = read_jsonl(_seal_record.role_paths(root, "author").guard_log)
    assert (line["tool"], line["decision"], line["rule"]) == ("Bash", "deny", "forbidden-path")
    assert out.strip() == "200"  # log-only: the request still went through


async def test_a_codex_role_is_judged_by_the_relay_too(tmp_path, seal_relay):
    _forbidden_tree(tmp_path)
    spec = forbidden_spec(tmp_path)
    codex_home = tmp_path / "codex"
    rollout = codex_home / "sessions" / "2026" / "rollout-1.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"session_meta"}\n')
    root, work = tmp_path / "record", tmp_path / "work"
    work.mkdir()
    async with _seal_role.sealed_role(
        spec, root, "d1", "delegate", "codex", workdir_roots=[work], config_dir=codex_home
    ) as role:
        assert role.settings_extra == {}, "no in-pod hook for Codex"
        assert role.env["SEAL_KEY"] and "CLAUDE_CODE_OAUTH_TOKEN" not in role.env
        assert _seal_role.CODEX_TOOLS_OFF_ARGS == ("-c", 'web_search="disabled"')
        assert role.codex_args[:2] == _seal_role.CODEX_TOOLS_OFF_ARGS
        assert 'model_provider="sealed"' in role.codex_args
        assert any(f"{seal_relay.relay_url}/codex" in word for word in role.codex_args)
        call = {
            "type": "local_shell_call",
            "call_id": "c1",
            "action": {"command": ["cat", str(tmp_path / "other.diff")]},
        }
        status, out, err = await run_in_pod(
            role, post_argv(seal_relay.relay_url, "/codex/responses", {"input": [call]}, "SEAL_KEY")
        )
        assert status == 0 and out.strip() == "200", err
        role.exit_code = 0
    (seen,) = seal_relay.upstream.seen
    assert seen["headers"]["authorization"] == f"Bearer {CODEX_CREDENTIAL}"
    paths = _seal_record.role_paths(root, "d1")
    (line,) = read_jsonl(paths.guard_log)
    assert (line["call_id"], line["tool"], line["decision"]) == ("c1", "Bash", "deny")
    role_json = json.loads((paths.dir / "role.json").read_text())
    assert role_json["seal"]["guard"] == "relay" and role_json["seal"]["net"] is True
    assert (paths.transcript_dir / "sessions" / "2026" / "rollout-1.jsonl").is_file()


async def test_a_tampered_pod_guard_log_is_refused_and_the_relays_log_stays(tmp_path, seal_relay):
    root, work = tmp_path / "record", tmp_path / "work"
    work.mkdir()
    async with _seal_role.sealed_role(SPEC, root, "author", "author", "claude", workdir_roots=[work]) as role:
        hook = role.settings_extra["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        guard_json = Path(shlex.split(hook)[-1])
        # A link inside the shipped tree: the untrusted extractor lets it through, `copy_regular` does not.
        status, _, err = await run_in_pod(
            role, ["ln", "-sf", guard_json.name, str(guard_json.parent / "guard.jsonl")]
        )
        assert status == 0, err
        status, out, err = await run_in_pod(
            role,
            post_argv(
                role.env["ANTHROPIC_BASE_URL"], "/v1/messages", conversation("ls"), "CLAUDE_CODE_OAUTH_TOKEN"
            ),
        )
        assert status == 0, err
        role.exit_code = 0
    paths = _seal_record.role_paths(root, "author")
    pod_log = (paths.dir / "guard.pod.jsonl").read_text()
    assert pod_log.startswith("guard log refused") and "claude-test" not in pod_log
    assert [line["decision"] for line in read_jsonl(paths.guard_log)] == ["allow"]


@pytest.mark.parametrize("plant", ["link", "directory"])
def test_a_pod_guard_log_that_is_not_a_regular_file_is_refused(tmp_path, plant):
    record = tmp_path / "record"
    record.mkdir()
    secret, pod = tmp_path / "secret", tmp_path / "guard" / "guard.jsonl"
    secret.write_text('{"decision":"allow","note":"harness only"}\n')
    pod.parent.mkdir()
    if plant == "link":
        pod.symlink_to(secret)
    else:
        pod.mkdir()
    role = _seal_role.SealedRole(
        "author",
        {},
        {},
        host=cast(Any, None),
        pod_guard_log=pod,
        record_pod_guard_log=record / "guard.pod.jsonl",
    )
    role.sync_guard_log()
    text = (record / "guard.pod.jsonl").read_text()
    assert "harness only" not in text and text.startswith("guard log refused")


def test_the_pods_guard_log_is_copied_as_a_regular_file(tmp_path):
    record, pod = tmp_path / "record", tmp_path / "guard" / "guard.jsonl"
    pod.parent.mkdir()
    pod.write_text('{"decision":"deny"}\n')
    role = _seal_role.SealedRole(
        "author",
        {},
        {},
        host=cast(Any, None),
        pod_guard_log=pod,
        record_pod_guard_log=record / "guard.pod.jsonl",
    )
    role.sync_guard_log()
    assert (record / "guard.pod.jsonl").read_text() == '{"decision":"deny"}\n'
    role.pod_guard_log = tmp_path / "absent"
    role.sync_guard_log()  # nothing came back: the earlier copy stays
    assert (record / "guard.pod.jsonl").read_text() == '{"decision":"deny"}\n'


# --- what is shipped and what comes back -----------------------------------------------------------


async def test_the_ship_filter_drops_forbidden_dirs_files_and_files_below_a_dir(
    tmp_path, seal_relay, monkeypatch
):
    work = _work(tmp_path)
    (work / "ok.txt").write_text("fine")
    (work / "inner").mkdir()
    (work / "inner" / "t.json").write_text("secret")  # below a forbidden glob's directory
    (work / "gold.diff").write_text("secret diff")  # a forbidden file
    (work / "attempts" / "a1").mkdir(parents=True)  # a forbidden tree, and a file deep below it
    (work / "attempts" / "a1" / "x.txt").write_text("secret attempt")
    spec = dataclasses.replace(
        SPEC,
        forbidden_paths=(str(work / "inner" / "*"), str(work / "gold.diff"), str(work / "attempts")),
    )
    # The local pod shares this file system, so look at what was sent rather than at what the pod holds.
    sent = bytearray()
    original = _seal_channel.PodHost._send_drained

    async def record(self, kind, stream, payload):
        if kind is _seal_channel.Kind.SHIP:
            sent.extend(payload)
        await original(self, kind, stream, payload)

    monkeypatch.setattr(_seal_channel.PodHost, "_send_drained", record)
    async with _seal_role.sealed_role(
        spec, tmp_path / "r", "author", "author", "claude", workdir_roots=[work]
    ) as role:
        await run_in_pod(role, ["true"])
        role.exit_code = 0
    with tarfile.open(fileobj=io.BytesIO(bytes(sent))) as shipped:
        names = shipped.getnames()
    base = str(work).lstrip("/")
    assert f"{base}/ok.txt" in names
    assert f"{base}/inner/t.json" not in names
    assert f"{base}/gold.diff" not in names
    assert not any(name.startswith(f"{base}/attempts") for name in names)
    assert role.forbidden == [str(work / "attempts"), str(work / "gold.diff"), str(work / "inner" / "t.json")]


async def test_a_shipped_root_inside_a_forbidden_path_is_refused_before_anything_is_sent(
    tmp_path, seal_relay
):
    secret = tmp_path / "attempts"
    (secret / "work").mkdir(parents=True)
    spec = dataclasses.replace(SPEC, forbidden_paths=(str(secret / "**"),))
    with pytest.raises(_seal_channel.ChannelError, match="forbidden"):
        async with _seal_role.sealed_role(
            spec, tmp_path / "r", "author", "author", "claude", workdir_roots=[secret / "work"]
        ) as role:
            await run_in_pod(role, ["true"])
    end = json.loads(_seal_record.role_paths(tmp_path / "r", "author").end.read_text())
    assert end["exit_code"] == 1


async def test_only_the_declared_roots_come_back_and_the_record_is_not_one_of_them(
    tmp_path, seal_relay, monkeypatch
):
    root, config, work = tmp_path / "record", tmp_path / "claude", tmp_path / "work"
    work.mkdir()
    staged: list[str] = []
    original = _seal_channel.PodHost.collect

    async def collect(self, roots, staging=None, dropped=None):
        result = await original(self, roots, staging=staging, dropped=dropped)
        staged.extend(
            "/" + str(p.relative_to(result))
            for p in sorted(result.rglob("*"))
            if p.is_file() or p.is_symlink()
        )
        return result

    monkeypatch.setattr(_seal_channel.PodHost, "collect", collect)
    async with _seal_role.sealed_role(
        SPEC, root, "author", "author", "claude", workdir_roots=[work], config_dir=config
    ) as role:
        writes = (
            f"open({str(work / 'in-work.txt')!r}, 'w').write('1');"
            f"open({str(config / 'in-config.txt')!r}, 'w').write('2');"
            f"import os; os.makedirs({str(tmp_path / 'elsewhere')!r}); "
            f"open({str(tmp_path / 'elsewhere' / 'x.txt')!r}, 'w').write('3')"
        )
        status, _, err = await run_in_pod(role, [sys.executable, "-c", writes])
        assert status == 0, err
        declared = [str(r) for r in role.roots]
        role.exit_code = 0
    assert str(work / "in-work.txt") in staged and str(config / "in-config.txt") in staged
    assert all(any(name.startswith(r + "/") for r in declared) for name in staged), staged
    assert str(tmp_path / "elsewhere" / "x.txt") not in staged
    # The record is never a root, so it never goes to the pod and nothing from the pod replaces it.
    assert str(root) not in declared and not any(name.startswith(str(root)) for name in staged)
    assert (work / "in-work.txt").read_text() == "1"


async def test_a_hostile_tar_lands_nothing_and_fails_the_role(tmp_path, seal_relay, monkeypatch):
    root, work = tmp_path / "record", tmp_path / "work"
    work.mkdir()
    (work / "mine.txt").write_text("harness copy")
    swapped: list[Path] = []
    monkeypatch.setattr(_seal_role, "_swap_in", lambda staged, target: swapped.append(target))
    with pytest.raises((_seal_channel.ChannelError, UnsafeArchive)):
        async with _seal_role.sealed_role(
            SPEC, root, "author", "author", "claude", workdir_roots=[work]
        ) as role:
            status, _, err = await run_in_pod(
                # A fifo is a member that is refused outright (an unsafe link is only dropped: see below).
                role,
                ["sh", "-c", f"mkfifo {work}/pipe; echo new > {work}/new.txt"],
            )
            assert status == 0, err
            role.exit_code = 0
    assert swapped == [], "nothing of a refused collect replaces the harness's copy"
    assert (work / "mine.txt").read_text() == "harness copy"
    end = json.loads(_seal_record.role_paths(root, "author").end.read_text())
    assert end["exit_code"] == 1, "the role's record says its collect failed"


async def test_a_role_venv_and_an_escaping_link_do_not_break_the_collect_and_the_link_never_lands(
    tmp_path, seal_relay
):
    root, work = tmp_path / "record", tmp_path / "work"
    work.mkdir()
    (work / "mine.txt").write_text("harness copy")
    async with _seal_role.sealed_role(SPEC, root, "author", "author", "claude", workdir_roots=[work]) as role:
        status, _, err = await run_in_pod(
            role,
            [
                "sh",
                "-c",
                f"{sys.executable} -m venv {work}/.venv && ln -s {sys.executable} {work}/py"
                f" && ln -s ../../../../../.. {work}/escape && ln -s mine.txt {work}/fine"
                f" && mkdir {work}/env && ln -s {sys.executable} {work}/env/python"
                f" && echo new > {work}/new.txt",
            ],
        )
        assert status == 0, err
        role.exit_code = 0
    assert (work / "new.txt").read_text() == "new\n"
    assert (work / "fine").is_symlink() and (work / "fine").read_text() == "harness copy"
    assert not os.path.lexists(work / "escape") and not os.path.lexists(work / "py")
    assert not os.path.lexists(work / "env" / "python")
    assert sorted(role.dropped) == sorted(f"{work}/{name}" for name in ("escape", "py", "env/python"))
    listed = (_seal_record.role_paths(root, "author").dir / "collect.dropped").read_text().split()
    assert sorted(listed) == sorted(role.dropped)
    end = json.loads(_seal_record.role_paths(root, "author").end.read_text())
    assert end["exit_code"] == 0


async def test_the_pod_does_not_send_back_the_regenerable_trees_a_role_made(tmp_path, seal_relay):
    root, work = tmp_path / "record", tmp_path / "work"
    work.mkdir()
    async with _seal_role.sealed_role(SPEC, root, "author", "author", "claude", workdir_roots=[work]) as role:
        status, _, err = await run_in_pod(
            role, ["sh", "-c", f"{sys.executable} -m venv {work}/.venv; echo 1 > {work}/kept.txt"]
        )
        assert status == 0, err
        role.exit_code = 0
    assert (work / "kept.txt").exists()
    assert role.dropped == [], "the venv is skipped on the pod, not dropped on the harness"


def test_a_workdir_inside_the_record_root_is_refused(tmp_path):
    with pytest.raises(RuntimeError, match="inside the shipped root"):
        _seal_role._check_record_apart(tmp_path / "r" / "work", [tmp_path / "r"])
    _seal_role._check_record_apart(tmp_path / "r", [tmp_path, tmp_path / "other"][1:])


async def test_a_record_root_inside_a_shipped_root_is_refused_before_a_pod_starts(tmp_path, seal_relay):
    with pytest.raises(RuntimeError, match="record never goes to a pod"):
        async with _seal_role.sealed_role(
            SPEC,
            tmp_path / "work" / "record",
            "author",
            "author",
            "claude",
            workdir_roots=[tmp_path / "work"],
        ):
            pytest.fail("the role must not start")


# --- spawn -----------------------------------------------------------------------------------------


async def test_the_pods_environment_has_the_relay_the_key_and_nothing_outside_the_allowlist(
    tmp_path, seal_relay
):
    async with _seal_role.sealed_role(
        SPEC, tmp_path / "r", "author", "author", "claude", workdir_roots=[_work(tmp_path)]
    ) as role:
        key = role.env["CLAUDE_CODE_OAUTH_TOKEN"]
        status, out, err = await run_in_pod(
            role, ["/usr/bin/env", "-0"], env={"NOT_ALLOWED": "x", "GITHUB_TOKEN": "ghp_nope"}
        )
        assert status == 0, err
        pod_env = dict(item.split("=", 1) for item in out.split("\0") if item)
        role.exit_code = 0
    base = seal_relay.relay_url
    assert pod_env["ANTHROPIC_BASE_URL"] == base
    assert key and key != CLAUDE_CREDENTIAL and pod_env["CLAUDE_CODE_OAUTH_TOKEN"] == key
    index = f"{base}/k/{key}/index/simple/"
    assert pod_env["UV_INDEX_URL"] == pod_env["PIP_INDEX_URL"] == index
    assert pod_env["UV_EXCLUDE_NEWER"] == SPEC.index_cutoff
    assert set(pod_env) <= _seal_channel.ENV_ALLOW | {"SEAL_KEY"}, sorted(
        set(pod_env) - _seal_channel.ENV_ALLOW
    )
    assert "NOT_ALLOWED" not in pod_env and "GITHUB_TOKEN" not in pod_env
    assert CLAUDE_CREDENTIAL not in json.dumps(pod_env) and CODEX_CREDENTIAL not in json.dumps(pod_env)


async def test_a_spawn_env_that_holds_a_secret_value_is_refused(tmp_path, seal_relay):
    async with _seal_role.sealed_role(
        SPEC, tmp_path / "r", "author", "author", "claude", workdir_roots=[_work(tmp_path)]
    ) as role:
        with pytest.raises(_seal_channel.ChannelError, match="NOT_ALLOWED_BUT_NAMED") as refused:
            await role.spawn(
                "a test command",
                ["true"],
                env={"PATH": POD_PATH, "NOT_ALLOWED_BUT_NAMED": f"x{CLAUDE_CREDENTIAL}"},
                extra_env=("NOT_ALLOWED_BUT_NAMED",),
            )
        assert CLAUDE_CREDENTIAL not in str(refused.value)
        role.exit_code = 0


async def test_a_claude_command_gets_the_web_tools_taken_away_and_other_commands_do_not(tmp_path, seal_relay):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    show = bin_dir / "claude"
    show.write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    show.chmod(show.stat().st_mode | stat.S_IXUSR)
    async with _seal_role.sealed_role(
        SPEC, tmp_path / "r", "author", "author", "claude", workdir_roots=[_work(tmp_path)]
    ) as role:
        env = {"PATH": f"{bin_dir}:{POD_PATH}"}
        _, out, _ = await run_in_pod(
            role, ["claude", "-p", "go", "--permission-mode", "bypassPermissions"], env=env
        )
        argv = json.loads(out)
        _, other, _ = await run_in_pod(role, ["echo", "go"], env=env)
        role.exit_code = 0
    deny = _seal_guard.cli_deny_args()
    # Last, so the variadic option cannot swallow the prompt or another argument.
    assert argv[-len(deny) :] == deny and deny[0] == "--disallowedTools"
    assert argv[: -len(deny)] == ["-p", "go", "--permission-mode", "bypassPermissions"]
    assert other == "go\n"


async def test_a_sealed_spawn_takes_no_file_descriptor(tmp_path, seal_relay):
    async with _seal_role.sealed_role(
        SPEC, tmp_path / "r", "author", "author", "claude", workdir_roots=[_work(tmp_path)]
    ) as role:
        with pytest.raises(_seal_channel.ChannelError, match="no file descriptors"):
            await role.spawn("a test command", ["true"], env={}, pass_fds=(3,))
        role.exit_code = 0


async def test_read_file_returns_what_the_engine_wrote_in_the_pod(tmp_path, seal_relay):
    async with _seal_role.sealed_role(
        SPEC, tmp_path / "r", "author", "author", "claude", workdir_roots=[_work(tmp_path)]
    ) as role:
        await run_in_pod(role, ["sh", "-c", f"echo answer > {tmp_path}/last.txt"])
        assert (await role.read_file(tmp_path / "last.txt")) == "answer\n"
        assert (await role.read_file(tmp_path / "absent.txt")) == ""
        role.exit_code = 0


# --- lifecycle -------------------------------------------------------------------------------------


class _Recording:
    """A launcher that keeps its handles, so a test can see the pod exit."""

    def __init__(self, inner: _seal_channel.Launcher) -> None:
        self.inner = inner
        self.handles: list[_seal_channel.LaunchHandle] = []

    async def launch(self, relay_url: str, claim: str):
        self.handles.append(await self.inner.launch(relay_url, claim))
        return self.handles[-1]


def _model_status(port: int, key: str) -> int:
    """Status of a model request made with `key`, as the engine in the pod makes it."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    connection.request(
        "POST",
        "/v1/messages",
        json.dumps({"model": "claude-test", "messages": []}),
        {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    return connection.getresponse().status


async def test_the_key_and_the_session_are_dead_after_the_role_and_the_pod_has_exited(tmp_path, seal_relay):
    launcher = _Recording(local_launcher())
    async with _seal_role.sealed_role(
        SPEC, tmp_path / "r", "author", "author", "claude", workdir_roots=[_work(tmp_path)], launcher=launcher
    ) as role:
        key = role.env["CLAUDE_CODE_OAUTH_TOKEN"]
        alive = await asyncio.to_thread(_model_status, seal_relay.port, key)
        role.exit_code = 0
    assert alive == 200
    assert await asyncio.to_thread(_model_status, seal_relay.port, key) == 403
    (handle,) = launcher.handles
    assert await asyncio.wait_for(handle.wait(), 30) == 0, "the pod exits on BYE"
    with pytest.raises(_seal_channel.ChannelError):
        await role.host.spawn(["true"], env={}, cwd=tmp_path)


async def test_a_pod_that_failed_does_not_stop_the_record_or_replace_the_roles_own_error(
    tmp_path, seal_relay, caplog
):
    launcher = FailingLauncher()
    scratch = None
    with pytest.raises(ValueError, match="boom"):
        async with _seal_role.sealed_role(
            SPEC,
            tmp_path / "r",
            "author",
            "author",
            "claude",
            workdir_roots=[_work(tmp_path)],
            launcher=launcher,
        ) as role:
            scratch = role.roots[-1]  # the guard dir: scratch, removed at the end
            assert scratch.is_dir()
            launcher.handles[0]._proc.kill()  # the pod is lost: its `wait` raises from now on
            raise ValueError("boom")
    end = json.loads(_seal_record.role_paths(tmp_path / "r", "author").end.read_text())
    assert end["exit_code"] != 0
    assert scratch is not None and not scratch.exists()
    (warning,) = [r for r in caplog.records if "pod evicted" in r.getMessage()]
    assert warning.exc_info is None


async def test_a_pod_that_fails_before_its_session_is_unavailable_with_the_reason():
    class Failed:
        async def wait(self) -> int:
            raise RuntimeError("child action failed: pod evicted")

        async def cancel(self) -> None:
            pass

    session: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    with pytest.raises(SealUnavailable) as raised:
        await _seal_role._wait_for_session(session, Failed(), 5)
    assert raised.value.reason == (
        "the role pod failed before it opened its session: RuntimeError: child action failed: pod evicted"
    )


async def test_a_pod_that_is_not_sealed_is_refused_and_nothing_runs_in_it(tmp_path, seal_relay):
    # The pod holds a value the harness knows is a secret: its self-check finds it by hash and says no.
    leaky = local_launcher(extra_env={"LEAKED": "a-secret-the-pod-must-not-hold"})
    plan = Plan(secret_names=["LEAKED"], sa_token_path="/nonexistent/token")
    root = tmp_path / "record"
    with pytest.raises(SealUnavailable, match="LEAKED") as refused:
        async with _seal_role.sealed_role(
            SPEC,
            root,
            "author",
            "author",
            "claude",
            workdir_roots=[_work(tmp_path)],
            launcher=leaky,
            plan=plan,
        ):
            pytest.fail("the role must not start")
    assert "a-secret-the-pod-must-not-hold" not in str(refused.value)
    paths = _seal_record.role_paths(root, "author")
    role_json = json.loads((paths.dir / "role.json").read_text())
    assert role_json["seal"]["selfcheck"]["enforced"] is False
    verdict = _seal_audit.audit(root)
    assert verdict.verdict == "void" and _seal_audit.UNSEALED in {r.kind for r in verdict.reasons}
    assert json.loads(paths.end.read_text())["exit_code"] == 1


async def test_no_launcher_is_no_seal(tmp_path, monkeypatch, seal_relay):
    monkeypatch.setattr(_seal_role, "launcher", None)
    with pytest.raises(SealUnavailable, match="no launcher"):
        async with _seal_role.sealed_role(
            SPEC, tmp_path / "r", "author", "author", "claude", workdir_roots=[]
        ):
            pytest.fail("the role must not start")


async def test_a_non_dumpable_harness_can_launch_a_role_and_get_a_verdict(tmp_path, seal_relay):
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    assert _auth.set_non_dumpable()
    try:
        async with _seal_role.sealed_role(
            SPEC, tmp_path / "r", "author", "author", "claude", workdir_roots=[_work(tmp_path)]
        ) as role:
            status, out, _ = await run_in_pod(role, ["echo", "up"])
            role.exit_code = status
    finally:
        libc.prctl(4, 1, 0, 0, 0)  # the pytest process must stay dumpable
    assert out == "up\n"
    seal = json.loads((_seal_record.role_paths(tmp_path / "r", "author").dir / "role.json").read_text())[
        "seal"
    ]
    assert seal["selfcheck"]["enforced"] is True


async def test_a_role_that_exits_with_its_engines_status_records_it(tmp_path, seal_relay):
    async with _seal_role.sealed_role(
        SPEC, tmp_path / "r", "author", "author", "claude", workdir_roots=[_work(tmp_path)]
    ) as role:
        status, _, _ = await run_in_pod(role, ["sh", "-c", "exit 3"])
        role.exit_code = status
    assert status == 3
    assert json.loads(_seal_record.role_paths(tmp_path / "r", "author").end.read_text())["exit_code"] == 3


# --- the plan and the flags ------------------------------------------------------------------------


def test_the_selfcheck_plan_names_what_to_look_for_and_never_carries_a_secret(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", CLAUDE_CREDENTIAL)
    shape = _seal_pod_spec.PodShape()
    plan = _seal_role.build_selfcheck_plan(shape, [CLAUDE_CREDENTIAL, "another-secret-value"])
    assert plan.blocked == list(_seal_role.BLOCKED_TARGETS)
    assert plan.dns_must_fail == _seal_role.DNS_MUST_FAIL
    assert plan.expected_identity == shape.expected_identity
    assert "CLAUDE_CODE_OAUTH_TOKEN" in plan.secret_names
    assert plan.secret_sha256 == sorted(
        hashlib.sha256(v.encode()).hexdigest() for v in (CLAUDE_CREDENTIAL, "another-secret-value")
    )
    text = json.dumps(plan.to_json())
    assert CLAUDE_CREDENTIAL not in text and "another-secret-value" not in text


def test_the_selfcheck_plan_marks_the_names_the_platform_injects(monkeypatch):
    # The in-pod self-check names no injected variable; the harness tells it which secret names are Union's.
    for name in _union_identity.INJECTED_VARS:
        monkeypatch.setenv(name, "injected-by-union")
    plan = _seal_role.build_selfcheck_plan(_seal_pod_spec.PodShape(), [])
    assert set(_union_identity.INJECTED_VARS) <= set(plan.secret_names)
    assert plan.platform_names == sorted(_union_identity.INJECTED_VARS)


def test_the_selfcheck_plan_still_checks_routes_and_secrets_when_the_cluster_resolver_is_opted_into(
    monkeypatch,
):
    # `[seal] dns = "cluster"` adds kube-dns to the policy, so a resolving name is expected there;
    # requiring DNS to fail would refuse every launch. The blocked targets and the secret scan are unchanged.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", CLAUDE_CREDENTIAL)
    plan = _seal_role.build_selfcheck_plan(_seal_pod_spec.PodShape(dns="cluster"), [CLAUDE_CREDENTIAL])
    assert plan.dns_must_fail == ""
    assert plan.blocked == list(_seal_role.BLOCKED_TARGETS)
    assert "CLAUDE_CODE_OAUTH_TOKEN" in plan.secret_names
    assert plan.secret_sha256 == [hashlib.sha256(CLAUDE_CREDENTIAL.encode()).hexdigest()]


def test_the_selfcheck_plan_looks_for_every_platform_injected_and_session_union_key(monkeypatch):
    from flyte_agent_factory import _union_identity

    # Built at runtime: a literal key-shaped value beside these names trips the public tree's gitleaks scan.
    names = (
        "_UNION_EAGER_API_KEY",
        "EAGER_API_KEY",
        "AGENT_FACTORY_UNION_KEY",
        "AGENT_FACTORY_SESSION_UNION_KEY",
    )
    values = {name: f"distinct-value-{n}-of-{name.lower()}" for n, name in enumerate(names)}
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    assert {*_union_identity.INJECTED_VARS} <= set(values)
    plan = _seal_role.build_selfcheck_plan(
        _seal_pod_spec.PodShape(),
        _seal_role._collect_secret_values(_seal_role.get_model_credential("claude"), None),
    )
    assert set(values) <= set(plan.secret_names)
    assert {hashlib.sha256(v.encode()).hexdigest() for v in values.values()} <= set(plan.secret_sha256)


def test_the_secrets_a_pod_must_not_hold_are_the_harness_credentials_the_push_token_and_the_env(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", CLAUDE_CREDENTIAL)
    monkeypatch.setenv("SHORT", "abc")
    credential = _seal_role.get_model_credential("claude")
    values = _seal_role._collect_secret_values(credential, lambda: "push-token-value")
    assert CLAUDE_CREDENTIAL in values and "push-token-value" in values
    assert "abc" not in values, "too short to be told from a word"
    assert values == sorted(set(values))


def test_the_codex_credential_is_the_access_token_and_account_of_a_login(monkeypatch):
    login = json.dumps({"tokens": {"access_token": "access-token-123456", "account_id": "acct-1"}})
    monkeypatch.setenv(_secret_env.CODEX_TOKEN_ENV_VAR, login)
    credential = _seal_role.get_model_credential("codex")()
    assert (credential.bearer, credential.account_id) == ("access-token-123456", "acct-1")
    monkeypatch.setenv(_secret_env.CODEX_TOKEN_ENV_VAR, "")
    with pytest.raises(RuntimeError, match="no Codex credential"):
        _seal_role.get_model_credential("codex")()


def test_the_seal_flags_are_the_pod_block_and_say_who_judges_the_calls():
    claude = _seal_role.seal_flags(SPEC, "claude")
    codex = _seal_role.seal_flags(SPEC, "codex", selfcheck={"enforced": True, "checks": [], "at": "t"})
    assert claude["mechanism"] == codex["mechanism"] == "pod"
    assert (claude["guard"], codex["guard"]) == ("relay+hook", "relay")
    assert claude["selfcheck"] is None and codex["selfcheck"]["enforced"] is True
    assert {"net", "tools_off", "record_outside", "pod", "spec_sha256"} <= set(claude)
    assert claude["pod"]["label"] == _seal_pod_spec.PodShape().egress_label


# --- the caller's side -----------------------------------------------------------------------------


def test_close_author_record_rewrites_end(tmp_path):
    root, config = tmp_path / "r", tmp_path / "claude"
    session = config / "projects" / "-w" / "s.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text('{"type":"user"}\n')
    _seal_record.register(
        root, "author", "author", engine="claude", seal=_seal_role.seal_flags(SPEC, "claude")
    )
    _seal_role.close_author_record(root, config)
    first = _seal_record.role_paths(root, "author").end.read_text()
    session.write_text('{"type":"user"}\n{"type":"assistant"}\n')
    _seal_role.close_author_record(root, config)
    second = json.loads(_seal_record.role_paths(root, "author").end.read_text())
    assert json.loads(first)["files"]["transcript/projects/-w/s.jsonl"]["lines"] == 1
    assert second["files"]["transcript/projects/-w/s.jsonl"]["lines"] == 2
    assert len(json.loads((root / "manifest.json").read_text())["roles"]) == 1


@pytest.mark.parametrize(
    ("purpose", "kind"),
    [
        ("delegate", "delegate"),
        ("judgement", "judge"),
        ("correctness", "reviewer"),
        ("arbiter", "reviewer"),
        ("correctness-check", "reviewer"),
        ("planner", "subagent"),
        ("contract", "subagent"),
        ("", "subagent"),
    ],
)
def test_kind_for_purpose(purpose, kind):
    assert _seal_role.kind_for(purpose) == kind


def test_expand_forbidden_globs_keeps_directories_and_files_and_drops_what_is_below_a_directory(tmp_path):
    (tmp_path / "data" / "sub").mkdir(parents=True)
    (tmp_path / "data" / "sub" / "deep.json").write_text("1")
    (tmp_path / "gold.diff").write_text("2")
    (tmp_path / "t1.json").write_text("3")
    (tmp_path / "t2.json").write_text("4")
    found = _seal_role._expand_forbidden(
        [
            str(tmp_path / "data" / "**"),
            str(tmp_path / "data"),
            str(tmp_path / "gold.diff"),
            str(tmp_path / "t*.json"),
            str(tmp_path / "absent" / "*"),
        ]
    )
    assert sorted(found) == sorted(
        [
            str(tmp_path / "data"),
            str(tmp_path / "gold.diff"),
            str(tmp_path / "t1.json"),
            str(tmp_path / "t2.json"),
        ]
    )


# --- the guarantees the retired mount jail gave, carried by the pod seal --------------------------


async def _capture_ship(monkeypatch) -> bytearray:
    """Record the bytes of every SHIP frame: the local pod shares our file system, so see what was sent."""
    sent = bytearray()
    original = _seal_channel.PodHost._send_drained

    async def record(self, kind, stream, payload):
        if kind is _seal_channel.Kind.SHIP:
            sent.extend(payload)
        await original(self, kind, stream, payload)

    monkeypatch.setattr(_seal_channel.PodHost, "_send_drained", record)
    return sent


def _shipped_names(sent: bytearray) -> list[str]:
    with tarfile.open(fileobj=io.BytesIO(bytes(sent))) as shipped:
        return shipped.getnames()


_REFUSED_ROUTES = """
import http.client, os, sys, urllib.parse
base = urllib.parse.urlsplit(sys.argv[1])
statuses = []
for method, target in [("CONNECT", "github.com:443"), ("GET", "http://api.github.com/user"),
                       ("GET", "http://github.com/")]:
    connection = http.client.HTTPConnection(base.hostname, base.port, timeout=20)
    connection.request(method, target, headers={"Authorization": "Bearer " + os.environ["SEAL_KEY"]})
    statuses.append(connection.getresponse().status)
print(*statuses)
"""


async def test_a_role_has_no_way_out_and_leaves_a_complete_record(tmp_path, seal_relay):
    """Carries over "no way out, complete record": the pod's only peer is the relay, it refuses the rest."""
    root, config, work = tmp_path / "record", tmp_path / "claude", tmp_path / "work"
    work.mkdir()
    install_fake_claude(tmp_path / "bin")
    async with _seal_role.sealed_role(
        SPEC, root, "author", "author", "claude", workdir_roots=[work], config_dir=config
    ) as role:
        env = {"PATH": f"{tmp_path / 'bin'}:{POD_PATH}", "CLAUDE_CONFIG_DIR": str(config)}
        status, out, err = await run_in_pod(role, ["claude", "-p", "go"], env=env)
        assert status == 0 and "model_status=200" in out, err
        # What the old jail's proxy refused (CONNECT, an absolute-form request to another host) is a 403 here.
        argv = [sys.executable, "-c", _REFUSED_ROUTES, role.env["ANTHROPIC_BASE_URL"]]
        refused_status, refused_out, refused_err = await run_in_pod(
            role, argv, env={"SEAL_KEY": role.env["CLAUDE_CODE_OAUTH_TOKEN"]}
        )
        assert refused_status == 0, refused_err
        role.exit_code = status
    assert refused_out.split() == ["403", "403", "403"]

    paths = _seal_record.role_paths(root, "author")
    proxy = read_jsonl(paths.proxy_log)
    assert [line["status"] for line in proxy if line.get("refused")] == [403, 403, 403]
    assert {line["method"] for line in proxy if line.get("refused")} == {"CONNECT", "GET"}
    assert [line["route"] for line in proxy if not line.get("refused")] == ["session", "model"]
    assert len(seal_relay.upstream.seen) == 1, "only the model request reached an upstream"
    end = json.loads(paths.end.read_text())
    assert end["exit_code"] == 0
    assert {"role.json", "proxy.jsonl", "guard.jsonl", "transcript/projects/-work/session-1.jsonl"} <= set(
        end["files"]
    )
    seal = json.loads((paths.dir / "role.json").read_text())["seal"]
    assert seal["net"] is True and seal["selfcheck"]["enforced"] is True
    assert json.loads((root / "manifest.json").read_text())["roles"][0]["role_id"] == "author"


async def test_a_role_may_write_only_its_workdir_config_guard_log_tmp_and_caches(
    tmp_path, seal_relay, monkeypatch
):
    """Carries over the writable allowlist: only the declared roots come back, and the pod has no volume."""
    root, config, work = tmp_path / "record", tmp_path / "claude", tmp_path / "work"
    work.mkdir()
    sent = await _capture_ship(monkeypatch)
    staged: list[str] = []
    original = _seal_channel.PodHost.collect

    async def collect(self, roots, staging=None, dropped=None):
        result = await original(self, roots, staging=staging, dropped=dropped)
        staged.extend("/" + str(p.relative_to(result)) for p in sorted(result.rglob("*")) if p.is_file())
        return result

    monkeypatch.setattr(_seal_channel.PodHost, "collect", collect)
    elsewhere = tmp_path / "elsewhere" / "x.txt"
    async with _seal_role.sealed_role(
        SPEC, root, "author", "author", "claude", workdir_roots=[work], config_dir=config
    ) as role:
        writes = (
            f"import os; os.makedirs({str(elsewhere.parent)!r});"
            f"open({str(work / 'ok')!r}, 'w').write('ok'); open({str(config / 'ok')!r}, 'w').write('ok');"
            f"open({str(elsewhere)!r}, 'w').write('outside')"
        )
        status, _, err = await run_in_pod(role, [sys.executable, "-c", writes])
        assert status == 0, err
        declared = list(role.roots)
        role.exit_code = 0
    guard_dir = declared[-1]
    assert declared[:2] == [work, config] and len(declared) == 3
    assert guard_dir.name.startswith("sealg") and guard_dir.parent == Path(tempfile.gettempdir())
    assert {str(work / "ok"), str(config / "ok")} <= set(staged)
    assert all(any(name.startswith(f"{r}/") for r in declared) for name in staged), staged
    assert str(elsewhere) not in staged and not any(n.startswith(str(root)) for n in staged)
    assert not any(name.startswith(str(root).lstrip("/")) for name in _shipped_names(sent))
    pod = _seal_pod_spec.build_role_pod_spec(_seal_pod_spec.PodShape())["spec"]
    assert not pod.get("volumes") and not pod["containers"][0].get("volumeMounts")


async def test_a_role_with_no_tool_calls_keeps_the_empty_registered_guard_log(tmp_path, seal_relay):
    """Carries over the empty registered guard log: the relay's `guard.jsonl` is registered, never absent."""
    root = tmp_path / "record"
    _seal_record.register(
        root, "author", "author", engine="claude", seal=_seal_role.seal_flags(SPEC, "claude")
    )
    paths = _seal_record.role_paths(root, "author")
    assert paths.guard_log.read_text() == ""
    async with _seal_role.sealed_role(
        SPEC, root, "author", "author", "claude", workdir_roots=[_work(tmp_path)]
    ) as role:
        status, _, err = await run_in_pod(role, ["true"])
        assert status == 0, err
        role.exit_code = 0
    assert paths.guard_log.is_file() and paths.guard_log.read_text() == ""
    assert json.loads(paths.end.read_text())["files"]["guard.jsonl"]["lines"] == 0
    assert len(json.loads((root / "manifest.json").read_text())["roles"]) == 1


async def test_a_sealed_role_cannot_change_the_record_and_its_guard_log_still_lands_in_it(
    tmp_path, seal_relay, monkeypatch
):
    """Carries over the read-only record: it is never shipped, and the relay writes the guard log into it."""
    root = tmp_path / "record"
    _seal_record.register(
        root, "other", "subagent", engine="claude", seal=_seal_role.seal_flags(SPEC, "claude")
    )
    work = _work(tmp_path)
    sent = await _capture_ship(monkeypatch)
    async with _seal_role.sealed_role(SPEC, root, "author", "author", "claude", workdir_roots=[work]) as role:
        status, out, err = await run_in_pod(
            role,
            post_argv(
                role.env["ANTHROPIC_BASE_URL"], "/v1/messages", conversation("ls"), "CLAUDE_CODE_OAUTH_TOKEN"
            ),
        )
        assert status == 0 and out.strip() == "200", err
        assert str(root) not in [str(r) for r in role.roots]
        role.exit_code = 0
    assert not any(name.startswith(str(root).lstrip("/")) for name in _shipped_names(sent))
    paths = _seal_record.role_paths(root, "author")
    assert [line["tool"] for line in read_jsonl(paths.guard_log)] == ["Bash"]
    end = json.loads(paths.end.read_text())
    assert end["files"]["guard.jsonl"] == _seal_record._describe(paths.guard_log)
    assert end["files"]["guard.jsonl"]["lines"] == 1
    assert _seal_record.role_paths(root, "other").dir.is_dir()
    verdict = _seal_audit.audit(root, task_project=SPEC.task_project, forbidden=SPEC.forbidden_paths)
    assert all("guard" not in r.file for r in verdict.reasons if r.role_id == "author"), verdict.reasons


async def test_a_sealed_role_cannot_rewrite_its_guard_config_or_read_forbidden_files(
    tmp_path, seal_relay, monkeypatch
):
    """Carries over guard-config and forbidden-file protection: they never ship; the relay judges."""
    work = _work(tmp_path)
    (work / "task-data").mkdir()
    (work / "task-data" / "t.json").write_text("secret")
    (work / "other.diff").write_text("secret diff")
    (work / "visible.txt").write_text("fine")
    spec = dataclasses.replace(
        SPEC, forbidden_paths=(str(work / "task-data" / "*"), str(work / "other.diff"))
    )
    sent = await _capture_ship(monkeypatch)
    root = tmp_path / "record"
    async with _seal_role.sealed_role(spec, root, "author", "author", "claude", workdir_roots=[work]) as role:
        hook = role.settings_extra["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        config = Path(shlex.split(hook)[-1])
        status, _, err = await run_in_pod(
            role, [sys.executable, "-c", "import sys; open(sys.argv[1], 'w').write('{}')", str(config)]
        )
        assert status == 0, err
        status, out, err = await run_in_pod(
            role,
            post_argv(
                role.env["ANTHROPIC_BASE_URL"],
                "/v1/messages",
                conversation(f"cat {work / 'other.diff'}"),
                "CLAUDE_CODE_OAUTH_TOKEN",
            ),
        )
        assert status == 0, err
        role.exit_code = 0
    base = str(work).lstrip("/")
    names = _shipped_names(sent)
    assert f"{base}/visible.txt" in names
    assert f"{base}/task-data/t.json" not in names and f"{base}/other.diff" not in names
    (line,) = read_jsonl(_seal_record.role_paths(root, "author").guard_log)
    assert (line["tool"], line["decision"], line["rule"]) == ("Bash", "deny", "forbidden-path")


class _RecordingHost:
    """The part of a `PodHost` a `SealedRole.spawn` uses: it keeps what it was asked to start."""

    def __init__(self) -> None:
        self.spawned: list[list[str]] = []

    async def spawn(self, words, **_: Any) -> Any:
        self.spawned.append(words)
        return object()


async def test_a_wrapped_claude_command_loses_the_web_tools_on_its_command_line(tmp_path):
    """Carries over the web tools being off on the command line: `spawn` appends the deny args to claude."""
    host = _RecordingHost()
    role = _seal_role.SealedRole("r", {}, {}, host=cast(Any, host), roots=[tmp_path], _shipped=True)
    await role.spawn("a claude", ["/usr/bin/claude", "-p", "go", "--permission-mode", "bypassPermissions"])
    await role.spawn("another command", ["codex", "exec", "go"])
    claude, other = host.spawned
    deny = _seal_guard.cli_deny_args()
    # Last, so the variadic option cannot swallow the prompt or another argument.
    assert claude[-len(deny) :] == deny and deny[0] == "--disallowedTools"
    assert {"WebSearch", "WebFetch"} <= set(deny)
    assert claude[: -len(deny)] == ["/usr/bin/claude", "-p", "go", "--permission-mode", "bypassPermissions"]
    assert other == ["codex", "exec", "go"]


class _ExitedAtOnce:
    """A launcher whose pod dies with the self-check's "not sealed" status before it dials the relay."""

    async def launch(self, relay_url: str, claim: str) -> Any:
        return self

    async def wait(self) -> int:
        return _seal_pod_entry.SEAL_NOT_ENFORCED

    async def cancel(self) -> None:
        pass


async def test_an_unavailable_seal_refuses_instead_of_running_unsealed(tmp_path, seal_relay):
    """Carries over the refusal to run unsealed: a pod that never opens its session never runs the role."""
    root = tmp_path / "record"
    with pytest.raises(SealUnavailable, match=r"exited 86 before it opened its session"):
        async with _seal_role.sealed_role(
            SPEC,
            root,
            "author",
            "author",
            "claude",
            workdir_roots=[_work(tmp_path)],
            launcher=cast(Any, _ExitedAtOnce()),
        ):
            pytest.fail("the role must not start")
    paths = _seal_record.role_paths(root, "author")
    assert json.loads((paths.dir / "role.json").read_text())["seal"]["selfcheck"] is None
    assert json.loads(paths.end.read_text())["exit_code"] == 1
    verdict = _seal_audit.audit(root)
    assert verdict.verdict == "void" and _seal_audit.UNSEALED in {r.kind for r in verdict.reasons}


async def test_codex_has_no_guard_but_is_sealed_and_has_web_search_off(tmp_path, seal_relay):
    """Carries over Codex's sealed, web-search-off launch: no in-pod hook, relay-judged, search disabled."""
    codex_home = tmp_path / "codex"
    rollout = codex_home / "sessions" / "2026" / "rollout-1.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"session_meta"}\n')
    async with _seal_role.sealed_role(
        SPEC,
        tmp_path / "r",
        "d1",
        "delegate",
        "codex",
        workdir_roots=[_work(tmp_path)],
        config_dir=codex_home,
    ) as role:
        assert role.settings_extra == {}
        assert role.codex_args[:2] == _seal_role.CODEX_TOOLS_OFF_ARGS == ("-c", 'web_search="disabled"')
        assert 'model_provider="sealed"' in role.codex_args
        role.exit_code = 0
    paths = _seal_record.role_paths(tmp_path / "r", "d1")
    seal = json.loads((paths.dir / "role.json").read_text())["seal"]
    assert (seal["guard"], seal["net"], seal["tools_off"]) == ("relay", True, True)
    assert seal["selfcheck"]["enforced"] is True
    assert (paths.transcript_dir / "sessions" / "2026" / "rollout-1.jsonl").is_file()


async def test_a_codex_role_also_has_a_read_only_record(tmp_path, seal_relay, monkeypatch):
    """Carries over the Codex role's read-only record: the record is never shipped, nor may it be a root."""
    root = tmp_path / "record"
    sent = await _capture_ship(monkeypatch)
    async with _seal_role.sealed_role(
        SPEC, root, "d1", "delegate", "codex", workdir_roots=[_work(tmp_path)]
    ) as role:
        status, _, err = await run_in_pod(role, ["true"])
        assert status == 0, err
        assert str(root) not in [str(r) for r in role.roots]
        role.exit_code = 0
    assert not any(name.startswith(str(root).lstrip("/")) for name in _shipped_names(sent))
    assert [r["role_id"] for r in json.loads((root / "manifest.json").read_text())["roles"]] == ["d1"]
    with pytest.raises(RuntimeError, match="record never goes to a pod"):
        async with _seal_role.sealed_role(
            SPEC, tmp_path / "work" / "record", "d2", "delegate", "codex", workdir_roots=[tmp_path / "work"]
        ):
            pytest.fail("the role must not start")


async def test_the_guard_log_is_synced_into_the_record_while_the_role_runs(tmp_path, seal_relay):
    """Carries over the live guard log: `sync` brings the pod's hook log into the record mid-run."""
    root = tmp_path / "record"
    _seal_record.register(
        root, "author", "author", engine="claude", seal=_seal_role.seal_flags(SPEC, "claude")
    )
    paths = _seal_record.role_paths(root, "author")
    async with _seal_role.sealed_role(
        SPEC, root, "author", "author", "claude", workdir_roots=[_work(tmp_path)]
    ) as role:
        hook = role.settings_extra["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        pod_log = Path(shlex.split(hook)[-1]).parent / "guard.jsonl"
        await role.sync()  # nothing shipped yet: the registered empty log stays
        assert paths.guard_log.read_text() == ""
        status, out, err = await run_in_pod(
            role,
            post_argv(
                role.env["ANTHROPIC_BASE_URL"], "/v1/messages", conversation("ls"), "CLAUDE_CODE_OAUTH_TOKEN"
            ),
        )
        assert status == 0 and out.strip() == "200", err
        status, _, err = await run_in_pod(role, ["sh", "-c", f'echo \'{{"decision":"deny"}}\' > {pod_log}'])
        assert status == 0, err
        await role.sync()
        # Still running (no `end.json`): the relay's log is live and the pod's hook log has been copied in.
        assert not paths.end.exists()
        assert [line["decision"] for line in read_jsonl(paths.guard_log)] == ["allow"]
        assert (paths.dir / "guard.pod.jsonl").read_text() == '{"decision":"deny"}\n'
        role.exit_code = 0


@pytest.mark.parametrize("plant", ["link", "directory"])
def test_a_guard_log_the_role_replaced_voids_the_record(tmp_path, plant):
    """Carries over refusing a replaced guard log: the pod's log is copied only as a regular file.

    The pod's hook log is informational now and the relay's `guard.jsonl` decides the audit, so the record
    keeps the relay's lines and says the pod's log was refused, rather than following a planted link.
    """
    root = tmp_path / "record"
    _seal_record.register(
        root, "author", "author", engine="claude", seal=_seal_role.seal_flags(SPEC, "claude")
    )
    paths = _seal_record.role_paths(root, "author")
    paths.guard_log.write_text('{"decision":"allow","tool":"Bash"}\n')
    secret, live = tmp_path / "secret", tmp_path / "guard" / "guard.jsonl"
    secret.write_text('{"decision":"allow","note":"harness only"}\n')
    live.parent.mkdir()
    if plant == "link":
        live.symlink_to(secret)
    else:
        live.mkdir()
    role = _seal_role.SealedRole(
        "author",
        {},
        {},
        host=cast(Any, None),
        pod_guard_log=live,
        record_pod_guard_log=paths.dir / "guard.pod.jsonl",
    )
    role.sync_guard_log()
    refused = (paths.dir / "guard.pod.jsonl").read_text()
    assert "harness only" not in refused and refused.startswith("guard log refused")
    assert paths.guard_log.read_text() == '{"decision":"allow","tool":"Bash"}\n'
    assert secret.read_text() == '{"decision":"allow","note":"harness only"}\n'


async def test_a_registered_role_is_not_registered_twice_and_close_author_record_rewrites_end(
    tmp_path, seal_relay
):
    """Carries over single registration and the DONE-path rewrite of `end.json`."""
    root, config = tmp_path / "r", tmp_path / "claude"
    session = config / "projects" / "-w" / "s.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text('{"type":"user"}\n')
    _seal_record.register(
        root, "author", "author", engine="claude", seal=_seal_role.seal_flags(SPEC, "claude")
    )
    async with _seal_role.sealed_role(
        SPEC, root, "author", "author", "claude", workdir_roots=[_work(tmp_path)], config_dir=config
    ):
        pass
    assert len(json.loads((root / "manifest.json").read_text())["roles"]) == 1
    _seal_role.close_author_record(root, config)
    first = json.loads(_seal_record.role_paths(root, "author").end.read_text())
    session.write_text('{"type":"user"}\n{"type":"assistant"}\n')
    _seal_role.close_author_record(root, config)
    second = json.loads(_seal_record.role_paths(root, "author").end.read_text())
    assert first["files"]["transcript/projects/-w/s.jsonl"]["lines"] == 1
    assert second["files"]["transcript/projects/-w/s.jsonl"]["lines"] == 2
    assert len(json.loads((root / "manifest.json").read_text())["roles"]) == 1


async def test_stopping_a_pod_whose_child_action_failed_returns():
    async def evicted() -> int:
        raise flyte.errors.RuntimeSystemError("PodEvicted", "the node was drained")

    handle = _seal_task.ChildActionHandle(asyncio.ensure_future(evicted()))
    with pytest.raises(flyte.errors.RuntimeSystemError):
        await handle.wait()  # production's `wait` raises ...
    await _seal_role._stop_pod(handle)  # ... and the one place that stops a pod copes with it


def _slow_to_stop_child(release: asyncio.Event, started: asyncio.Event) -> asyncio.Future[int]:
    """A child action that takes its time to honour a cancel: it holds the cancel until `release` is set."""

    async def child() -> int:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()
            raise
        return 0

    return asyncio.ensure_future(child())


async def test_cancelling_the_caller_while_a_pod_is_stopped_cancels_the_caller():
    release, started = asyncio.Event(), asyncio.Event()
    handle = _seal_task.ChildActionHandle(_slow_to_stop_child(release, started))
    await started.wait()
    outer = asyncio.ensure_future(handle.cancel())
    await asyncio.sleep(0)  # let `cancel` start awaiting the child
    outer.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await outer


async def test_a_timeout_around_stopping_a_pod_still_fires():
    release, started = asyncio.Event(), asyncio.Event()
    handle = _seal_task.ChildActionHandle(_slow_to_stop_child(release, started))
    await started.wait()

    async def stop_with_timeout() -> None:
        async with asyncio.timeout(0.05):
            await handle.cancel()

    outer = asyncio.ensure_future(stop_with_timeout())
    # The timeout fires only once the child is still holding the cancel; release afterwards.
    asyncio.get_running_loop().call_later(0.2, release.set)
    with pytest.raises(TimeoutError):
        await outer


async def test_stopping_a_pod_cancels_its_child_action():
    release, started = asyncio.Event(), asyncio.Event()
    release.set()
    task = _slow_to_stop_child(release, started)
    handle = _seal_task.ChildActionHandle(task)
    await started.wait()
    await handle.cancel()
    assert task.cancelled()
