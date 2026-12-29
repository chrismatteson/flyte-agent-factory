"""The sealed author in its own pod (docs/seal-pod-design.md section 4.2), on the local launcher.

The real relay over TCP, the real pod entry in a subprocess with a scrubbed environment, the real session
start (`_author._start_session`, `StreamClaudeProcess` through the role's `spawn`) and the real bridge CLIs
(`flyte-note`, `ask-human`) as the wrappers the session installs. Only the model is a fake: a small
stream-json `claude` that does what its user message says. The test plays the supervisor, as `_bridge.Bridge`
does: it answers what appears in `requests/` and reads `notes.jsonl`.
"""

import asyncio
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from flyte_agent_factory import (
    _author,
    _bridge,
    _git,
    _git_https,
    _seal_channel,
    _seal_record,
    _seal_role,
    _seal_session,
    _session_config,
    _session_setup,
    _timeline,
)
from tests._seal_bench import git
from tests._seal_fakes import (
    CLAUDE_CREDENTIAL,
    OWN_PID1_ENTRY,
    SPEC,
    FailingHandle,
    read_jsonl,
)
from tests._wait import wait_for
from tests.test_seal_proxy import _GitCGI, _serve

pytest_plugins = ["tests._seal_bench"]

POD_PATH = "/usr/local/bin:/usr/bin:/bin"

# A stream-json `claude` that follows a plan sent as the user message (a JSON object) and reports what
# happened as the turn's `result`. It runs in the author's pod, so everything it does is the pod's.
FAKE_AUTHOR = r"""#!{python}
import http.client, json, os, pathlib, subprocess, sys, time, urllib.parse

cfg = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"])
work = pathlib.Path(os.environ["AGENT_FACTORY_WORKSPACE"])


def emit(event):
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def sh(*argv):
    done = subprocess.run(argv, capture_output=True, text=True, cwd=work)
    return {{"rc": done.returncode, "out": done.stdout.strip(), "err": done.stderr.strip()}}


for line in sys.stdin:
    message = json.loads(line)
    if message["type"] == "control_request":
        emit({{"type": "control_response", "response": {{
            "subtype": "success", "request_id": message["request_id"], "response": {{}}}}}})
        continue
    if message["type"] != "user":
        continue
    plan = json.loads(message["message"]["content"])
    seen = {{"argv": sys.argv[1:], "env_has_relay": bool(os.environ.get("AGENT_FACTORY_BRIDGE_RELAY"))}}
    if plan.get("model"):
        base = urllib.parse.urlsplit(os.environ["ANTHROPIC_BASE_URL"])
        connection = http.client.HTTPConnection(base.hostname, base.port, timeout=30)
        connection.request("POST", "/v1/messages", json.dumps({{"model": "claude-test", "messages": []}}), {{
            "Authorization": "Bearer " + os.environ["CLAUDE_CODE_OAUTH_TOKEN"],
            "Content-Type": "application/json"}})
        seen["model"] = connection.getresponse().status
    for name, text in plan.get("write", {{}}).items():
        (work / name).write_text(text)
        transcript = cfg / "projects" / "-work" / "session-1.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(json.dumps({{"type": "user", "message": {{"content": name}}}}) + "\n")
    if "note" in plan:
        seen["note"] = sh("flyte-note", plan["note"])
    if "ask" in plan:
        seen["ask"] = sh("ask-human", plan["ask"], "--timeout", "60")
    if plan.get("push"):
        sh("git", "add", "-A")
        sh("git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "work")
        seen["push"] = sh("git", "push", "-u", "origin", "HEAD:refs/heads/factory/x")
    if "done" in plan:
        seen["done"] = sh("flyte-note", plan["done"])
    if "exists" in plan:
        seen["exists"] = {{path: os.path.exists(path) for path in plan["exists"]}}
    if "listing" in plan:
        seen["files"] = sorted(path.name for path in work.iterdir())
        seen["continued"] = (cfg / "projects" / "-work" / "session-1.jsonl").exists()
    if "sleep" in plan:
        time.sleep(plan["sleep"])
    emit({{"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
          "result": json.dumps(seen), "session_id": "session-1"}})
"""

STREAM = ["--input-format", "stream-json", "--output-format", "stream-json"]


def _open_role() -> _seal_role.SealedRole:
    role = _seal_session.role()
    assert role is not None
    return role


class Recording(_seal_channel.LocalLauncher):
    """The local launcher, keeping a handle on each pod's entry process so a test can kill it."""

    def __init__(self, *, failing: bool = False, **kwargs: Any) -> None:
        kwargs.setdefault("entry", OWN_PID1_ENTRY)
        super().__init__(**kwargs)
        self.failing = failing
        self.handles: list[Any] = []

    async def launch(self, relay_url, claim):
        handle = await super().launch(relay_url, claim)
        if self.failing:  # `wait` raises for a pod that died, as production's does
            handle = FailingHandle(handle)
        self.handles.append(handle)
        return handle


class Author:
    """What a test holds: the sealed project's paths, its role and the supervisor's side of the bridge."""

    def __init__(self, tmp_path: Path, workspace: Path, bare: Path, token: Path) -> None:
        self.tmp_path, self.workspace, self.bare, self.token = tmp_path, workspace, bare, token
        self.config = tmp_path / "claude"
        self.bridge = tmp_path / "bridge"
        self.record = tmp_path / "record"
        self.upstream = tmp_path / "host" / "ws.git"
        self.processes: list[Any] = []
        self.launcher: Recording | None = None
        #: Each `PodHost.collect`: the pod's files coming back to the harness.
        self.collects: list[list[Path]] = []

    @property
    def env(self) -> dict[str, str]:
        return {
            "PATH": f"{_session_config.BIN_DIR}:{POD_PATH}",
            "HOME": os.environ.get("HOME", "/tmp"),
            "CLAUDE_CONFIG_DIR": str(self.config),
            "AGENT_FACTORY_WORKSPACE": str(self.workspace),
        }

    async def start(self, *flags: str):
        proc = await _author._start_session(
            [["claude", *STREAM, *flags]], env=self.env, timeline=_timeline._Timeline()
        )
        self.processes.append(proc)
        return proc

    async def turn(self, proc: Any, **plan: Any) -> dict[str, Any]:
        """Send one plan as the user's message and return what the fake claude reported."""
        done = proc.results
        assert await proc.submit(json.dumps(plan))
        await wait_for(lambda: proc.results > done or proc.returncode is not None, what="the turn's result")
        assert proc.results > done, "the process ended before the turn did"
        seen: dict[str, Any] = json.loads(proc.last_result["result"])
        return seen

    def answer_questions(self, answer: str = "blue") -> asyncio.Task[None]:
        """Play the supervisor: answer every `ask-human` request that lands in the bridge dir."""

        async def serve() -> None:
            answered: set[str] = set()
            while True:
                for path in sorted((self.bridge / "requests").glob("*.json")):
                    request = json.loads(path.read_text())
                    if "question" in request and request["id"] not in answered:
                        answered.add(request["id"])
                        _bridge._write_atomic(
                            self.bridge / "answers" / f"{request['id']}.json",
                            {"id": request["id"], "value": answer},
                        )
                await asyncio.sleep(0.05)

        return asyncio.ensure_future(serve())

    def notes(self) -> list[str]:
        path = self.bridge / "notes.jsonl"
        return (
            [json.loads(line)["message"] for line in path.read_text().splitlines()] if path.exists() else []
        )

    def proxy_log(self) -> list[dict[str, Any]]:
        return read_jsonl(_seal_record.role_paths(self.record, "author").dir / "proxy.jsonl")


@pytest.fixture
async def author(tmp_path, bench, store, seal_relay, monkeypatch, git_http_backend, request):
    bare, _ = bench
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", CLAUDE_CREDENTIAL)
    launcher = Recording(failing=getattr(request, "param", False))
    monkeypatch.setattr(_seal_role, "launcher", launcher)
    bin_dir = tmp_path / "bin"
    state = Author(tmp_path, tmp_path / "workspace", bare, tmp_path / "claude" / "github-push-credentials")
    state.launcher = launcher
    real_collect = _seal_channel.PodHost.collect

    async def collect(self, roots, staging=None, dropped=None):
        state.collects.append(list(roots))
        return await real_collect(self, roots, staging, dropped)

    monkeypatch.setattr(_seal_channel.PodHost, "collect", collect)
    monkeypatch.setattr(_session_config, "SEAL_RECORD", state.record)
    monkeypatch.setattr(_session_config, "CONFIG_DIR", state.config)
    monkeypatch.setattr(_session_config, "WORKSPACE", state.workspace)
    monkeypatch.setattr(_session_config, "BIN_DIR", bin_dir)
    monkeypatch.setattr(_bridge, "BRIDGE_DIR", state.bridge)
    monkeypatch.setenv("AGENT_FACTORY_BRIDGE_DIR", str(state.bridge))
    # `begin` comes first in a project: it forgets what an earlier project armed.
    _git_https.write_token(state.token, "ghs_firsttoken")
    _seal_session.begin(SPEC.to_json(), "claude", state.token)
    # The session's own setup, as `_prepare_workspace` does it, and the wrappers it puts on PATH.
    await _git.clone(bare.as_uri(), "", state.workspace, state.token, single_branch=True)
    git(state.workspace, "config", "user.email", "t@e")
    git(state.workspace, "config", "user.name", "t")
    _seal_session.arm_workspace(state.workspace, bare.as_uri(), state.token)
    _seal_session.claim_branch(state.workspace, "x")
    _seal_session.route_pushes(state.workspace, bare.as_uri())
    _seal_session.limit_fetch(state.workspace, "x")
    _session_setup._install_bridge_commands(bin_dir)
    script = bin_dir / "claude"
    script.write_text(FAKE_AUTHOR.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    # The workspace repo the relay pushes to: a bare copy served over http, with the clone's branch.
    host = tmp_path / "host"
    host.mkdir()
    git(tmp_path, "clone", "-q", "--bare", str(bare), str(state.upstream))
    git(state.upstream, "config", "http.receivepack", "true")
    server = _serve(_GitCGI)
    server.root = str(host)
    seal_relay._push_remote = f"{server.url}/ws.git"
    try:
        yield state
    finally:
        for proc in state.processes:
            await proc.stop(grace=2)
        await _seal_session.end_async()
        server.shutdown()
        server.server_close()


async def test_a_sealed_author_completes_a_stream_json_turn_in_its_own_pod(author, seal_relay, monkeypatch):
    shipped = []
    real_ship = _seal_channel.PodHost.ship

    async def ship(self, roots, skip=(), forbidden=()):
        shipped.append((list(roots), list(forbidden)))
        await real_ship(self, roots, skip, forbidden)

    monkeypatch.setattr(_seal_channel.PodHost, "ship", ship)
    proc = await author.start()
    role = _open_role()
    seen = await author.turn(proc, model=True)
    assert seen["model"] == 200
    # The pod holds the relay's key as its token and reaches the bridge by relay.
    assert seen["env_has_relay"] and role.env["CLAUDE_CODE_OAUTH_TOKEN"] != CLAUDE_CREDENTIAL
    # This machine's file system is the pod's too, so what it holds is judged by what was shipped: the work,
    # the config dir, the hook's directory and the wrappers; not the bridge dir, and not the push token.
    ((roots, forbidden),) = shipped
    assert author.workspace in roots and author.config in roots and _session_config.BIN_DIR in roots
    assert not any(author.bridge.is_relative_to(root) for root in roots)
    assert str(author.token) in forbidden
    (request,) = seal_relay.upstream.seen
    assert request["headers"]["authorization"] == f"Bearer {CLAUDE_CREDENTIAL}"
    assert [line["route"] for line in author.proxy_log()][-1] == "model"
    assert "--continue" not in seen["argv"] and "--disallowedTools" in seen["argv"]


async def test_a_note_an_answered_question_and_a_push_go_through_the_relay(author, seal_relay):
    answerer = author.answer_questions("blue")
    try:
        proc = await author.start()
        seen = await author.turn(
            proc, note="progress: started", ask="which colour?", write={"work.txt": "done\n"}, push=True
        )
    finally:
        answerer.cancel()
    assert seen["note"]["rc"] == 0 and author.notes() == ["progress: started"]
    assert seen["ask"] == {"rc": 0, "out": "blue", "err": seen["ask"]["err"]}
    (request,) = [json.loads(p.read_text()) for p in (author.bridge / "requests").glob("*.json")]
    assert request["question"] == "which colour?"
    assert seen["push"]["rc"] == 0, seen["push"]
    assert git(author.upstream, "log", "-1", "--format=%s", "factory/x") == "work"
    log = author.proxy_log()
    routes = {(line["route"], line["method"]) for line in log}
    assert {("bridge", "POST"), ("bridge", "GET"), ("push", "POST")} <= routes
    assert all(CLAUDE_CREDENTIAL not in json.dumps(line) for line in log)
    # The push token stayed with the harness: not in the pod, not in the clone.
    assert "ghs_firsttoken" not in (author.workspace / ".git" / "config").read_text()


async def test_a_done_finds_the_pods_work_already_collected(author):
    proc = await author.start()
    seen = await author.turn(
        proc, write={"scratch.txt": "uncommitted\n"}, note="progress: not done", done="DONE: finished"
    )
    assert seen["done"]["rc"] == 0
    assert [roots[0] for roots in author.collects] == [author.workspace]  # one collect: the DONE's
    # By the time the DONE is on the supervisor's side, the harness's copy holds what the pod wrote,
    # which the DONE preflight and the record read; and the note before it did not trigger a collect.
    assert author.notes()[-1] == "DONE: finished"
    assert (author.workspace / "scratch.txt").read_text() == "uncommitted\n"
    assert (author.config / "projects" / "-work" / "session-1.jsonl").is_file()
    # What the harness keeps of its own survived the collect.
    assert "ghs_firsttoken" in author.token.read_text()


async def test_a_progress_note_does_not_collect(author):
    proc = await author.start()
    seen = await author.turn(proc, write={"later.txt": "x"}, note="progress: halfway")
    assert seen["note"]["rc"] == 0 and author.collects == []


async def test_the_authors_work_is_synced_on_a_timer(author):
    proc = await author.start()
    role = _open_role()
    assert isinstance(role, _seal_role.AuthorRole)
    role.sync_every_s = 0.3
    await author.turn(proc, write={"timed.txt": "t"})
    await wait_for(lambda: (author.workspace / "timed.txt").exists(), what="the timer's sync")


@pytest.mark.parametrize("author", [False, True], ids=["wait-returns", "wait-raises"], indirect=True)
async def test_a_lost_author_pod_restarts_with_continue_from_the_last_sync(author):
    proc = await author.start()
    first_key = _open_role().env["CLAUDE_CODE_OAUTH_TOKEN"]
    await author.turn(proc, write={"synced.txt": "1"}, done="DONE: checkpoint")
    await author.turn(proc, write={"lost.txt": "2"})  # not collected: only the DONE collected
    assert len(author.collects) == 1
    # The pod is lost.
    author.launcher.handles[0]._proc.kill()
    await wait_for(lambda: proc.returncode is not None, what="the session to end with its pod")
    assert proc.returncode == _seal_channel.RELAY_LOST
    # (The pod shares this machine's disk, so "lost.txt" is on it whatever happened; what the restart is
    # shipped is the harness's copy, which the one collect above is the last to have written.)
    # The supervisor's restart: the candidates it tries, `--continue` first, through the same start.
    again = await author.start("--continue")
    seen = await author.turn(again, listing=True)
    assert "--continue" in seen["argv"] and seen["continued"] is True
    assert "synced.txt" in seen["files"]
    assert len(author.collects) == 1, "a lost pod is not collected from"
    assert len(author.launcher.handles) == 2
    assert _open_role().env["CLAUDE_CODE_OAUTH_TOKEN"] != first_key  # a new pod has a new key
    ended = _seal_record.role_paths(author.record, "author")
    assert json.loads((ended.dir / "role.json").read_text())["seal"]["selfcheck"]["enforced"] is True


async def test_the_entry_exits_87_when_the_project_pods_relay_is_gone(author, seal_relay):
    proc = await author.start()
    await author.turn(proc)
    handle = author.launcher.handles[0]
    await seal_relay.stop()
    # Its only peer is gone: it ends its process groups and exits within the heartbeat bound plus a margin.
    assert await asyncio.wait_for(handle.wait(), 35) == _seal_channel.RELAY_LOST
    await wait_for(lambda: proc.returncode is not None, what="the author process to end")


async def test_end_collects_the_work_and_finishes_the_record(author):
    proc = await author.start()
    await author.turn(proc, write={"final.txt": "end"})
    await proc.stop(grace=5)
    await _seal_session.end_async()
    assert (author.workspace / "final.txt").read_text() == "end"
    assert _seal_session.role() is None and _session_config._seal is None
    paths = _seal_record.role_paths(author.record, "author")
    assert json.loads(paths.end.read_text())["exit_code"] == 0
    assert (paths.transcript_dir / "projects" / "-work" / "session-1.jsonl").is_file()


async def test_a_sealed_pty_author_is_refused(author):
    with pytest.raises(Exception, match="stream-json"):
        await _author._start_session([["claude"]], env=author.env, timeline=_timeline._Timeline())
