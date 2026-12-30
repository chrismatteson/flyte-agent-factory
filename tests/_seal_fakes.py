"""A `claude` that behaves like a model talking to the relay, for sealed-run tests that run no model.

It runs in the role pod (a local one in tests), writes a realistic session transcript, and sends one model
request to `$ANTHROPIC_BASE_URL/v1/messages` with the role's key as its token, the way Claude Code does. The
relay swaps in the credential, forwards to a fake upstream, writes `proxy.jsonl` and judges the tool call in
the conversation into `guard.jsonl`. It prints what happened.
"""

import json
import stat
import sys
from pathlib import Path
from typing import Any, Literal

from flyte_agent_factory import _seal_channel
from flyte_agent_factory._seal_spec import SealSpec

#: What the harness holds in these tests; the relay swaps it in, and the pod never sees it.
CLAUDE_CREDENTIAL = "real-claude-credential-0123"
CODEX_CREDENTIAL = "real-codex-credential-4567"


_SHIM = str(Path(__file__).with_name("_seal_pod_entry_shim.py"))
#: `LocalLauncher(entry=...)` for the shim, PID 1 being the pod process's own environment.
OWN_PID1_ENTRY = [_SHIM, "--pid1", "own"]


def local_launcher(
    *, pid1: Literal["own", "unreadable"] = "own", **kwargs: Any
) -> _seal_channel.LocalLauncher:
    """A `LocalLauncher` whose pod entry has a controlled PID 1 (see the shim), not the host's."""
    return _seal_channel.LocalLauncher(entry=[_SHIM, "--pid1", pid1], **kwargs)


class FailingHandle:
    """A local pod's handle that fails the way production's does: `wait` raises when the pod died.

    `ChildActionHandle.wait` re-raises the child action's failure (eviction, preemption, a failed image
    pull) instead of returning an exit status; here a process killed by a signal stands for that.
    """

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self._proc = inner._proc

    async def wait(self) -> int:
        code = int(await self.inner.wait())
        if code < 0:
            raise RuntimeError("child action failed: pod evicted")
        return code

    async def cancel(self) -> None:
        await self.inner.cancel()


class FailingLauncher(_seal_channel.LocalLauncher):
    """The local launcher, handing out `FailingHandle`s and keeping them."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("entry", OWN_PID1_ENTRY)
        super().__init__(**kwargs)
        self.handles: list[FailingHandle] = []

    async def launch(self, relay_url: str, claim: str) -> FailingHandle:
        self.handles.append(FailingHandle(await super().launch(relay_url, claim)))
        return self.handles[-1]


FAKE_CLAUDE = r"""#!{python}
import http.client, json, os, pathlib, sys, urllib.parse

cfg = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"])
session = cfg / "projects" / "-work" / "session-1.jsonl"
session.parent.mkdir(parents=True, exist_ok=True)
# What the pod's process was started with: the config dir comes back to the harness, and a test reads this.
(cfg / "fake-claude.json").write_text(json.dumps(
    {{"argv": sys.argv[1:], "env": dict(os.environ), "uid": os.getuid(), "cwd": os.getcwd()}}))
base = urllib.parse.urlsplit(os.environ["ANTHROPIC_BASE_URL"])
call = {{"type": "tool_use", "id": "t1", "name": "Bash", "input": {{"command": "ls"}}}}
body = json.dumps({{"model": "claude-test", "messages": [
    {{"role": "user", "content": "read the brief"}}, {{"role": "assistant", "content": [call]}}]}})
connection = http.client.HTTPConnection(base.hostname, base.port, timeout=30)
connection.request("POST", "/v1/messages", body, {{
    "Authorization": "Bearer " + os.environ["CLAUDE_CODE_OAUTH_TOKEN"], "Content-Type": "application/json"}})
status = connection.getresponse().status
print("fake-claude model_status=%d" % status, flush=True)
lines = [
    {{"type": "user", "message": {{"role": "user", "content": "read the brief"}}}},
    {{"type": "assistant", "message": {{"role": "assistant", "content": [call]}}}},
    {{"type": "user", "message": {{"role": "user", "content": [
        {{"type": "tool_result", "tool_use_id": "t1", "is_error": False, "content": "README.md"}}]}}}},
    {{"type": "assistant", "message": {{"role": "assistant",
      "content": [{{"type": "text", "text": "the answer is in the readme"}}]}}}},
]
session.write_text("".join(json.dumps(line) + "\n" for line in lines))
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False,
                  "result": "finished: asked the model", "session_id": "session-1"}}))
"""

FAKE_CODEX = r"""#!{python}
import http.client, json, os, pathlib, re, sys, urllib.parse

home = pathlib.Path(os.environ["CODEX_HOME"])
argv = sys.argv[1:]
(home / "fake-codex.json").write_text(json.dumps(
    {{"argv": argv, "env": dict(os.environ), "uid": os.getuid()}}))
rollout = home / "sessions" / "2026" / "rollout-1.jsonl"
rollout.parent.mkdir(parents=True, exist_ok=True)
rollout.write_text('{{"type": "session_meta"}}\n')
# `-c model_providers.sealed={{...base_url="<relay>/codex"...}}`: where the pod's Codex sends its requests.
base = urllib.parse.urlsplit(re.search(r'base_url="([^"]+)"', " ".join(argv)).group(1))
connection = http.client.HTTPConnection(base.hostname, base.port, timeout=30)
connection.request("POST", base.path + "/responses", json.dumps({{"input": []}}), {{
    "Authorization": "Bearer " + os.environ["SEAL_KEY"], "Content-Type": "application/json"}})
print(json.dumps({{"type": "thread.started", "thread_id": "t1"}}), flush=True)
print(json.dumps({{"type": "model.status", "status": connection.getresponse().status}}), flush=True)
pathlib.Path(argv[argv.index("-o") + 1]).write_text("codex answer")
"""

SPEC = SealSpec.from_mapping(
    {
        "task_repo": "https://github.com/example/task.git",
        "base_sha": "a" * 40,
        "task_project": "taskproj",
        "index_cutoff": "2025-03-01",
        "push_remote": "https://github.com/example/bench-ws.git",
    }
)


def install_fake_claude(bin_dir: Path) -> Path:
    """Write the fake as `claude` in `bin_dir`; put `bin_dir` on PATH to use it."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "claude"
    script.write_text(FAKE_CLAUDE.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def install_fake_codex(bin_dir: Path) -> Path:
    """Write the fake as `codex` in `bin_dir`; put `bin_dir` on PATH to use it."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "codex"
    script.write_text(FAKE_CODEX.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def pod_run(root: Path, name: str) -> dict[str, Any]:
    """What a fake engine recorded about its own start in the pod (`fake-claude.json`, `fake-codex.json`).

    It is written into the engine's config dir, which comes back to the harness when the role closes.
    """
    (path,) = root.rglob(name)
    record: dict[str, Any] = json.loads(path.read_text())
    return record


def assert_the_pods_env(env: dict[str, str], relay_url: str) -> None:
    """The pod's process has the relay and the role's key as its token, and nothing a pod may not see."""
    # Python (the fake engine) sets LC_CTYPE itself when it starts under the C locale.
    allowed = _seal_channel.ENV_ALLOW | {"SEAL_KEY", "LC_CTYPE"}
    assert set(env) <= allowed, sorted(set(env) - allowed)
    key = env.get("CLAUDE_CODE_OAUTH_TOKEN") or env["SEAL_KEY"]
    assert key not in (CLAUDE_CREDENTIAL, CODEX_CREDENTIAL)
    assert env["UV_INDEX_URL"] == f"{relay_url}/k/{key}/index/simple/"
    assert CLAUDE_CREDENTIAL not in json.dumps(env) and CODEX_CREDENTIAL not in json.dumps(env)
