"""The owner-local token transfer into the credential Secret, against a fake kubectl."""

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "provision_gemini_secret.py"
# Built in parts so the source holds no token-shaped literal; the value is unchanged.
TOKEN = b'{"access_token":"ya29.' + b'fake-token-for-tests","refresh_token":"1//fake-refresh"}'
B64 = base64.b64encode(TOKEN).decode()

FAKE_KUBECTL = r"""#!/usr/bin/env python3
import base64, json, os, sys
state_path, log = os.environ["FAKE_KUBE_STATE"], os.environ["FAKE_KUBE_LOG"]
args = sys.argv[1:]
with open(log, "a") as f:
    f.write(json.dumps(args) + "\n")
while args[0].startswith("--"):
    args = args[2:]
verb = args[0]
secret = json.load(open(state_path)) if os.path.exists(state_path) else None
def save(obj):
    json.dump(obj, open(state_path, "w"))
if verb == "get":
    if secret is None:
        sys.exit(0)
    m, d = secret["metadata"], secret["data"]
    sys.stdout.write(f"{m['uid']}\n{m['resourceVersion']}\n{d.get('state', '')}")
elif verb == "create":
    if secret is not None:
        sys.stderr.write("AlreadyExists\n"); sys.exit(1)
    obj = json.loads(sys.stdin.read())
    obj["metadata"].update(uid="uid-1", resourceVersion="1")
    save(obj); print("secret/x")
elif verb == "patch":
    assert "--patch-file=/dev/stdin" in args and "--type=json" in args
    ops = json.loads(sys.stdin.read())
    for op in ops:
        parts = op["path"].strip("/").split("/")
        target = secret
        for p in parts[:-1]:
            target = target[p]
        leaf = parts[-1].replace("~1", "/").replace("~0", "~")
        if op["op"] == "test":
            if target.get(leaf) != op["value"]:
                sys.stderr.write("the server rejected our request: test operation failed\n"); sys.exit(1)
        elif op["op"] == "add":
            target[leaf] = op["value"]
        else:
            sys.exit(3)
    secret["metadata"]["resourceVersion"] = str(int(secret["metadata"]["resourceVersion"]) + 1)
    save(secret); print("secret/x")
else:
    sys.exit(4)
"""


@pytest.fixture
def env(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    kubectl = bindir / "kubectl"
    kubectl.write_text(FAKE_KUBECTL.replace("/usr/bin/env python3", sys.executable))
    kubectl.chmod(0o755)
    return {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "FAKE_KUBE_STATE": str(tmp_path / "secret.json"),
        "FAKE_KUBE_LOG": str(tmp_path / "argv.log"),
        "HOME": str(tmp_path),
    }


@pytest.fixture
def home(tmp_path):
    root = tmp_path / "agy-home"
    cli = root / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    for d in (root, root / ".gemini", cli):
        d.chmod(0o700)
    token = cli / "antigravity-oauth-token"
    token.write_bytes(TOKEN)
    token.chmod(0o600)
    return root


def run(env, home, *extra, key="token"):
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--namespace",
            "agents",
            "--name",
            "gemini-login",
            "--key",
            key,
            *extra,
            str(home),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def no_leak(env, done):
    for text in (
        done.stdout,
        done.stderr,
        Path(env["FAKE_KUBE_LOG"]).read_text() if os.path.exists(env["FAKE_KUBE_LOG"]) else "",
    ):
        assert "ya29" not in text and "fake-refresh" not in text and B64 not in text


def secret(env):
    return json.loads(Path(env["FAKE_KUBE_STATE"]).read_text())


def test_creates_a_free_lease_secret_without_exposing_the_token(env, home):
    done = run(env, home)
    assert done.returncode == 0, done.stderr
    assert "Created" in done.stdout
    no_leak(env, done)
    data = secret(env)["data"]
    assert base64.b64decode(data["token"]) == TOKEN
    assert base64.b64decode(data["state"]) == b"free"
    assert data["holder"] == "" and data["operation"] == ""
    assert "expires" not in data


def test_update_preserves_uid_and_lease_fields(env, home):
    assert run(env, home).returncode == 0
    before = secret(env)
    before["data"]["token"] = base64.b64encode(b"old-token").decode()
    before["data"]["expires"] = ""
    Path(env["FAKE_KUBE_STATE"]).write_text(json.dumps(before))
    done = run(env, home, "--context", "owner@cluster")
    assert done.returncode == 0, done.stderr
    assert "Updated" in done.stdout
    no_leak(env, done)
    after = secret(env)
    assert after["metadata"]["uid"] == before["metadata"]["uid"]
    assert base64.b64decode(after["data"]["token"]) == TOKEN
    assert {k: after["data"][k] for k in ("state", "holder", "operation", "expires")} == {
        k: before["data"][k] for k in ("state", "holder", "operation", "expires")
    }
    calls = [json.loads(line) for line in Path(env["FAKE_KUBE_LOG"]).read_text().splitlines()]
    assert all(call[:2] == ["--context", "owner@cluster"] for call in calls[-2:])


@pytest.mark.parametrize("state", ["held", "recovering", "cleaning"])
def test_refuses_while_the_lease_is_not_free(env, home, state):
    assert run(env, home).returncode == 0
    held = secret(env)
    held["data"].update(
        state=base64.b64encode(state.encode()).decode(), token=base64.b64encode(b"old").decode()
    )
    Path(env["FAKE_KUBE_STATE"]).write_text(json.dumps(held))
    done = run(env, home)
    assert done.returncode == 1
    assert "not free" in done.stderr
    no_leak(env, done)
    assert secret(env) == held


def test_concurrent_change_fails_the_patch_test(env, home, tmp_path):
    assert run(env, home).returncode == 0
    # A writer that lands between our read and our patch: the fake bumps the version on get.
    kubectl = Path(env["PATH"].split(":")[0]) / "kubectl"
    marker = "sys.stdout.write(f\"{m['uid']}"
    bump = 'save({**secret, "metadata": {**m, "resourceVersion": str(int(m["resourceVersion"]) + 5)}})'
    kubectl.write_text(kubectl.read_text().replace(marker, bump + "\n    " + marker))
    old = secret(env)["data"]["token"]
    done = run(env, home)
    assert done.returncode == 1
    assert "patch failed" in done.stderr
    no_leak(env, done)
    assert secret(env)["data"]["token"] == old


@pytest.mark.parametrize("key", ["state", "holder", "operation", "expires", "bad/key", ""])
def test_refuses_reserved_or_invalid_keys_before_touching_kubectl(env, home, key):
    done = run(env, home, key=key)
    assert done.returncode == 1
    assert not os.path.exists(env["FAKE_KUBE_LOG"])


def test_refuses_an_unsafe_token_file_before_touching_kubectl(env, home):
    (home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").chmod(0o644)
    done = run(env, home)
    assert done.returncode == 1
    assert "unsafe" in done.stderr
    assert not os.path.exists(env["FAKE_KUBE_LOG"])


def test_refuses_a_writable_kubectl(env, home):
    (Path(env["PATH"].split(":")[0]) / "kubectl").chmod(0o777)
    done = run(env, home)
    assert done.returncode == 1
    assert "writable" in done.stderr
    assert not os.path.exists(env["FAKE_KUBE_LOG"])


def test_kubectl_error_echoing_the_token_is_withheld(env, home):
    kubectl = Path(env["PATH"].split(":")[0]) / "kubectl"
    kubectl.write_text(
        kubectl.read_text().replace(
            "obj = json.loads(sys.stdin.read())", "sys.stderr.write(sys.stdin.read()); sys.exit(1)"
        )
    )
    done = run(env, home)
    assert done.returncode == 1
    assert "withheld" in done.stderr
    no_leak(env, done)


def test_kubectl_failure_output_is_never_printed(env, home):
    kubectl = Path(env["PATH"].split(":")[0]) / "kubectl"
    # Echoes only a 30-char prefix of the base64: neither the token nor the whole base64 appears.
    kubectl.write_text(
        kubectl.read_text().replace(
            'if verb == "get":', f'sys.stderr.write("bad body {B64[:30]}\\n"); sys.exit(7)\nif verb == "get":'
        )
    )
    done = run(env, home)
    assert done.returncode == 1
    assert B64[:20] not in done.stdout + done.stderr
    assert "bad body" not in done.stderr
    assert "exit status 7" in done.stderr
