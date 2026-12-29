"""Sealed sub-agents: `_call_sealed` registers and merges, `subagent` and `sealed_plain` run sealed.

The Flyte task boundary is the outer edge: `subagent_task` is faked where the call is made, and
`agent.subagent.func` is run directly, with a fake `claude` on PATH, where the engine is started.
"""

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import flyte
import flyte.errors
import flyte.report
import pytest
from flyte.io import Dir

from flyte_agent_factory import (
    _auth,
    _reviewer,
    _seal_audit,
    _seal_guard,
    _seal_record,
    _seal_role,
    _seal_subagent,
    _secret_env,
    _session_config,
    _session_setup,
    _subagent_run,
    _unprivileged,
    agent,
)
from flyte_agent_factory._seal_selfcheck import Plan, SealUnavailable
from tests._results import pin_slot
from tests._seal_fakes import (
    CLAUDE_CREDENTIAL,
    CODEX_CREDENTIAL,
    SPEC,
    assert_the_pods_env,
    install_fake_claude,
    install_fake_codex,
    local_launcher,
    pod_run,
    read_jsonl,
)


@pytest.fixture
def record_root(tmp_path, monkeypatch):
    monkeypatch.setattr(_session_config, "SEAL_RECORD", tmp_path / "record")
    return tmp_path / "record"


@pytest.fixture
def sealed_process(record_root, monkeypatch):
    monkeypatch.setattr(_session_config, "_seal", SPEC)
    return record_root


class FakeFile:
    def __init__(self, path: Path, source: Path) -> None:
        self.path, self._source = path, source

    async def download(self, dest: str) -> None:
        shutil.copy2(self._source, dest)


class FakeDir:
    """A returned `Dir` backed by a local directory."""

    def __init__(self, root: Path) -> None:
        self._root = root

    async def walk(self, recursive: bool = False):
        for path in sorted(self._root.rglob("*")):
            if path.is_file():
                yield FakeFile(Path("s3://bucket/out") / path.relative_to(self._root), path)


def _finished_bundle(tmp_path: Path, role_id: str) -> FakeDir:
    """A sub-agent's returned workspace: some work, and the bundle of one finished role."""
    out, root = tmp_path / "returned", tmp_path / "subagent-record"
    out.mkdir()
    (out / "work.txt").write_text("work")
    _seal_record.register(
        root, role_id, "reviewer", engine="claude", seal=_seal_role.seal_flags(SPEC, "claude")
    )
    _seal_record.finish(root, role_id, 0)
    _seal_record.bundle(root, role_id, out)
    return FakeDir(out)


def _fake_task(monkeypatch, behave):
    calls = []

    class Task:
        def override(self, **kwargs):
            return self

        async def aio(self, **kwargs):
            calls.append(kwargs)
            return await behave(kwargs)

    monkeypatch.setattr(_reviewer, "subagent_task", Task())
    return calls


async def test_a_sealed_call_registers_first_passes_the_seal_and_merges_the_record(
    sealed_process, tmp_path, monkeypatch
):
    seen: dict[str, Any] = {}

    async def behave(kwargs):
        # Registered before the call is made, and without a dir: nothing has come back yet.
        role_id = kwargs["seal_role"]
        seen["registered"] = [
            r["role_id"] for r in json.loads((sealed_process / "manifest.json").read_text())["roles"]
        ]
        seen["dir_before"] = _seal_record.role_paths(sealed_process, role_id).dir.exists()
        return "verdict", _finished_bundle(tmp_path, role_id)

    calls = _fake_task(monkeypatch, behave)
    text, _ = await _reviewer._call_sealed("correctness", "claude", brief="b")

    assert text == "verdict"
    (kwargs,) = calls
    assert kwargs["seal"] == SPEC.to_json() and kwargs["routed"] is True and kwargs["engine"] == "claude"
    assert seen["registered"] == [kwargs["seal_role"]] and seen["dir_before"] is False
    assert kwargs["seal_role"].startswith("reviewer-")
    paths = _seal_record.role_paths(sealed_process, kwargs["seal_role"])
    assert paths.end.is_file(), "the returned record was merged"
    assert not (sealed_process / "work.txt").exists(), "only the record is taken from the result"


@pytest.mark.parametrize(
    ("purpose", "kind"),
    [("delegate", "delegate"), ("judgement", "judge"), ("correctness", "reviewer"), ("planner", "subagent")],
)
async def test_the_record_kind_follows_the_purpose(sealed_process, tmp_path, monkeypatch, purpose, kind):
    async def behave(kwargs):
        return "x", _finished_bundle(tmp_path, kwargs["seal_role"])

    calls = _fake_task(monkeypatch, behave)
    await _reviewer._call_sealed(purpose, "codex", brief="b")
    assert calls[0]["seal_role"].startswith(f"{kind}-")
    roles = json.loads((sealed_process / "manifest.json").read_text())["roles"]
    assert [r["kind"] for r in roles] == [kind]


async def test_a_failing_call_leaves_the_role_registered_without_a_dir(sealed_process, monkeypatch):
    async def behave(kwargs):
        raise RuntimeError("the action was lost")

    calls = _fake_task(monkeypatch, behave)
    with pytest.raises(RuntimeError, match="lost"):
        await _reviewer._call_sealed("correctness", "claude", brief="b")
    role_id = calls[0]["seal_role"]
    manifest = json.loads((sealed_process / "manifest.json").read_text())
    assert [r["role_id"] for r in manifest["roles"]] == [role_id]
    assert not _seal_record.role_paths(sealed_process, role_id).dir.exists()
    verdict = _seal_audit.audit(sealed_process)
    assert verdict.verdict == "void"
    assert [(f.kind, f.role_id) for f in verdict.reasons] == [("incomplete", role_id)]


async def test_an_unsealed_project_calls_exactly_as_before(record_root, monkeypatch):
    async def behave(kwargs):
        return "x", None

    calls = _fake_task(monkeypatch, behave)
    await _reviewer._call_sealed("correctness", "claude", brief="b")
    assert calls == [{"engine": "claude", "routed": True, "brief": "b"}]
    assert not record_root.exists()


def test_an_unsealed_sub_agent_call_from_a_sealed_project_is_refused(sealed_process):
    with pytest.raises(RuntimeError, match="unsealed sub-agent"):
        _seal_subagent.check_call("")
    assert _seal_subagent.check_call(SPEC.to_json()) == SPEC


def test_an_unsealed_process_may_make_an_unsealed_call(monkeypatch):
    monkeypatch.setattr(_session_config, "_seal", None)
    assert _seal_subagent.check_call("") is None


async def test_the_subagent_task_refuses_before_starting_anything(sealed_process):
    with pytest.raises(RuntimeError, match="unsealed sub-agent"):
        await agent.subagent.func(brief="b", engine="claude", routed=True)


async def test_the_reattach_path_merges_the_workers_record(sealed_process, tmp_path, monkeypatch):
    """A worker collected after a restart was never merged by `_call_sealed`; the reattach does it."""
    bundle = _finished_bundle(tmp_path, "delegate-1")
    await _reviewer.merge_record(cast(Dir, bundle), sealed_process)
    assert _seal_record.role_paths(sealed_process, "delegate-1").end.is_file()
    await _reviewer.merge_record(
        cast(Dir, bundle), sealed_process
    )  # again: the same record is not a conflict


# --- the engine, run sealed, with a fake `claude` ------------------------------------------------------


@pytest.fixture
def engine_env(tmp_path, monkeypatch, seal_relay):
    """The fake engines on PATH (a local pod finds them there) and the pod mechanism of `seal_relay`."""
    install_fake_claude(tmp_path / "bin")
    install_fake_codex(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", CLAUDE_CREDENTIAL)
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", CODEX_CREDENTIAL)

    uploaded: list[Path] = []

    async def from_local(path):
        # As object storage takes it: a sub-agent result stages its tar in a temporary directory, which
        # goes away once the upload returns, so the bytes are copied here the way a real upload keeps them.
        kept = tmp_path / f"uploaded-{len(uploaded)}"
        uploaded.append(kept)
        shutil.copytree(path, kept, symlinks=True)
        return SimpleNamespace(path=str(kept))

    async def report(text, **kwargs):
        return None

    # The sub-agent's scratch, so a test can find the jail's config dir without reaching through the
    # result: `output.path` is a remote URI in production, and its `.parent` means nothing there.
    pin_slot(monkeypatch, tmp_path / "slot")

    monkeypatch.setattr(_session_setup, "_install_bridge_commands", lambda: None)
    monkeypatch.setattr(_session_setup, "_exclude_harness", lambda work: None)
    monkeypatch.setattr(_session_setup, "_seed_team", lambda work: {"dev"})
    monkeypatch.setattr(_session_setup, "_export_runtime_env", lambda: dict(os.environ))
    monkeypatch.setattr(Dir, "from_local", from_local)
    monkeypatch.setattr(flyte.report.log, "aio", report)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return seal_relay


def _check_sealed_result(output, role_id, engine_env, *, model=True):
    """The returned record is complete; the relay saw a session and (but for a Codex answer) the model."""
    record = Path(output.path) / _seal_record.BUNDLE_DIR
    paths = _seal_record.role_paths(record, role_id)
    end = json.loads(paths.end.read_text())
    assert end["exit_code"] == 0
    assert {"role.json", "proxy.jsonl", "guard.jsonl"} <= set(end["files"])
    routes = [(line["route"], line["status"]) for line in read_jsonl(paths.proxy_log)]
    assert routes == [("session", 200), ("model", 200)] if model else routes == [("session", 200)]
    assert not any(line["method"] == "CONNECT" for line in read_jsonl(paths.proxy_log))
    seal = json.loads((paths.dir / "role.json").read_text())["seal"]
    assert seal["mechanism"] == "pod" and seal["selfcheck"]["enforced"] is True
    return record


async def test_a_sealed_subagent_runs_inside_the_seal_and_returns_its_record(
    sealed_process, engine_env, monkeypatch, tmp_path
):
    role_id = _seal_role.register_subagent(SPEC, sealed_process, "reviewer", "claude")
    summary, output = await agent.subagent.func(
        brief="b",
        engine="claude",
        routed=True,
        answer_only=True,
        seal=SPEC.to_json(),
        seal_role=role_id,
    )
    assert "finished: asked the model" in summary
    (seen,) = engine_env.upstream.seen
    assert seen["headers"]["authorization"] == f"Bearer {CLAUDE_CREDENTIAL}", (
        "the relay swapped the credential in"
    )
    record = _check_sealed_result(output, role_id, engine_env)
    assert (
        "transcript/projects/-work/session-1.jsonl"
        in json.loads(_seal_record.role_paths(record, role_id).end.read_text())["files"]
    )
    # The caller merges it into its own root, replacing the registered placeholder.
    assert _seal_record.merge(Path(output.path), sealed_process) == [role_id]
    assert (_seal_record.role_paths(sealed_process, role_id).end).is_file()
    assert (record / "roles" / role_id / "role.json").is_file()
    assert _seal_audit.audit(sealed_process).verdict == "clean"


async def test_the_guard_settings_keep_the_harness_deny_rules(sealed_process, engine_env, tmp_path):
    role_id = _seal_role.register_subagent(SPEC, sealed_process, "reviewer", "claude")
    _, output = await agent.subagent.func(
        brief="b", engine="claude", routed=True, seal=SPEC.to_json(), seal_role=role_id
    )
    assert output.path  # the result was uploaded; the role's config dir is not part of it
    settings = next((tmp_path / "slot").glob("claude/settings.json"))
    deny = json.loads(settings.read_text())["permissions"]["deny"]
    assert "Bash(flyte run:*)" in deny and "WebSearch" in deny
    assert json.loads(settings.read_text())["hooks"]["PreToolUse"]


async def test_a_sealed_subagent_that_fails_raises_and_merges_nothing(sealed_process, engine_env, tmp_path):
    (tmp_path / "bin" / "claude").write_text("#!/bin/sh\necho boom >&2\nexit 3\n")
    role_id = _seal_role.register_subagent(SPEC, sealed_process, "reviewer", "claude")
    with pytest.raises(RuntimeError, match="exited 3"):
        await agent.subagent.func(
            brief="b", engine="claude", routed=True, seal=SPEC.to_json(), seal_role=role_id
        )
    assert not _seal_record.role_paths(sealed_process, role_id).dir.exists()


async def test_a_sealed_subagent_whose_pod_is_not_sealed_refuses_to_run(
    sealed_process, engine_env, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        _seal_role, "launcher", local_launcher(extra_env={"LEAKED": "a-secret-the-pod-holds"})
    )
    plan = Plan(secret_names=["LEAKED"], sa_token_path="/nonexistent/token")
    monkeypatch.setattr(_seal_role, "build_selfcheck_plan", lambda shape, secret_values: plan)
    role_id = _seal_role.register_subagent(SPEC, sealed_process, "reviewer", "claude")
    with pytest.raises(SealUnavailable, match="LEAKED"):
        await agent.subagent.func(
            brief="b", engine="claude", routed=True, seal=SPEC.to_json(), seal_role=role_id
        )
    assert engine_env.upstream.seen == [], "no engine ran"


async def test_an_attempt_that_ends_without_a_result_is_finished_as_failed(tmp_path, seal_relay, monkeypatch):
    monkeypatch.setenv(_secret_env.CODEX_TOKEN_ENV_VAR, CODEX_CREDENTIAL)
    work = tmp_path / "w"
    work.mkdir()
    sealed = _seal_subagent.SubagentSeal(SPEC, "reviewer-1", tmp_path, work)
    await sealed.open("claude", sealed.config_dir("claude"))
    await sealed.open("codex", sealed.config_dir("codex"))  # the engine moved: the first attempt failed
    await sealed.close(failed=True)
    record = tmp_path / "seal-record"
    exits = {
        role: json.loads(_seal_record.role_paths(record, role).end.read_text())["exit_code"]
        for role in ("reviewer-1", "reviewer-1-a1")
    }
    assert exits == {"reviewer-1": 1, "reviewer-1-a1": 1}


async def test_a_sealed_codex_subagent_has_the_relay_as_its_provider_and_web_search_off(
    sealed_process, engine_env, tmp_path, monkeypatch
):
    async def home(base, sealed=False):
        path = tmp_path / "codex-home"
        path.mkdir(exist_ok=True)
        assert sealed, "a sealed sub-agent's home holds no login"
        return path

    monkeypatch.setattr(_subagent_run, "_codex_home", home)
    role_id = _seal_role.register_subagent(SPEC, sealed_process, "delegate", "codex")
    summary, output = await agent.subagent.func(
        brief="b", engine="codex", routed=True, answer_only=True, seal=SPEC.to_json(), seal_role=role_id
    )
    assert "codex answer" in summary
    ran = pod_run(tmp_path, "fake-codex.json")
    for flag in _seal_role.CODEX_TOOLS_OFF_ARGS:
        assert flag in ran["argv"]
    assert 'model_provider="sealed"' in ran["argv"]
    assert "CODEX_HOME" in ran["env"]
    assert_the_pods_env(ran["env"], engine_env.relay_url)
    (seen,) = engine_env.upstream.seen
    assert seen["headers"]["authorization"] == f"Bearer {CODEX_CREDENTIAL}"
    record = Path(output.path) / _seal_record.BUNDLE_DIR
    role = json.loads(_seal_record.role_paths(record, role_id).dir.joinpath("role.json").read_text())
    assert role["engine"] == "codex" and role["seal"]["guard"] == "relay"
    assert (_seal_record.role_paths(record, role_id).transcript_dir / "sessions" / "2026").is_dir()


async def test_the_plan_follow_up_runs_in_the_pod_through_the_role(sealed_process, engine_env, tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    sealed = _seal_subagent.SubagentSeal(SPEC, "delegate-1", tmp_path, work)
    role = await sealed.open("claude", sealed.config_dir("claude"))
    try:
        text = await _subagent_run._ask_remaining_work(
            "claude",
            work,
            {
                "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
                "CLAUDE_CONFIG_DIR": str(sealed.config_dir("claude")),
                **role.env,
            },
            {"session_id": "s"},
            "m",
            "e",
            spawn=role.spawn,
        )
        sealed.exit_code = 0
    finally:
        await sealed.close()
    assert "finished" in text
    ran = pod_run(tmp_path, "fake-claude.json")
    assert ran["argv"][:2] == ["-p", _subagent_run._PLAN_PROMPT] and "--resume" in ran["argv"]
    deny = _seal_guard.cli_deny_args()
    assert ran["argv"][-len(deny) :] == deny, "the web tools are off on the follow-up too"
    assert_the_pods_env(ran["env"], engine_env.relay_url)


def test_the_work_snapshot_is_not_needed_to_name_the_attempt_dirs(tmp_path):
    sealed = _seal_subagent.SubagentSeal(SPEC, "reviewer-1", tmp_path, tmp_path / "w")
    assert sealed.config_dir("claude") == tmp_path / "claude"
    sealed._ids.append("reviewer-1")
    assert sealed.config_dir("claude") == tmp_path / "claude-a1"


# --- sealed and never root: every sealed start goes through the role's pod -------------------------------


@pytest.fixture
def spawns(monkeypatch):
    """Record each start made through `SealedRole.spawn`, and any made through `_unprivileged.spawn`."""
    seen = SimpleNamespace(starts=[], unsealed=[])
    real_spawn, real_unsealed = _seal_role.SealedRole.spawn, _unprivileged.spawn

    async def record(self, what, *argv, **kwargs):
        seen.starts.append(SimpleNamespace(what=what, argv=list(argv), kwargs=kwargs, role=self))
        return await real_spawn(self, what, *argv, **kwargs)

    async def unsealed(what, *argv, **kwargs):
        seen.unsealed.append(what)
        return await real_unsealed(what, *argv, **kwargs)

    monkeypatch.setattr(_seal_role.SealedRole, "spawn", record)
    monkeypatch.setattr(_unprivileged, "spawn", unsealed)
    return seen


async def test_a_sealed_claude_subagent_is_spawned_through_the_pod_with_its_env_and_no_fd(
    sealed_process, engine_env, spawns, tmp_path
):
    role_id = _seal_role.register_subagent(SPEC, sealed_process, "reviewer", "claude")
    _, output = await agent.subagent.func(
        brief="b", engine="claude", routed=True, answer_only=True, seal=SPEC.to_json(), seal_role=role_id
    )
    [start] = spawns.starts
    assert start.what == "a Claude Code sub-agent" and spawns.unsealed == []
    assert not start.kwargs.get("pass_fds"), "no token reaches a sealed spawn: the key is its token"
    assert start.role.env.items() <= start.kwargs["env"].items()
    ran = pod_run(tmp_path, "fake-claude.json")
    assert_the_pods_env(ran["env"], engine_env.relay_url)
    deny = _seal_guard.cli_deny_args()
    assert ran["argv"][-len(deny) :] == deny
    _check_sealed_result(output, role_id, engine_env)


async def test_a_sealed_codex_subagent_is_spawned_through_the_pod_with_its_env_and_no_fd(
    sealed_process, engine_env, tmp_path, monkeypatch, spawns
):
    async def home(base, sealed=False):
        path = tmp_path / "codex-home"
        path.mkdir(exist_ok=True)
        return path

    monkeypatch.setattr(_subagent_run, "_codex_home", home)
    role_id = _seal_role.register_subagent(SPEC, sealed_process, "delegate", "codex")
    summary, _ = await agent.subagent.func(
        brief="b", engine="codex", routed=True, answer_only=True, seal=SPEC.to_json(), seal_role=role_id
    )
    # The engine, then a `cat` of the answer file it wrote in the pod.
    [start] = [s for s in spawns.starts if s.what == "a Codex sub-agent"]
    assert spawns.unsealed == []
    assert not start.kwargs.get("pass_fds")
    assert "CODEX_HOME" in start.kwargs["env"] and start.role.env.items() <= start.kwargs["env"].items()
    assert "codex answer" in summary


async def test_the_sealed_plan_follow_up_is_spawned_through_the_role_and_not_unprivileged(
    tmp_path, monkeypatch, spawns
):
    calls = []

    class Done:
        returncode = 0

        async def communicate(self):
            return json.dumps({"result": "1. the rest"}).encode(), b""

    async def spawn(what, argv, **kwargs):
        calls.append((what, argv, kwargs))
        return Done()

    text = await _subagent_run._ask_remaining_work(
        "claude", tmp_path, {"A": "1"}, {"session_id": "s"}, "m", "e", spawn=spawn
    )
    [(what, argv, kwargs)] = calls
    assert text == "1. the rest" and what == "a Claude Code sub-agent" and argv[:2] == ["claude", "-p"]
    assert kwargs["env"] == {"A": "1"} and "pass_fds" not in kwargs
    assert spawns.unsealed == []


@pytest.fixture
def nothing_starts(monkeypatch):
    """Fail the first step after the task's refusals, and any process start."""

    def started(*args, **kwargs):
        raise AssertionError("the sub-agent started work")

    async def spawned(*args, **kwargs):
        raise AssertionError(f"spawned {args!r}")

    monkeypatch.setattr(_auth, "set_non_dumpable", started)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawned)


@pytest.mark.parametrize("sealed_call", [True, False], ids=["with-seal", "without-seal"])
async def test_a_root_sub_agent_is_refused_once_before_anything_starts(
    sealed_process, nothing_starts, monkeypatch, sealed_call
):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    seal = SPEC.to_json() if sealed_call else ""
    with pytest.raises(flyte.errors.NonRecoverableError, match="Refusing to start a sub-agent as root"):
        await agent.subagent.func(brief="b", engine="claude", routed=True, seal=seal)


async def test_an_unsealed_call_from_a_sealed_project_is_still_refused_before_anything_starts(
    sealed_process, nothing_starts, monkeypatch
):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(RuntimeError, match="unsealed sub-agent") as refused:
        await agent.subagent.func(brief="b", engine="claude", routed=True, seal="")
    assert not isinstance(refused.value, flyte.errors.NonRecoverableError)


async def test_a_sealed_sub_agent_whose_cli_never_started_is_not_retried(tmp_path):
    """Upstream's "never started" error survives the move of the result handling into `_claude_summary`."""
    kwargs: dict[str, Any] = dict(
        brief="b", role="", model="", effort="", max_turns=1, answer_only=True, partial_base="", jail=object()
    )
    with pytest.raises(flyte.errors.NonRecoverableError, match="exited 1 without a result") as never:
        await _subagent_run._claude_summary(
            b"error: unknown option", b"boom", 1, tmp_path, ["claude"], {}, **kwargs
        )
    assert "boom" in str(never.value) and "will not be retried" in str(never.value)
    # A signal is a crash mid-conversation, and one that left a result has its own handling: both retried.
    for raw, status in ((b"", -9), (json.dumps({"subtype": "error_during_execution"}).encode(), 1)):
        with pytest.raises(RuntimeError, match=f"exited {status}") as crash:
            await _subagent_run._claude_summary(raw, b"", status, tmp_path, ["claude"], {}, **kwargs)
        assert not isinstance(crash.value, flyte.errors.NonRecoverableError)


async def test_a_sealed_workers_turn_limit_follow_up_runs_in_its_pod(tmp_path, monkeypatch, spawns):
    """`_claude_summary` hands the follow-up the worker's role: the plan turn runs through `role.spawn`."""
    repo = tmp_path / "work" / "repo"
    repo.mkdir(parents=True)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    (repo / "tracked").write_text("before\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "Delegation base"], check=True)
    base = subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    (repo / "tracked").write_text("after\n")
    started = []

    class Done:
        returncode = 0

        async def communicate(self):
            return json.dumps({"result": "1. the rest"}).encode(), b""

    async def spawn(what, argv, **kwargs):
        started.append((what, argv, kwargs))
        return Done()

    jail = SimpleNamespace(spawn=spawn)
    raw = json.dumps({"subtype": "error_max_turns", "session_id": "s"}).encode()
    kwargs: dict[str, Any] = dict(
        brief="b",
        role="",
        model="m",
        effort="e",
        max_turns=3,
        answer_only=False,
        partial_base=base,
        jail=jail,
    )
    summary = await _subagent_run._claude_summary(
        raw, b"", 1, tmp_path / "work", ["claude"], {"A": "1"}, **kwargs
    )
    assert "PARTIAL" in summary
    [(what, argv, options)] = started
    assert what == "a Claude Code sub-agent" and argv[0] == "claude" and "--resume" in argv
    assert options["env"] == {"A": "1"} and "pass_fds" not in options
    assert spawns.unsealed == [], "nothing of a sealed worker is spawned outside its pod"


# --- the guarantees of the retired jail's launcher, carried by the role pod ---------------------------------


class _Finished:
    """What a pod's process returns once it has answered the follow-up."""

    returncode = 0
    stdin = SimpleNamespace(close=lambda: None)

    async def communicate(self):
        return json.dumps({"result": "1. the rest"}).encode(), b""


class _RecordingHost:
    """The part of a `PodHost` that `SealedRole.spawn` uses: it keeps the words and options of each start."""

    def __init__(self) -> None:
        self.starts: list[tuple[list[str], dict[str, Any]]] = []

    async def spawn(self, words, **kwargs):
        self.starts.append((words, kwargs))
        return _Finished()


def _recording_role(tmp_path: Path) -> tuple[_seal_role.SealedRole, _RecordingHost]:
    host = _RecordingHost()
    role = _seal_role.SealedRole(
        "r",
        {"ANTHROPIC_BASE_URL": "http://relay:1"},
        {},
        host=cast(Any, host),
        roots=[tmp_path],
        _shipped=True,
    )
    return role, host


async def test_a_sealed_claude_subagent_is_spawned_unprivileged_with_the_jails_argv_and_env(
    sealed_process, engine_env, spawns, tmp_path
):
    """Carries over "unprivileged, jail argv and env": a non-root pod process with the role's argv and env."""
    role_id = _seal_role.register_subagent(SPEC, sealed_process, "reviewer", "claude")
    _, output = await agent.subagent.func(
        brief="b", engine="claude", routed=True, answer_only=True, seal=SPEC.to_json(), seal_role=role_id
    )
    ran = pod_run(tmp_path, "fake-claude.json")
    assert ran["uid"] == os.getuid() != 0
    assert ran["argv"][-len(_seal_guard.cli_deny_args()) :] == _seal_guard.cli_deny_args()
    assert_the_pods_env(ran["env"], engine_env.relay_url)
    assert ran["env"]["ANTHROPIC_BASE_URL"] == engine_env.relay_url
    [start] = spawns.starts
    assert spawns.unsealed == [] and not start.kwargs.get("pass_fds")
    assert start.role.env.items() <= start.kwargs["env"].items()
    _check_sealed_result(output, role_id, engine_env)


async def test_a_sealed_codex_subagent_has_the_launcher_and_web_search_off(
    sealed_process, engine_env, tmp_path, monkeypatch, spawns
):
    """Carries over the sealed Codex launch with search off: the pod's Codex gets the relay and the flag."""

    async def home(base, sealed=False):
        path = tmp_path / "codex-home"
        path.mkdir(exist_ok=True)
        return path

    monkeypatch.setattr(_subagent_run, "_codex_home", home)
    role_id = _seal_role.register_subagent(SPEC, sealed_process, "delegate", "codex")
    await agent.subagent.func(
        brief="b", engine="codex", routed=True, answer_only=True, seal=SPEC.to_json(), seal_role=role_id
    )
    ran = pod_run(tmp_path, "fake-codex.json")
    assert ran["argv"].count('web_search="disabled"') == 1
    assert ran["argv"][ran["argv"].index('web_search="disabled"') - 1] == "-c"
    assert 'model_provider="sealed"' in ran["argv"]
    assert any(f'base_url="{engine_env.relay_url}/codex"' in word for word in ran["argv"])
    assert [s.what for s in spawns.starts if s.what == "a Codex sub-agent"] and spawns.unsealed == []


async def test_a_sealed_codex_subagent_is_spawned_unprivileged_with_the_jails_argv_and_env(
    sealed_process, engine_env, tmp_path, monkeypatch, spawns
):
    """Carries over "unprivileged, jail argv and env" for Codex: non-root pod process, relay key, no login."""

    async def home(base, sealed=False):
        path = tmp_path / "codex-home"
        path.mkdir(exist_ok=True)
        return path

    monkeypatch.setattr(_subagent_run, "_codex_home", home)
    role_id = _seal_role.register_subagent(SPEC, sealed_process, "delegate", "codex")
    await agent.subagent.func(
        brief="b", engine="codex", routed=True, answer_only=True, seal=SPEC.to_json(), seal_role=role_id
    )
    ran = pod_run(tmp_path, "fake-codex.json")
    assert ran["uid"] == os.getuid() != 0
    assert_the_pods_env(ran["env"], engine_env.relay_url)
    assert ran["env"]["SEAL_KEY"] and "ANTHROPIC_BASE_URL" not in ran["env"]
    assert not (tmp_path / "codex-home" / "auth.json").exists(), "a sealed Codex has no login in its home"
    [start] = [s for s in spawns.starts if s.what == "a Codex sub-agent"]
    assert not start.kwargs.get("pass_fds") and start.role.env.items() <= start.kwargs["env"].items()
    assert spawns.unsealed == []


async def test_a_sealed_workers_turn_limit_follow_up_runs_inside_its_jail(tmp_path, monkeypatch, spawns):
    """Carries over the follow-up inside the seal: the worker's own role starts it, web tools off."""
    repo = tmp_path / "work" / "repo"
    repo.mkdir(parents=True)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    (repo / "tracked").write_text("before\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "Delegation base"], check=True)
    base = subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    (repo / "tracked").write_text("after\n")
    role, host = _recording_role(tmp_path)
    raw = json.dumps({"subtype": "error_max_turns", "session_id": "s"}).encode()
    kwargs: dict[str, Any] = dict(
        brief="b",
        role="",
        model="m",
        effort="e",
        max_turns=3,
        answer_only=False,
        partial_base=base,
        jail=role,
    )
    summary = await _subagent_run._claude_summary(
        raw, b"", 1, tmp_path / "work", ["claude"], {"A": "1"}, **kwargs
    )
    assert "PARTIAL" in summary
    [(words, options)] = host.starts
    deny = _seal_guard.cli_deny_args()
    assert words[0] == "claude" and "--resume" in words and words[-len(deny) :] == deny
    assert options["env"] == {"A": "1"} and str(options["cwd"]) == str(tmp_path / "work")
    assert spawns.unsealed == [], "nothing of a sealed worker is spawned outside its pod"


async def test_the_plan_follow_up_runs_through_the_launcher(tmp_path, spawns):
    """Carries over the plan follow-up through the launcher: it is `role.spawn`, which adds the deny args."""
    role, host = _recording_role(tmp_path)
    text = await _subagent_run._ask_remaining_work(
        "claude", tmp_path, {"A": "1"}, {"session_id": "s"}, "m", "e", spawn=role.spawn
    )
    assert text == "1. the rest"
    [(words, options)] = host.starts
    deny = _seal_guard.cli_deny_args()
    assert words[:2] == ["claude", "-p"] and "--resume" in words and words[-len(deny) :] == deny
    assert options["env"] == {"A": "1"} and str(options["cwd"]) == str(tmp_path)
    assert spawns.unsealed == []


async def test_the_sealed_plan_follow_up_is_spawned_unprivileged_through_the_launcher(
    sealed_process, engine_env, spawns, tmp_path
):
    """Carries over the unprivileged follow-up: in a real pod it runs non-root, through the role only."""
    work = tmp_path / "w"
    work.mkdir()
    sealed = _seal_subagent.SubagentSeal(SPEC, "delegate-1", tmp_path, work)
    role = await sealed.open("claude", sealed.config_dir("claude"))
    try:
        await _subagent_run._ask_remaining_work(
            "claude",
            work,
            {
                "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
                "CLAUDE_CONFIG_DIR": str(sealed.config_dir("claude")),
                **role.env,
            },
            {"session_id": "s"},
            "m",
            "e",
            spawn=role.spawn,
        )
        sealed.exit_code = 0
    finally:
        await sealed.close()
    ran = pod_run(tmp_path, "fake-claude.json")
    assert ran["uid"] == os.getuid() != 0
    [start] = spawns.starts
    assert start.what == "a Claude Code sub-agent" and start.role is role
    assert not start.kwargs.get("pass_fds") and spawns.unsealed == []
