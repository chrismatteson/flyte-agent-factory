"""The guarantees the retired in-pod mount jail (`_seal_net`) gave, proved against the pod seal.

The jail wrapped a command in user and mount namespaces: no network but a forwarder to the proxy, a read-only
or hidden file system, a private tmp. The pod seal moves each of those guarantees out of the role's reach:
the role pod is a pod of its own (`_seal_pod_spec`), its network is the NetworkPolicy's (`_seal_netpol`)
and the
relay's routes, its files are what the harness shipped it (`_seal_channel`, with the forbidden paths left out
and the record never sent), and a self-check says whether the cluster enforces all of it (`_seal_selfcheck`,
`_seal_probe`). Each test names the old guarantee it carries over. The local pod (`seal_relay`) shares this
machine's file system, so what the pod "holds" is judged by what crossed the channel, as in `test_seal_role`.
"""

import asyncio
import ctypes
import dataclasses
import os
import signal
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from flyte_agent_factory import (
    _auth,
    _profile_policy,
    _seal_channel,
    _seal_netpol,
    _seal_pod_entry,
    _seal_pod_spec,
    _seal_probe,
    _seal_record,
    _seal_role,
    _seal_selfcheck,
)
from flyte_agent_factory._seal_selfcheck import HostPort, Plan
from tests._seal_fakes import CLAUDE_CREDENTIAL, SPEC, local_launcher, read_jsonl
from tests.test_seal_role import POD_PATH, _capture_ship, _shipped_names, _work, conversation, post_argv
from tests.test_seal_role import run_in_pod as _run_in_pod
from tests.test_seal_selfcheck import make_plan, sealed_probes

SRC = str(Path(_seal_role.__file__).resolve().parent.parent)
SHAPE = _seal_pod_spec.PodShape()


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", CLAUDE_CREDENTIAL)


def _pod() -> dict[str, Any]:
    spec: dict[str, Any] = _seal_pod_spec.build_role_pod_spec(SHAPE)["spec"]
    return spec


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _Rows:
    """A timeline that only records its rows."""

    def row(self, icon: str, text: str) -> None:
        pass


class _CountingLauncher:
    """The local launcher, counting launches."""

    def __init__(self) -> None:
        self.launched = 0
        self._local = local_launcher()

    async def launch(self, relay_url: str, claim: str) -> Any:
        self.launched += 1
        return await self._local.launch(relay_url, claim)


def _probe(blocked: list[HostPort], *, launcher: Any = None, clock: Any = None) -> _seal_probe.SealProbe:
    """A probe whose plan asks the local pod to find `blocked` unreachable (and nothing else)."""

    async def plan() -> Plan:
        return Plan(blocked=blocked, sa_token_path="/nonexistent/token")

    return _seal_probe.SealProbe(
        launcher=launcher or _CountingLauncher(),
        connect=lambda host, port, timeout: True,
        plan=plan,
        ttl_s=lambda: 3600.0,
        clock=clock or (lambda: 1_000_000.0),
        session_timeout_s=60,
        canary=False,
    )


async def _in_pod(role, code: str, *, env: dict[str, str] | None = None, cwd: Path | None = None):
    """Run python `code` in the role's pod; return (exit status, stdout, stderr)."""
    return await _run_in_pod(role, [sys.executable, "-c", code], env=env, cwd=cwd)


def _role(tmp_path: Path, spec=SPEC, **kwargs: Any):
    kwargs.setdefault("workdir_roots", [_work(tmp_path)])
    return _seal_role.sealed_role(spec, tmp_path / "record", "author", "author", "claude", **kwargs)


# --- is the seal there, and why not ----------------------------------------------------------------


async def test_available_is_cached_bool(seal_relay):
    """Carries over `available()` being a cached bool: the probe's verdict is one, kept for the TTL."""
    now = [1_000_000.0]
    launcher = _CountingLauncher()
    probe = _probe([HostPort("127.0.0.1", _free_port())], launcher=launcher, clock=lambda: now[0])
    first = await probe.get_verdict(timeline=_Rows())
    again = await probe.get_verdict(timeline=_Rows())
    assert first.enforced is True and again is first and launcher.launched == 1
    now[0] += 3601  # past `probe_ttl_s`: measured again, not remembered
    assert (await probe.get_verdict(timeline=_Rows())).enforced is True
    assert launcher.launched == 2
    assert probe.read_last_report()["verdict"] == _seal_probe.ENFORCED


async def test_a_non_dumpable_caller_probes_and_launches_sealed(seal_relay, tmp_path):
    """Carries over probing and launching from a non-dumpable process: the pod launch needs no fork."""
    libc = ctypes.CDLL(None, use_errno=True)
    assert _auth.set_non_dumpable()
    try:
        verdict = await _probe([HostPort("127.0.0.1", _free_port())]).get_verdict(timeline=_Rows())
        async with _role(tmp_path) as role:
            status, out, err = await _in_pod(role, "print('inside')")
            role.exit_code = status
    finally:
        libc.prctl(4, 1, 0, 0, 0)  # the pytest process must stay dumpable
    assert verdict.enforced, verdict.reason
    assert (status, out.strip()) == (0, "inside"), err


async def test_the_probe_reports_why_the_seal_is_impossible(seal_relay, monkeypatch):
    """Carries over the probe saying why the seal is impossible: each reason is in the verdict."""
    with socket.socket() as listening:
        listening.bind(("127.0.0.1", 0))
        listening.listen()
        reachable = HostPort("127.0.0.1", listening.getsockname()[1])
        leaked = await _probe([reachable]).get_verdict(timeline=_Rows())
    assert leaked.verdict == _seal_probe.NOT_ENFORCED and str(reachable.port) in leaked.reason

    broken = _probe([HostPort("127.0.0.1", _free_port())])
    broken._connect = lambda host, port, timeout: False  # a control the harness itself cannot reach
    control = await broken.get_verdict(timeline=_Rows())
    assert control.verdict == _seal_probe.INCONCLUSIVE and "control failed" in control.reason

    monkeypatch.setattr(_seal_role, "launcher", None)
    unlaunched = _seal_probe.SealProbe(
        connect=lambda host, port, timeout: True,
        plan=_probe([]).__dict__["_plan"],
        canary=False,
    )
    result = await unlaunched.get_verdict(timeline=_Rows())
    assert result.verdict == _seal_probe.INCONCLUSIVE and "no launcher" in result.reason
    with pytest.raises(_seal_selfcheck.SealUnavailable, match="no launcher"):
        await unlaunched.require(_Rows())
    assert not result.enforced and not leaked.enforced and not control.enforced


async def test_launcher_argv_shape(monkeypatch):
    """Carries over the launcher's argv shape: the pod entry, `--`, the relay and the claim."""
    started: list[tuple[list[str], dict[str, str]]] = []

    async def fake_exec(*argv: str, env: dict[str, str], **kwargs: Any) -> Any:
        started.append((list(argv), env))
        return type("Proc", (), {"returncode": None})()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    relay, claim = "http://10.0.0.5:18555", "-a-claim-that-looks-like-a-flag"
    # The default launcher, not the tests' shim: this is the argv production-shaped code starts.
    await _seal_channel.LocalLauncher().launch(relay, claim)
    await _seal_channel.LocalLauncher(lost_after_s=2.5).launch(relay, claim)
    (plain, plain_env), (bounded, _) = started
    assert plain == [sys.executable, "-m", "flyte_agent_factory._seal_pod_entry", "--", relay, claim]
    assert bounded[3:7] == ["--lost-after", "2.5", "--", relay]
    # What the entry is started with is a short allowlist: nothing of the harness's environment.
    assert set(plain_env) == {"PATH", "HOME", "LANG", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE"}
    assert CLAUDE_CREDENTIAL not in "".join(plain_env.values())


def test_direct_connect_and_dns_fail():
    """Carries over "direct connect and DNS fail": the self-check refuses a pod that can do either."""
    plan = make_plan()
    assert _seal_selfcheck.run(plan, sealed_probes()).enforced
    connects = _seal_selfcheck.run(plan, sealed_probes(connect=lambda host, port, timeout: True))
    assert not connects.enforced and "1.1.1.1" in connects.reason
    resolves = _seal_selfcheck.run(plan, sealed_probes(resolves=lambda name: True))
    assert not resolves.enforced and "example.com" in resolves.reason
    # The pod is built so neither works: a dead resolver with the few names it needs pinned, and no DNS rule.
    pod = _pod()
    assert pod["dnsPolicy"] == "None" and pod["dnsConfig"] == {"nameservers": [_seal_pod_spec.DEAD_RESOLVER]}
    assert {name for alias in pod["hostAliases"] for name in alias["hostnames"]} >= {"storage.googleapis.com"}
    policy = _seal_netpol.render(SHAPE, "flyte")
    ports = {port["port"] for rule in policy["spec"]["egress"] for port in rule["ports"]}
    assert 53 not in ports and policy["spec"]["policyTypes"] == ["Egress"]


async def test_uid_unchanged_and_exit_status_propagates(seal_relay, tmp_path):
    """Carries over "uid unchanged, status propagates": an unprivileged pod process that reports 7."""
    async with _role(tmp_path) as role:
        status, out, err = await _in_pod(role, "import os, sys; print(os.getuid(), os.getgid()); sys.exit(7)")
        role.exit_code = status
    assert status == 7, err
    assert out.split() == [str(os.getuid()), str(os.getgid())] and os.getuid() != 0
    assert _seal_record.role_paths(tmp_path / "record", "author").end.read_text().count('"exit_code": 7') == 1
    context = _pod()["securityContext"]
    assert context["runAsNonRoot"] is True and context["runAsUser"] == context["runAsGroup"] == 1000


async def test_inherited_fd_survives_exec(seal_relay, tmp_path):
    """Carries over handing the engine its credential: no descriptor crosses; the key is in its env."""
    secret = tmp_path / "token"
    secret.write_text("s3cret")
    async with _role(tmp_path) as role:
        key = role.env["CLAUDE_CODE_OAUTH_TOKEN"]
        with secret.open() as handle, pytest.raises(_seal_channel.ChannelError, match="no file descriptors"):
            await role.spawn("a test", ["true"], env={}, pass_fds=(handle.fileno(),))
        status, out, err = await _in_pod(role, "import os; print(os.environ['CLAUDE_CODE_OAUTH_TOKEN'])")
        role.exit_code = status
    assert status == 0 and out.strip() == key != CLAUDE_CREDENTIAL, err


async def test_controlling_terminal_survives(seal_relay, tmp_path):
    """Carries over the engine's terminal handling: the pod process is a session leader, with piped stdio."""
    code = (
        "import os, sys\n"
        "print(os.getsid(0) == os.getpid(), os.isatty(0), os.isatty(1))\n"
        "print(sys.stdin.read())"
    )
    async with _role(tmp_path) as role:
        proc = await role.spawn(
            "a test command", [sys.executable, "-c", code], env={"PATH": POD_PATH}, cwd=role.roots[0]
        )
        out, err = await asyncio.wait_for(proc.communicate(b"typed input"), 60)
        role.exit_code = proc.returncode
    assert proc.returncode == 0, err
    assert out.decode().splitlines() == ["True False False", "typed input"]
    container = _pod()["containers"][0]
    assert not container.get("tty") and not container.get("stdin")


# --- what is hidden, what is read-only: nothing of it is sent --------------------------------------


async def _run_shipping(tmp_path, monkeypatch, spec, work, **kwargs):
    """Run a trivial role over `work` and return (names shipped to the pod, the role)."""
    sent = await _capture_ship(monkeypatch)
    async with _role(tmp_path, spec, workdir_roots=[work], **kwargs) as role:
        status, _, err = await _in_pod(role, "pass")
        assert status == 0, err
        role.exit_code = 0
    return _shipped_names(sent), role


class _PodReturns:
    """A host whose pod holds only `files`: what a pod returns that was sent no forbidden path."""

    lost = False

    def __init__(self, files: dict[Path, str]) -> None:
        self.files = files

    async def collect(self, roots, staging=None, dropped=None):
        for root in roots:
            (staging / str(root).lstrip("/")).mkdir(parents=True, exist_ok=True)
        for path, text in self.files.items():
            (staging / str(path).lstrip("/")).parent.mkdir(parents=True, exist_ok=True)
            (staging / str(path).lstrip("/")).write_text(text)
        (staging / str(roots[-1]).lstrip("/") / "guard.jsonl").write_text("")
        return staging


async def _collect_what_the_pod_returns(
    tmp_path: Path, work: Path, role: Any, returned: dict[Path, str]
) -> None:
    """Collect into `work` as `role` would from a pod returning `returned` (the guard dir is last)."""
    guard = tmp_path / "guard"
    guard.mkdir(exist_ok=True)
    role.host = _PodReturns(returned)
    role.roots = [work, guard]
    role.record_root = tmp_path / "record"
    await _seal_role._collect_back(role, tmp_path / "record", "claude", None)


async def test_hide_dir_is_empty_inside_and_intact_outside(seal_relay, tmp_path, monkeypatch):
    """Carries over hiding a directory: it is never sent to the pod, and the harness's copy stays intact."""
    work = _work(tmp_path)
    (work / "gold").mkdir()
    (work / "gold" / "answer.txt").write_text("42")
    (work / "visible.txt").write_text("fine")
    spec = dataclasses.replace(SPEC, forbidden_paths=(str(work / "gold"), str(work / "nope")))
    names, role = await _run_shipping(tmp_path, monkeypatch, spec, work)
    base = str(work).lstrip("/")
    assert f"{base}/visible.txt" in names
    assert not any(name.startswith(f"{base}/gold") for name in names)
    assert (work / "gold" / "answer.txt").read_text() == "42"
    assert not (work / "nope").exists(), "a hidden path that does not exist is not made"
    assert str(work / "gold") in role.forbidden
    # The pod was sent no `gold`, so it returns none; the harness's copy survives the collect all the same.
    await _collect_what_the_pod_returns(tmp_path, work, role, {work / "visible.txt": "pod edit"})
    assert (work / "gold" / "answer.txt").read_text() == "42"
    assert (work / "visible.txt").read_text() == "pod edit"


async def test_hide_file_reads_as_empty_inside_and_is_intact_outside(seal_relay, tmp_path, monkeypatch):
    """Carries over hiding a file: it is not sent, and what the pod writes at its path never replaces it."""
    work = _work(tmp_path)
    secret = work / "answer.json"
    secret.write_text('{"fix": 42}')
    spec = dataclasses.replace(SPEC, forbidden_paths=(str(secret),))
    names, role = await _run_shipping(tmp_path, monkeypatch, spec, work)
    assert f"{str(work).lstrip('/')}/answer.json" not in names and secret.read_text() == '{"fix": 42}'
    # A pod that writes its own `answer.json` (it was sent none) cannot replace the harness's.
    await _collect_what_the_pod_returns(tmp_path, work, role, {secret: "overwritten"})
    assert secret.read_text() == '{"fix": 42}'


async def test_hide_a_file_below_a_hidden_directory_is_skipped(seal_relay, tmp_path, monkeypatch):
    """Carries over skipping a file below a hidden directory: the directory alone is the forbidden entry."""
    work = _work(tmp_path)
    (work / "gold").mkdir()
    (work / "gold" / "a.txt").write_text("1")
    spec = dataclasses.replace(SPEC, forbidden_paths=(str(work / "gold" / "a.txt"), str(work / "gold")))
    names, role = await _run_shipping(tmp_path, monkeypatch, spec, work)
    assert role.forbidden == [str(work / "gold")]
    assert not any("gold" in name for name in names)
    await _collect_what_the_pod_returns(tmp_path, work, role, {})
    assert (work / "gold" / "a.txt").read_text() == "1"


async def test_a_readonly_path_cannot_be_made_writable_from_inside(seal_relay, tmp_path, monkeypatch):
    """Carries over a read-only path staying so: what the harness `keep`s is not sent and not replaced."""
    work = _work(tmp_path)
    token = work / "push-token"
    token.write_text("harness-only")
    names, role = await _run_shipping(tmp_path, monkeypatch, SPEC, work, keep=[token])
    assert f"{str(work).lstrip('/')}/push-token" not in names and str(token) in role.forbidden
    # Whatever the pod returns at the token's path (an edit, a link to somewhere else), the harness's stays.
    await _collect_what_the_pod_returns(tmp_path, work, role, {token: "pod-wrote-this", work / "new": "1"})
    assert token.read_text() == "harness-only" and not token.is_symlink()
    assert (work / "new").read_text() == "1", "the rest of the work comes back"


async def test_a_readonly_path_that_cannot_be_mounted_fails_the_launch_closed(seal_relay, tmp_path):
    """Carries over a read-only path that cannot be set up: a shipped path that is missing fails the role."""
    with pytest.raises(OSError, match="missing"):
        async with _role(tmp_path, ship_only=[tmp_path / "missing"]) as role:
            await _run_in_pod(role, ["sh", "-c", "echo RAN > ran"])
            pytest.fail("the engine must not start")
    assert not (_work(tmp_path) / "ran").exists()
    assert _seal_record.role_paths(tmp_path / "record", "author").end.read_text().count('"exit_code": 1') == 1


async def test_the_proxy_socket_on_a_readonly_mount_is_still_reachable(seal_relay, tmp_path, monkeypatch):
    """Carries over reaching the proxy though its directory is read-only: the unshipped record still logs."""
    sent = await _capture_ship(monkeypatch)
    async with _role(tmp_path) as role:
        status, out, err = await _run_in_pod(
            role,
            post_argv(
                role.env["ANTHROPIC_BASE_URL"], "/v1/messages", conversation("ls"), "CLAUDE_CODE_OAUTH_TOKEN"
            ),
        )
        role.exit_code = status
    assert (status, out.strip()) == (0, "200"), err
    assert not any(name.startswith(str(tmp_path / "record").lstrip("/")) for name in _shipped_names(sent))
    log = read_jsonl(_seal_record.role_paths(tmp_path / "record", "author").proxy_log)
    assert [(line["route"], line["status"]) for line in log] == [("session", 200), ("model", 200)]


def test_environment_is_set_for_the_command():
    """Carries over the command's environment: the relay, the key as token, the index, the autoupdate off."""
    claude = _seal_role._build_role_env(SPEC, "claude", "http://10.0.0.5:18555", "KEY")
    index = "http://10.0.0.5:18555/k/KEY/index/simple/"
    assert claude == {
        "UV_INDEX_URL": index,
        "PIP_INDEX_URL": index,
        "UV_EXCLUDE_NEWER": SPEC.index_cutoff,
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "ANTHROPIC_BASE_URL": "http://10.0.0.5:18555",
        "CLAUDE_CODE_OAUTH_TOKEN": "KEY",
    }
    codex = _seal_role._build_role_env(SPEC, "codex", "http://10.0.0.5:18555", "KEY", bridge=True)
    assert codex["SEAL_KEY"] == "KEY" and "ANTHROPIC_BASE_URL" not in codex
    assert codex["AGENT_FACTORY_BRIDGE_RELAY"] == "http://10.0.0.5:18555/k/KEY/bridge"
    assert set(claude) - {"ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN", "UV_EXCLUDE_NEWER"} <= (
        _seal_channel.ENV_ALLOW
    )


def test_only_the_proxy_is_reachable_through_the_forwarder():
    """Carries over "only the proxy is reachable": the policy admits storage, metadata and the relay pods."""
    policy = _seal_netpol.render(SHAPE, "flyte")
    assert policy["spec"]["podSelector"] == {"matchLabels": {"factory-egress": "none"}}
    destinations = [rule["to"] for rule in policy["spec"]["egress"]]
    blocks = [to[0]["ipBlock"]["cidr"] for to in destinations if "ipBlock" in to[0]]
    pods = [to[0] for to in destinations if "podSelector" in to[0]]
    assert sorted(blocks) == sorted(
        [*SHAPE.storage_cidrs, *(e.rsplit(":", 1)[0] for e in SHAPE.metadata_egress)]
    )
    assert pods == [{"podSelector": {"matchLabels": {"factory-seal-relay": "true"}}}]
    assert len(destinations) == len(blocks) + 1, "no namespace selector, no other destination"
    relay_rule = next(rule for rule in policy["spec"]["egress"] if "podSelector" in rule["to"][0])
    assert relay_rule["ports"] == [{"protocol": "TCP", "port": SHAPE.relay_port}]


async def test_forwarder_dies_with_the_command(seal_relay, tmp_path):
    """Carries over the forwarder dying with the command: a signalled command takes its group with it."""
    async with _role(tmp_path) as role:
        proc = await role.spawn(
            "a test command",
            ["sh", "-c", "sleep 300 & echo $!; wait"],
            env={"PATH": POD_PATH},
            cwd=role.roots[0],
        )
        helper = int((await asyncio.wait_for(proc.stdout.readline(), 30)).decode())
        os.kill(helper, 0)  # alive: the pod shares this machine's pids
        proc.signal_group(signal.SIGKILL)
        assert await asyncio.wait_for(proc.wait(), 30) != 0
        for _ in range(100):
            if _is_gone(helper):
                break
            await asyncio.sleep(0.1)
        else:
            pytest.fail("the helper outlived the command")
        status, out, err = await _in_pod(role, "print('still serving')")
        assert (status, out.strip()) == (0, "still serving"), err
        role.exit_code = 0


def _is_gone(pid: int) -> bool:
    # A killed process nobody reaps (a container without an init) stays as a zombie: dead for our purpose.
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except (FileNotFoundError, ProcessLookupError):
        return True


# --- the file system and the private tmp ----------------------------------------------------------


async def test_filesystem_allowlist_and_private_tmp(seal_relay, tmp_path, monkeypatch):
    """Carries over the writable allowlist and the private tmp: only declared roots go and come back."""
    work, config = _work(tmp_path), tmp_path / "claude"
    with tempfile.NamedTemporaryFile(prefix="seal-harness-secret-", dir="/tmp") as harness_tmp:
        sent = await _capture_ship(monkeypatch)
        async with _role(tmp_path, workdir_roots=[work], config_dir=config) as role:
            status, _, err = await _in_pod(
                role, f"open('/tmp/seal-pod-private', 'w').write('x'); open({str(work / 'allowed')!r}, 'w')"
            )
            assert status == 0, err
            declared = list(role.roots)
            role.exit_code = 0
        names = _shipped_names(sent)
        assert not any(Path(harness_tmp.name).name in name for name in names)
    assert declared[:2] == [work, config] and declared[2].name.startswith("sealg")
    assert (work / "allowed").exists()
    assert all(any(name.startswith(str(r).lstrip("/")) for r in declared) for name in names), names
    # The pod's own /tmp is its own: nothing of what it wrote there is brought back to this machine's.
    Path("/tmp/seal-pod-private").unlink(missing_ok=True)
    pod = _pod()
    assert not pod.get("volumes") and not pod["containers"][0].get("volumeMounts")


async def test_private_tmp_does_not_carry_the_harness_tmp_when_allowlisted(seal_relay, tmp_path, monkeypatch):
    """Carries over a private tmp when tmp is allowlisted: a sibling of a shipped root is not sent."""
    work = _work(tmp_path)  # below /tmp, as the harness's own tmp is
    sibling = tmp_path / "harness-secret"
    sibling.write_text("harness only")
    sent = await _capture_ship(monkeypatch)
    async with _role(tmp_path, workdir_roots=[work]) as role:
        status, out, err = await _in_pod(role, "import os; print(sorted(os.listdir(os.getcwd())))", cwd=work)
        role.exit_code = status
    assert status == 0, err
    names = _shipped_names(sent)
    assert not any("harness-secret" in name for name in names)
    assert all(any(name.startswith(str(r).lstrip("/")) for r in role.roots) for name in names)
    assert sibling.read_text() == "harness only"


def test_filesystem_lock_cannot_be_undone_or_reached_through_proc():
    """Carries over the lock that cannot be undone: the pod has no capability or host namespace to undo it."""
    pod = _pod()
    container = pod["containers"][0]["securityContext"]
    assert container["capabilities"] == {"drop": ["ALL"]}
    assert container["privileged"] is False and container["allowPrivilegeEscalation"] is False
    assert not any(pod[field] for field in ("hostPID", "hostIPC", "hostNetwork"))
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    spec = _seal_pod_spec.build_role_pod_spec(SHAPE)
    assert _seal_pod_spec.admissible(spec) == []
    # Each way of getting back what the lock holds is something the checker refuses.
    for change in (
        lambda p: p.update(hostPID=True),
        lambda p: p["containers"][0]["securityContext"].update(privileged=True),
        lambda p: p["containers"][0]["securityContext"]["capabilities"].update(add=["SYS_ADMIN"]),
        lambda p: p["containers"][0]["securityContext"].update(allowPrivilegeEscalation=True),
        lambda p: p["securityContext"].update(seccompProfile={"type": "Unconfined"}),
    ):
        broken = _seal_pod_spec.build_role_pod_spec(SHAPE)
        change(broken["spec"])
        assert _seal_pod_spec.admissible(broken), change


async def test_missing_allowlist_path_fails_closed(seal_relay, tmp_path):
    """Carries over a missing allowlist path failing closed: a work dir that is not there starts nothing."""
    missing = tmp_path / "missing"
    with pytest.raises(OSError, match="missing"):
        async with _role(tmp_path, workdir_roots=[missing]) as role:
            await _in_pod(role, "open('RAN', 'w')")
            pytest.fail("the engine must not start")
    assert not Path("RAN").exists() and not (missing / "RAN").exists()
    assert _seal_record.role_paths(tmp_path / "record", "author").end.read_text().count('"exit_code": 1') == 1


async def test_a_symlinked_allowlist_path_fails_closed(seal_relay, tmp_path):
    """Carries over a symlinked allowlist path failing closed: a shipped root that is a link is refused."""
    target = tmp_path / "target"
    (target / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to(target, target_is_directory=True)
    for name in ("link", "link/"):
        with pytest.raises(_seal_channel.ChannelError, match="symlink"):
            async with _role(tmp_path, workdir_roots=[Path(f"{tmp_path}/{name}".rstrip("/"))]) as role:
                await _in_pod(role, "open(os.environ['HOME'] + '/RAN', 'w')")
                pytest.fail("the engine must not start")
    assert list((target / "sub").iterdir()) == []


def test_sysv_shared_memory_is_the_seals_own():
    """Carries over the seal's own SysV shared memory: the role pod has its own IPC, PID and network."""
    pod = _pod()
    assert not pod.get("hostIPC") and not pod.get("hostPID") and not pod.get("hostNetwork")
    broken = _seal_pod_spec.build_role_pod_spec(SHAPE)
    broken["spec"]["hostIPC"] = True
    assert _seal_pod_spec.admissible(broken) == ["hostIPC is true"]
    assert not pod.get("shareProcessNamespace") and "hostPort" not in str(pod["containers"])


def test_every_mount_but_the_allowlist_is_readonly_inside():
    """Carries over "every mount but the allowlist is read-only": the pod mounts nothing of the host."""
    spec = _seal_pod_spec.build_role_pod_spec(SHAPE)
    pod = spec["spec"]
    assert "volumes" not in pod and all("volumeMounts" not in c for c in pod["containers"])
    assert pod["automountServiceAccountToken"] is False, "no service account volume either"
    assert _seal_pod_spec.admissible(spec) == []
    for volume in ({"name": "host", "hostPath": {"path": "/"}}, {"name": "scratch", "emptyDir": {}}):
        broken = _seal_pod_spec.build_role_pod_spec(SHAPE)
        broken["spec"]["volumes"] = [volume]
        assert _seal_pod_spec.admissible(broken) == ["the pod has volumes"]
    mounted = _seal_pod_spec.build_role_pod_spec(SHAPE)
    mounted["spec"]["containers"][0]["volumeMounts"] = [{"name": "v", "mountPath": "/data"}]
    assert any("mounts volumes" in problem for problem in _seal_pod_spec.admissible(mounted))


def test_the_module_imports_where_os_has_no_linux_statvfs_flags():
    """Carries over importing on a non-Linux host: the pod modules import with Linux-only `os` names gone."""
    code = (
        "import os, sys\n"
        "for name in ('ST_NOSUID', 'ST_NODEV', 'ST_NOEXEC', 'ST_NOATIME', 'ST_NODIRATIME', 'ST_RELATIME',\n"
        "             'sched_getaffinity', 'memfd_create', 'pidfd_open', 'unshare', 'setns'):\n"
        "    if hasattr(os, name):\n        delattr(os, name)\n"
        f"sys.path.insert(0, {SRC!r})\n"
        "from flyte_agent_factory import (_seal_pod_spec, _seal_netpol, _seal_selfcheck, _seal_pod_entry,\n"
        "                                 _seal_channel, _seal_role, _seal_probe)\n"
        "print(_seal_pod_spec.PodShape().egress_label, _seal_pod_entry.SEAL_NOT_ENFORCED)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False,
        env={**os.environ, "PYTHONPATH": SRC},
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["factory-egress=none", "86"]


def test_the_spelled_out_statvfs_flags_match_linux():
    """Carries over spelled-out constants matching their source: exit codes and defaults match their twins."""
    # The entry is stdlib-only and cannot import `_seal_channel`, so it spells out the status the host reads.
    assert _seal_pod_entry.RELAY_LOST == _seal_channel.RELAY_LOST == 87
    assert (_seal_pod_entry.SEAL_NOT_ENFORCED, _seal_pod_entry.CLAIM_REFUSED) == (86, 88)
    # `PodShape` repeats `[seal]`'s defaults so the pod can be built without a profile.
    seal = _profile_policy.Seal()
    for field in dataclasses.fields(_seal_pod_spec.PodShape):
        assert getattr(SHAPE, field.name) == getattr(seal, field.name), field.name
    assert _seal_pod_spec.build_shape_from_profile(None) == SHAPE
    assert _seal_selfcheck.Plan().canary_port == 0 and _seal_probe.CONTROL_TIMEOUT_S == 3.0
