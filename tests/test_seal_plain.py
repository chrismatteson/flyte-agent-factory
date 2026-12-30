"""`sealed_plain`: the baseline arm runs one bare engine session, sealed, with the same record as any role."""

import asyncio
import json
import os
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import flyte.errors
import flyte.report
import pytest
from flyte.io import Dir

from flyte_agent_factory import (
    _delegation,
    _seal_audit,
    _seal_guard,
    _seal_plain,
    _seal_record,
    _seal_role,
    _seal_snapshot,
    _unprivileged,
    agent,
)
from tests._seal_fakes import (
    CLAUDE_CREDENTIAL,
    CODEX_CREDENTIAL,
    SPEC,
    assert_the_pods_env,
    install_fake_claude,
    install_fake_codex,
    pod_run,
    read_jsonl,
)


def _git(path: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True, env=env
    ).stdout


@pytest.fixture
def plain_env(tmp_path, monkeypatch, seal_relay):
    """The plain arm on `seal_relay`'s pod mechanism, with a fake task snapshot and fake engines on PATH."""
    seen = SimpleNamespace(snapshots=[], base="", relay=None)

    def snapshot(url, base_sha, dest):
        dest.mkdir(parents=True)
        _git(dest, "init", "-q")
        (dest / "a.txt").write_text("original\n")
        _git(dest, "add", "-A")
        _git(dest, "commit", "-qm", "base")
        seen.base = _git(dest, "rev-parse", "HEAD").strip()
        seen.snapshots.append((url, base_sha, dest))
        return dest

    async def from_local(path):
        return SimpleNamespace(path=path)

    async def report(text, **kwargs):
        return None

    monkeypatch.setattr(_seal_snapshot, "snapshot_task_repo", snapshot)
    # The fake snapshot's commit cannot have the fake spec's sha: diff against its HEAD, which is its base.
    real_diff = _delegation.work_diff
    monkeypatch.setattr(_delegation, "work_diff", lambda repo, base: real_diff(repo, "HEAD"))
    monkeypatch.setattr(Dir, "from_local", from_local)
    monkeypatch.setattr(flyte.report.log, "aio", report)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", CLAUDE_CREDENTIAL)
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", CODEX_CREDENTIAL)
    install_fake_claude(tmp_path / "real")
    install_fake_codex(tmp_path / "real")
    monkeypatch.setenv("PATH", f"{tmp_path / 'real'}:{os.environ['PATH']}")
    seen.relay = seal_relay
    monkeypatch.setattr(Path, "home", lambda: tmp_path)  # a Codex home is made below $HOME
    # The arm's scratch (`plain-*`) outlives `run` in its own container; here it goes with `tmp_path`.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return seen


def _install_editing_claude(tmp_path):
    """A `claude` that edits the task repo, then behaves as the fake one."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "claude"
    wrapper.write_text(
        f'#!/bin/sh\necho "changed by the model" >> repo/a.txt\nexec {tmp_path / "real" / "claude"} "$@"\n'
    )
    wrapper.chmod(0o755)
    return bin_dir


def _install_script(tmp_path, name, body):
    path = tmp_path / "scripts" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path.parent


async def test_the_plain_arm_runs_sealed_and_returns_the_work_and_the_record(
    tmp_path, monkeypatch, plain_env
):
    bin_dir = _install_editing_claude(tmp_path)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    text, output = await agent.sealed_plain.func(
        brief="fix the bug", seal=SPEC.to_json(), model="m", max_turns=5
    )

    assert "finished: asked the model" in text
    (seen,) = plain_env.relay.upstream.seen
    assert seen["headers"]["authorization"] == f"Bearer {CLAUDE_CREDENTIAL}"
    work = Path(output.path)
    # What the harness reads: the task repo, its patch, and nothing of the factory's.
    assert (work / "repo" / "a.txt").read_text() == "original\nchanged by the model\n"
    assert "+changed by the model" in (work / "model.patch").read_text()
    assert not (work / "CLAUDE.md").exists() and not (work / ".claude-flyte").exists()
    (role_dir,) = (work / _seal_record.BUNDLE_DIR / "roles").iterdir()
    assert role_dir.name.startswith("plain-")
    paths = _seal_record.role_paths(work / _seal_record.BUNDLE_DIR, role_dir.name)
    end = json.loads(paths.end.read_text())
    assert end["exit_code"] == 0
    assert {"role.json", "proxy.jsonl", "guard.jsonl", "transcript/projects/-work/session-1.jsonl"} <= set(
        end["files"]
    )
    assert [(line["route"], line["status"]) for line in read_jsonl(paths.proxy_log)] == [
        ("session", 200),
        ("model", 200),
    ]
    role = json.loads((paths.dir / "role.json").read_text())
    assert role["seal"]["tools_off"] is True and role["seal"]["selfcheck"]["enforced"] is True
    # The returned record is a whole record root: the audit reads it as it comes back (the harness's case).
    assert _seal_audit.audit(work / _seal_record.BUNDLE_DIR).verdict == "clean"
    # And it merges like any other, so the same audit reads it in a larger record.
    assert _seal_record.merge(work, tmp_path / "merged") == [role_dir.name]
    assert _seal_audit.audit(tmp_path / "merged").verdict == "clean"


async def test_the_brief_is_the_prompt_and_nothing_else_is_given(tmp_path, monkeypatch, plain_env):
    text, output = await agent.sealed_plain.func(
        brief="fix the bug", seal=SPEC.to_json(), model="m", max_turns=5
    )
    argv = pod_run(tmp_path, "fake-claude.json")["argv"]
    assert argv[:2] == ["-p", "fix the bug"]
    assert argv[argv.index("--max-turns") + 1] == "5" and argv[argv.index("--model") + 1] == "m"
    assert "--agent" not in argv
    deny = _seal_guard.cli_deny_args()
    assert argv[-len(deny) :] == deny, "the web tools are off on the command line"
    assert "finished" in text


async def test_a_plain_run_that_fails_raises(tmp_path, monkeypatch, plain_env):
    bin_dir = _install_script(tmp_path, "claude", "echo boom >&2; exit 2")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    with pytest.raises(RuntimeError, match="exited 2"):
        await agent.sealed_plain.func(brief="b", seal=SPEC.to_json())


@pytest.mark.parametrize("engine", ["claude", "codex"])
async def test_a_plain_run_that_hangs_is_killed_after_its_timeout(tmp_path, monkeypatch, plain_env, engine):
    bin_dir = _install_script(tmp_path, engine, "exec sleep 60")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    with pytest.raises(RuntimeError, match=f"plain {engine} exceeded 0.1s"):
        await asyncio.wait_for(_seal_plain.run("b", SPEC.to_json(), engine, timeout_s=0.1), timeout=60)
    (role_dir,) = (tmp_path / "plain-").parent.glob("plain-*/seal-record/roles/*")
    assert json.loads((role_dir / "end.json").read_text())["exit_code"] != 0


async def test_the_plain_arm_refuses_to_run_unsealed():
    with pytest.raises(RuntimeError, match="needs a seal spec"):
        await agent.sealed_plain.func(brief="b", seal="")


@pytest.mark.parametrize("task_dir", ["../x", "/abs", ""])
async def test_the_plain_arm_refuses_a_task_dir_outside_the_work_dir(task_dir):
    with pytest.raises(ValueError, match="task_dir"):
        seal = json.dumps({**json.loads(SPEC.to_json()), "task_dir": task_dir})
        await agent.sealed_plain.func(brief="b", seal=seal)


async def test_a_plain_codex_run_is_sealed_with_web_search_off_and_no_login(tmp_path, monkeypatch, plain_env):
    text, output = await agent.sealed_plain.func(brief="fix it", seal=SPEC.to_json(), engine="codex")
    ran = pod_run(tmp_path, "fake-codex.json")
    argv = ran["argv"]
    assert text == "codex answer"
    assert all(flag in argv for flag in _seal_role.CODEX_TOOLS_OFF_ARGS)
    assert 'model_provider="sealed"' in argv
    assert argv[-2:] == ["--", "fix it"]
    assert_the_pods_env(ran["env"], plain_env.relay.relay_url)
    (seen,) = plain_env.relay.upstream.seen
    assert seen["headers"]["authorization"] == f"Bearer {CODEX_CREDENTIAL}"
    (role_dir,) = (Path(output.path) / _seal_record.BUNDLE_DIR / "roles").iterdir()
    role = json.loads((role_dir / "role.json").read_text())
    assert role["engine"] == "codex" and role["seal"]["guard"] == "relay"
    assert not list(tmp_path.rglob("auth.json")), "a sealed Codex home holds no login"


async def test_a_plain_codex_run_is_sealed_with_web_search_off(tmp_path, monkeypatch, plain_env):
    """Carries over the sealed plain Codex run: search off on its command line, the relay its only route."""
    text, output = await agent.sealed_plain.func(brief="fix it", seal=SPEC.to_json(), engine="codex")
    assert text == "codex answer"
    argv = pod_run(tmp_path, "fake-codex.json")["argv"]
    assert argv[argv.index('web_search="disabled"') - 1] == "-c"
    assert any(f'base_url="{plain_env.relay.relay_url}/codex"' in word for word in argv)
    assert len(plain_env.relay.upstream.seen) == 1, "the model request is the only thing that left"
    (role_dir,) = (Path(output.path) / _seal_record.BUNDLE_DIR / "roles").iterdir()
    seal = json.loads((role_dir / "role.json").read_text())["seal"]
    assert (seal["net"], seal["tools_off"], seal["guard"]) == (True, True, "relay")
    assert seal["selfcheck"]["enforced"] is True


# --- sealed and never root ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("engine", "what", "fake"),
    [
        ("claude", "the plain arm's Claude Code", "fake-claude.json"),
        ("codex", "the plain arm's Codex", "fake-codex.json"),
    ],
)
async def test_the_plain_arm_is_spawned_through_the_pod_with_its_env_and_no_fd(
    tmp_path, monkeypatch, plain_env, engine, what, fake
):
    starts: list[SimpleNamespace] = []
    unsealed: list[str] = []
    real_spawn, real_unsealed = _seal_role.SealedRole.spawn, _unprivileged.spawn

    async def record(self, what, *argv, **kwargs):
        starts.append(SimpleNamespace(what=what, argv=list(argv), kwargs=kwargs, role=self))
        return await real_spawn(self, what, *argv, **kwargs)

    async def record_unsealed(what, *argv, **kwargs):
        unsealed.append(what)
        return await real_unsealed(what, *argv, **kwargs)

    monkeypatch.setattr(_seal_role.SealedRole, "spawn", record)
    monkeypatch.setattr(_unprivileged, "spawn", record_unsealed)
    await agent.sealed_plain.func(brief="b", seal=SPEC.to_json(), engine=engine)
    [start] = [s for s in starts if s.what == what]  # a codex run also reads its answer file in the pod
    assert unsealed == []
    assert not start.kwargs.get("pass_fds"), "the key is the token: no descriptor"
    assert start.role.env.items() <= start.kwargs["env"].items()
    assert_the_pods_env(pod_run(tmp_path, fake)["env"], plain_env.relay.relay_url)


async def test_a_root_plain_arm_is_refused_once_before_anything_starts(monkeypatch):
    async def run(*args, **kwargs):
        raise AssertionError("the plain arm started")

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(_seal_plain, "run", run)
    with pytest.raises(flyte.errors.NonRecoverableError, match="Refusing to start the plain arm as root"):
        await agent.sealed_plain.func(brief="b", seal=SPEC.to_json())


@pytest.mark.parametrize(
    ("engine", "what", "fake"),
    [
        ("claude", "the plain arm's Claude Code", "fake-claude.json"),
        ("codex", "the plain arm's Codex", "fake-codex.json"),
    ],
)
async def test_the_plain_arm_is_spawned_unprivileged_with_the_jails_argv_and_env(
    tmp_path, monkeypatch, plain_env, engine, what, fake
):
    """Carries over "unprivileged, jail argv and env": a non-root pod process started only by the role."""
    starts: list[SimpleNamespace] = []
    unsealed: list[str] = []
    real_spawn, real_unsealed = _seal_role.SealedRole.spawn, _unprivileged.spawn

    async def record(self, what, *argv, **kwargs):
        starts.append(SimpleNamespace(what=what, kwargs=kwargs, role=self))
        return await real_spawn(self, what, *argv, **kwargs)

    async def record_unsealed(what, *argv, **kwargs):
        unsealed.append(what)
        return await real_unsealed(what, *argv, **kwargs)

    monkeypatch.setattr(_seal_role.SealedRole, "spawn", record)
    monkeypatch.setattr(_unprivileged, "spawn", record_unsealed)
    await agent.sealed_plain.func(brief="b", seal=SPEC.to_json(), engine=engine)
    ran = pod_run(tmp_path, fake)
    assert ran["uid"] == os.getuid() != 0
    if engine == "claude":
        assert ran["argv"][-len(_seal_guard.cli_deny_args()) :] == _seal_guard.cli_deny_args()
    else:
        assert 'web_search="disabled"' in ran["argv"]
    assert_the_pods_env(ran["env"], plain_env.relay.relay_url)
    [start] = [s for s in starts if s.what == what]
    assert unsealed == [] and not start.kwargs.get("pass_fds")
    assert start.role.env.items() <= start.kwargs["env"].items()
