"""The session channel: frame codec, PodHost <-> the real pod entry over local TCP, exit codes 86/87/88."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import io
import json
import os
import signal
import sys
import tarfile
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from flyte_agent_factory import _seal_channel as ch
from flyte_agent_factory import _seal_pod_entry, _workspace_archive
from flyte_agent_factory._seal_selfcheck import HostPort, Plan, Verdict
from tests._seal_fakes import local_launcher

CLAIM = "claim-1"
KEY = "role-key"
ENTRY_PATH = Path(_seal_pod_entry.__file__)


class Stub:
    """A tiny local `/session` endpoint: checks the claim, answers 200 and hands the streams to a PodHost."""

    def __init__(self, accept: bool = True, **host_kwargs: object) -> None:
        self.accept, self.host_kwargs = accept, host_kwargs
        self.host: asyncio.Future[ch.PodHost] = asyncio.get_running_loop().create_future()
        self.claims: list[str] = []

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        length = int(
            next(
                line.split(b":")[1]
                for line in head.split(b"\r\n")
                if line.lower().startswith(b"content-length")
            )
        )
        self.claims.append(json.loads(await reader.readexactly(length))["claim"])
        if not self.accept or self.claims[-1] != CLAIM:
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
        await writer.drain()
        self.host.set_result(ch.PodHost(reader, writer, **self.host_kwargs))  # type: ignore[arg-type]


@pytest.fixture
async def relay() -> AsyncIterator[tuple[Stub, str]]:
    stub = Stub()
    server = await asyncio.start_server(stub.serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    yield stub, f"http://127.0.0.1:{port}"
    server.close()


def plan(**kwargs: object) -> dict[str, object]:
    # This sandbox has a service-account token of its own; a real role pod must not.
    kwargs.setdefault("sa_token_path", "/nonexistent/token")
    return Plan(**kwargs).to_json()  # type: ignore[arg-type]


async def open_pod(
    stub: Stub, url: str, tmp_path: Path, **launcher_kwargs: object
) -> tuple[ch.PodHost, ch.LaunchHandle, dict[str, object]]:
    handle = await local_launcher(**launcher_kwargs).launch(url, CLAIM)  # type: ignore[arg-type]
    host = await asyncio.wait_for(stub.host, 20)
    verdict = await asyncio.wait_for(host.start(KEY, plan()), 20)
    return host, handle, verdict


# -- codec ---------------------------------------------------------------------------------------------


async def test_frame_round_trip() -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(ch.encode(ch.Kind.STDOUT, 7, b"hello") + ch.encode(ch.Kind.PING, 0))
    assert await ch.read_frame(reader) == ch.Frame(ch.Kind.STDOUT, 7, b"hello")
    assert await ch.read_frame(reader) == ch.Frame(ch.Kind.PING, 0, b"")


async def test_frame_size_is_bounded_both_ways() -> None:
    with pytest.raises(ValueError):
        ch.encode(ch.Kind.STDOUT, 1, b"x" * (ch.MAX_FRAME + 1))
    reader = asyncio.StreamReader()
    reader.feed_data(ch._HEADER.pack(int(ch.Kind.STDOUT), 1, ch.MAX_FRAME + 1))
    with pytest.raises(ch.ChannelError):
        await ch.read_frame(reader)


async def test_unknown_type_and_truncation_are_errors() -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(ch._HEADER.pack(250, 0, 0))
    with pytest.raises(ch.ChannelError):
        await ch.read_frame(reader)
    reader = asyncio.StreamReader()
    reader.feed_data(ch.encode(ch.Kind.STDOUT, 1, b"abc")[:-1])
    reader.feed_eof()
    with pytest.raises(ch.ChannelLost):
        await ch.read_frame(reader)


def test_env_filter_keeps_the_allowlist_and_named_extras_and_logs_only_names(
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = {"PATH": "/bin", "AWS_SECRET": "hunter2-value", "EXTRA": "1", "CLAUDE_CODE_OAUTH_TOKEN": "k"}
    with caplog.at_level("INFO"):
        out = ch.filter_env(env, extra=["EXTRA"])
    assert out == {"PATH": "/bin", "EXTRA": "1", "CLAUDE_CODE_OAUTH_TOKEN": "k"}
    assert "AWS_SECRET" in caplog.text and "hunter2-value" not in caplog.text


def test_entry_imports_only_the_standard_library_and_this_package() -> None:
    # Module-level imports only: a lazy import in a function the pod never calls (`_workspace_archive.upload`)
    # and an `if TYPE_CHECKING:` block do not run in the pod.
    allowed_roots = set(sys.stdlib_module_names) | {"flyte_agent_factory"}
    modules = [
        ENTRY_PATH,
        Path(ch.__file__),
        Path(str(_workspace_archive.__file__)),
        ENTRY_PATH.with_name("_seal_selfcheck.py"),
    ]
    for path in modules:
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, ast.ImportFrom):
                assert node.level == 0, f"{path.name}: relative import"
                names = [node.module or ""]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            else:
                continue
            for name in names:
                assert name.split(".")[0] in allowed_roots, f"{path.name} imports {name}"


# -- local round trip ----------------------------------------------------------------------------------


async def test_spawn_stdout_stderr_stdin_eof_and_exit_status(relay: tuple[Stub, str], tmp_path: Path) -> None:
    stub, url = relay
    host, handle, verdict = await open_pod(stub, url, tmp_path)
    try:
        assert verdict["enforced"] is True
        proc = await host.spawn(
            ["sh", "-c", "echo hi; echo oops >&2; cat; exit 3"], env={"PATH": "/usr/bin:/bin"}, cwd=tmp_path
        )
        assert proc.pid is None
        proc.stdin.write(b"from stdin\n")
        await proc.stdin.drain()
        proc.stdin.close()
        out, err = await asyncio.wait_for(proc.communicate(), 20)
        assert out == b"hi\nfrom stdin\n" and err == b"oops\n"
        assert proc.returncode == 3 and await proc.wait() == 3
    finally:
        await host.close()
    assert await asyncio.wait_for(handle.wait(), 20) == 0


async def test_communicate_with_input_and_a_missing_binary(relay: tuple[Stub, str], tmp_path: Path) -> None:
    stub, url = relay
    host, handle, _ = await open_pod(stub, url, tmp_path)
    try:
        proc = await host.spawn(["cat"], env={"PATH": "/usr/bin:/bin"}, cwd=tmp_path)
        assert await asyncio.wait_for(proc.communicate(b"abc"), 20) == (b"abc", b"")
        missing = await host.spawn(["no-such-binary-xyz"], env={}, cwd=tmp_path)
        _, err = await asyncio.wait_for(missing.communicate(), 20)
        assert missing.returncode == 127 and b"no-such-binary-xyz" in err
    finally:
        await host.close()
    await handle.wait()


async def test_signal_reaches_the_whole_process_group(relay: tuple[Stub, str], tmp_path: Path) -> None:
    stub, url = relay
    host, handle, _ = await open_pod(stub, url, tmp_path)
    marker = tmp_path / "child-pid"
    try:
        proc = await host.spawn(
            ["sh", "-c", f"sleep 300 & echo $! > {marker}; wait"], env={"PATH": "/usr/bin:/bin"}, cwd=tmp_path
        )
        for _ in range(100):
            if marker.exists() and marker.read_text().strip():
                break
            await asyncio.sleep(0.1)
        grandchild = int(marker.read_text())
        proc.signal_group(signal.SIGTERM)
        assert await asyncio.wait_for(proc.wait(), 20) == -signal.SIGTERM or proc.returncode != 0
        for _ in range(50):
            try:
                os.kill(grandchild, 0)
            except ProcessLookupError:
                break
            await asyncio.sleep(0.1)
        else:
            pytest.fail("the grandchild survived the group signal")
    finally:
        await host.close()
    await handle.wait()


async def test_a_claim_that_starts_with_a_dash_is_not_read_as_an_option(
    relay: tuple[Stub, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Claims are urlsafe base64, so one in 64 starts with "-"; argparse would take it for a flag and exit 2.
    monkeypatch.setattr(sys.modules[__name__], "CLAIM", "-claim-with-a-dash")
    stub, url = relay
    host, handle, verdict = await open_pod(stub, url, tmp_path)
    try:
        assert verdict["enforced"] is True
    finally:
        await host.close()
    assert await handle.wait() == 0


async def test_spawn_env_is_filtered_files_are_written_and_the_pods_env_is_not_inherited(
    relay: tuple[Stub, str], tmp_path: Path
) -> None:
    stub, url = relay
    host, handle, _ = await open_pod(stub, url, tmp_path)
    settings = tmp_path / "cfg" / "settings.json"
    try:
        proc = await host.spawn(
            [
                "sh",
                "-c",
                f"cat {settings}; echo; "
                + 'echo "${ANTHROPIC_BASE_URL}|${LEAK:-none}|${OK_EXTRA}"; env | grep -c .',
            ],
            env={
                "PATH": "/usr/bin:/bin",
                "ANTHROPIC_BASE_URL": "http://relay:1",
                "LEAK": "secret",
                "OK_EXTRA": "x",
            },
            cwd=tmp_path,
            files={str(settings): b'{"a": 1}'},
            extra_env=["OK_EXTRA"],
        )
        out, _ = await asyncio.wait_for(proc.communicate(), 20)
    finally:
        await host.close()
    await handle.wait()
    lines = out.decode().splitlines()
    assert lines[0] == '{"a": 1}'
    assert lines[1] == "http://relay:1|none|x"
    assert (settings.stat().st_mode & 0o777) == 0o600


async def test_spawn_refuses_an_env_value_holding_a_registered_secret(tmp_path: Path) -> None:
    stub = Stub(secrets=["sk-live-123456"])
    server = await asyncio.start_server(stub.serve, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    host, handle, _ = await open_pod(stub, url, tmp_path)
    try:
        with pytest.raises(ch.ChannelError, match="UV_INDEX_URL") as info:
            await host.spawn(["true"], env={"UV_INDEX_URL": "http://u:sk-live-123456@h/"}, cwd=tmp_path)
        assert "sk-live" not in str(info.value)
    finally:
        await host.close()
        server.close()
    await handle.wait()


async def test_ship_and_collect_round_trip_with_forbidden_and_skipped_paths(
    relay: tuple[Stub, str], tmp_path: Path
) -> None:
    stub, url = relay
    host, handle, _ = await open_pod(stub, url, tmp_path)
    work = tmp_path / "work"
    (work / "src").mkdir(parents=True)
    (work / "src" / "a.py").write_text("print(1)\n")
    (work / "answers").mkdir()
    (work / "answers" / "reference.txt").write_text("the reference answer")
    (work / ".venv").mkdir()
    (work / ".venv" / "junk").write_text("x")
    (work / "link").symlink_to("src/a.py")
    forbidden = [str(work / "answers"), str(tmp_path / "other" / "*" / "secret")]
    # The local "pod" shares this file system, so look at what was sent rather than at what the pod holds.
    sent = bytearray()
    original = host._send_drained

    async def record(kind: ch.Kind, stream: int, payload: bytes) -> None:
        sent.extend(payload if kind is ch.Kind.SHIP else b"")
        await original(kind, stream, payload)

    host._send_drained = record  # type: ignore[method-assign]
    try:
        await host.ship([work], skip=[".venv"], forbidden=forbidden)
        with tarfile.open(fileobj=io.BytesIO(bytes(sent))) as shipped:
            names = shipped.getnames()
        base = str(work).lstrip("/")
        assert f"{base}/src/a.py" in names and f"{base}/link" in names
        assert not any("/answers" in n or "/.venv" in n for n in names), names
        # The role writes a new file; collect brings the roots back into a fresh staging dir.
        writer = await host.spawn(
            ["sh", "-c", f"echo made > {work}/new.txt"], env={"PATH": "/usr/bin:/bin"}, cwd=work
        )
        await asyncio.wait_for(writer.wait(), 20)
        staging = await host.collect([work])
        back = staging / str(work).lstrip("/")
        assert (back / "new.txt").read_text() == "made\n"
        assert (back / "src" / "a.py").read_text() == "print(1)\n"
        assert (back / "link").is_symlink()
    finally:
        await host.close()
    await handle.wait()


async def test_a_shipped_file_replaces_a_read_only_file_at_its_path(
    relay: tuple[Stub, str], tmp_path: Path
) -> None:
    # A fresh pod has no file there; the local pod shares the harness's file system (a git object is 0444).
    stub, url = relay
    host, handle, _ = await open_pod(stub, url, tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    (work / "object").write_text("new")
    (work / "object").chmod(0o444)
    try:
        await host.ship([work])
        proc = await host.spawn(["cat", str(work / "object")], env={"PATH": "/usr/bin:/bin"}, cwd=work)
        out, _ = await asyncio.wait_for(proc.communicate(), 20)
    finally:
        await host.close()
    await handle.wait()
    assert out == b"new"


async def test_ship_refuses_a_root_inside_a_forbidden_path_and_a_symlink_root(
    relay: tuple[Stub, str], tmp_path: Path
) -> None:
    stub, url = relay
    host, handle, _ = await open_pod(stub, url, tmp_path)
    forbidden_dir = tmp_path / "secret"
    (forbidden_dir / "inner").mkdir(parents=True)
    (tmp_path / "real").mkdir()
    (tmp_path / "linked").symlink_to(forbidden_dir)
    try:
        with pytest.raises(ch.ChannelError, match="forbidden"):
            await host.ship([forbidden_dir / "inner"], forbidden=[str(forbidden_dir)])
        with pytest.raises(ch.ChannelError, match="symlink"):
            await host.ship([tmp_path / "linked"], forbidden=[str(forbidden_dir)])
        with pytest.raises(ValueError):
            await host.ship([Path("relative")])
    finally:
        await host.close()
    await handle.wait()


async def test_collect_ignores_files_outside_the_roots_and_a_hostile_tar_lands_nothing(
    relay: tuple[Stub, str], tmp_path: Path
) -> None:
    stub, url = relay
    host, handle, _ = await open_pod(stub, url, tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "elsewhere.txt").write_text("not a root")
    try:
        # A pod that returns a symlink out of the tree: the collect must refuse and leave nothing behind.
        evil = await host.spawn(
            ["sh", "-c", f"ln -s /etc/passwd {work}/escape; echo ok > {work}/fine"],
            env={"PATH": "/usr/bin:/bin"},
            cwd=work,
        )
        await asyncio.wait_for(evil.wait(), 20)
        staging = tmp_path / "staging"
        with pytest.raises(Exception, match="escape|link|outside"):
            await host.collect([work], staging=staging)
        assert not (staging / str(work).lstrip("/") / "fine").exists()
        assert not (staging / str(tmp_path).lstrip("/") / "elsewhere.txt").exists()
    finally:
        await host.close()
    await handle.wait()


# -- exit codes ----------------------------------------------------------------------------------------


async def test_a_refused_claim_exits_88(tmp_path: Path) -> None:
    stub = Stub(accept=False)
    server = await asyncio.start_server(stub.serve, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    try:
        handle = await local_launcher().launch(url, "wrong-claim")
        assert await asyncio.wait_for(handle.wait(), 20) == _seal_pod_entry.CLAIM_REFUSED == 88
    finally:
        server.close()


async def test_an_unreachable_relay_exits_87(tmp_path: Path) -> None:
    assert await _seal_pod_entry.main("http://127.0.0.1:1", CLAIM) == _seal_pod_entry.RELAY_LOST == 87


async def test_a_pod_that_is_not_sealed_exits_86_and_runs_nothing(
    relay: tuple[Stub, str], tmp_path: Path
) -> None:
    stub, url = relay
    handle = await local_launcher(extra_env={"LEAKED_SECRET": "x"}).launch(url, CLAIM)
    host = await asyncio.wait_for(stub.host, 20)
    verdict = Verdict.from_json(
        await asyncio.wait_for(host.start(KEY, plan(secret_names=["LEAKED_SECRET"])), 20)
    )
    assert not verdict.enforced and "LEAKED_SECRET" in verdict.reason
    assert await asyncio.wait_for(handle.wait(), 20) == _seal_pod_entry.SEAL_NOT_ENFORCED == 86
    await host.close()


async def test_a_reachable_blocked_target_exits_86(relay: tuple[Stub, str], tmp_path: Path) -> None:
    stub, url = relay
    handle = await local_launcher().launch(url, CLAIM)
    host = await asyncio.wait_for(stub.host, 20)
    port = int(url.rsplit(":", 1)[1])  # the relay itself is listening: a "blocked" target that is reachable
    verdict = Verdict.from_json(await host.start(KEY, plan(blocked=[HostPort("127.0.0.1", port)])))
    assert not verdict.enforced and f"127.0.0.1:{port}" in verdict.reason
    assert await asyncio.wait_for(handle.wait(), 20) == 86
    await host.close()


async def test_silence_from_the_relay_kills_the_children_and_exits_87_within_the_bound(
    relay: tuple[Stub, str], tmp_path: Path
) -> None:
    assert ch.LOST_AFTER_S + 5 <= 35 and ch.PING_INTERVAL_S * 3 == ch.LOST_AFTER_S
    stub, url = relay
    host, handle, _ = await open_pod(stub, url, tmp_path, lost_after_s=1.5)
    marker = tmp_path / "pid"
    proc = await host.spawn(
        ["sh", "-c", f"echo $$ > {marker}; sleep 300"], env={"PATH": "/usr/bin:/bin"}, cwd=tmp_path
    )
    for _ in range(100):
        if marker.exists() and marker.read_text().strip():
            break
        await asyncio.sleep(0.1)
    pid = int(marker.read_text())
    host._tasks[1].cancel()  # stop the heartbeat: the relay "goes silent"
    started = time.monotonic()
    assert await asyncio.wait_for(handle.wait(), 20) == 87
    assert time.monotonic() - started < 10
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail("the engine process survived the pod's exit")
    assert proc is not None
    await host.close()


async def test_the_host_marks_processes_lost_when_the_pod_goes_away(
    relay: tuple[Stub, str], tmp_path: Path
) -> None:
    stub, url = relay
    host, handle, _ = await open_pod(stub, url, tmp_path)
    proc = await host.spawn(["sleep", "300"], env={"PATH": "/usr/bin:/bin"}, cwd=tmp_path)
    await handle.cancel()
    assert await asyncio.wait_for(proc.wait(), 20) == ch.RELAY_LOST
    assert host.lost
    with pytest.raises(ch.ChannelLost):
        await host.collect([tmp_path])
    await host.close()


# -- the PID-1 stand-in the tests' pod entry uses ---------------------------------------------------------


def test_the_local_launchers_default_entry_is_the_real_pod_entry() -> None:
    assert ch.LocalLauncher()._entry == ["-m", "flyte_agent_factory._seal_pod_entry"]


async def test_a_pod_whose_pid1_environment_is_unreadable_is_refused(relay: tuple[Stub, str]) -> None:
    stub, url = relay
    handle = await local_launcher(pid1="unreadable").launch(url, CLAIM)
    host = await asyncio.wait_for(stub.host, 20)
    verdict = Verdict.from_json(await asyncio.wait_for(host.start(KEY, plan()), 20))
    assert not verdict.enforced and "PID 1 environment read" in verdict.reason
    assert await asyncio.wait_for(handle.wait(), 20) == _seal_pod_entry.SEAL_NOT_ENFORCED
    await host.close()


async def test_the_stand_in_pid1_is_the_pods_own_environment_and_is_still_checked(
    relay: tuple[Stub, str],
) -> None:
    stub, url = relay
    secret = "a-secret-the-pod-must-not-hold"
    handle = await local_launcher(extra_env={"LEAKED": secret}).launch(url, CLAIM)
    host = await asyncio.wait_for(stub.host, 20)
    digest = hashlib.sha256(secret.encode()).hexdigest()
    verdict = Verdict.from_json(await asyncio.wait_for(host.start(KEY, plan(secret_sha256=[digest])), 20))
    assert not verdict.enforced and "LEAKED" in verdict.reason
    # The stand-in PID 1 was read (not "unreadable"), so the secret check ran against it too.
    assert next(c for c in verdict.checks if c.name == "PID 1 environment read").ok
    assert await asyncio.wait_for(handle.wait(), 20) == _seal_pod_entry.SEAL_NOT_ENFORCED
    await host.close()
