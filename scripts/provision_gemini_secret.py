#!/usr/bin/env python3
"""Owner-local transfer of the Antigravity token file into the factory's Gemini credential Secret.

Run on the owner's own machine, with their own `kubectl` access to the cluster. The token is read through the
same private-file checks as `check_gemini_token.py` and reaches `kubectl` only on standard input: never in
command arguments, the environment, a file, or this script's output. An existing Secret is updated only
while its lease is free, with JSON Patch tests on its UID, resourceVersion and lease state, so the UID and
the lease fields are preserved and a concurrent change makes the update fail instead of overwriting it.
"""

import argparse
import base64
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_gemini_token import _open_token

#: The lease fields the factory keeps beside the credential (`_secret_account_lease`).
RESERVED = ("state", "holder", "operation", "expires")
_DNS_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
_DNS_SUBDOMAIN = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")
_KEY = re.compile(r"[-._a-zA-Z0-9]{1,253}")
_CONTEXT = re.compile(r"[-._:@/a-zA-Z0-9]{1,253}")


class Refused(Exception):
    """A precondition failed; the message never contains token material."""


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _kubectl() -> str:
    path = shutil.which("kubectl")
    if path is None or not os.path.isabs(path):
        raise Refused("kubectl not found as an absolute path")
    info = os.stat(path)
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise Refused("kubectl is group/world-writable")
    return path


def _read_token(home: str) -> bytes:
    with ExitStack() as stack:
        fd = _open_token(stack, home)
        data = b""
        while chunk := os.read(fd, 65536):
            data += chunk
    if not data.strip():
        raise ValueError("token file is empty")
    return data


def _run(base: list[str], args: list[str], stdin: bytes) -> str:
    done = subprocess.run([*base, *args], input=stdin, capture_output=True, check=False)
    if done.returncode != 0:
        # kubectl's output is never shown: it can echo a fragment of the request body, and a partial match
        # against the whole token or base64 does not catch a prefix.
        raise Refused(
            f"kubectl {args[0]} failed (exit status {done.returncode}; kubectl output withheld); "
            "check kubectl access and the Secret"
        )
    return done.stdout.decode(errors="replace")


def provision(home: str, namespace: str, name: str, key: str, context: str | None) -> str:
    """Create or update the Secret; return a one-line, token-free outcome."""
    if not _DNS_LABEL.fullmatch(namespace) or not _DNS_SUBDOMAIN.fullmatch(name):
        raise Refused("invalid namespace or Secret name")
    if not _KEY.fullmatch(key) or key in RESERVED:
        raise Refused("invalid credential key (the lease fields state/holder/operation/expires are reserved)")
    if context is not None and not _CONTEXT.fullmatch(context):
        raise Refused("invalid kubectl context")
    base = [_kubectl(), *(["--context", context] if context else []), "--namespace", namespace]
    try:
        token = _read_token(home)
    except (OSError, ValueError):
        raise Refused("token missing, inaccessible, or unsafe (run check_gemini_token.py)") from None
    found = _run(
        base,
        [
            "get",
            "secret",
            name,
            "--ignore-not-found",
            "-o",
            "jsonpath={.metadata.uid}{'\\n'}{.metadata.resourceVersion}{'\\n'}{.data.state}",
        ],
        b"",
    )
    if not found.strip():
        manifest = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {"name": name, "namespace": namespace},
            "data": {key: _b64(token), "state": _b64(b"free"), "holder": "", "operation": ""},
        }
        _run(base, ["create", "-f", "-", "-o", "name"], json.dumps(manifest).encode())
        return f"Created Secret {namespace}/{name} with a free lease."
    lines = found.split("\n")
    if len(lines) < 3 or not lines[0] or not lines[1]:
        raise Refused("could not read the Secret's UID and resourceVersion")
    uid, version, state = lines[0], lines[1], lines[2].strip()
    try:
        state_text = base64.b64decode(state, validate=True).decode("ascii") if state else ""
    except ValueError:
        raise Refused(
            "the Secret's lease state is malformed; see Dead lease holder in docs/engines.md"
        ) from None
    if state_text != "free":
        raise Refused(
            f"the Secret's lease is not free (state {state_text or 'missing'}): stop Gemini use, or follow "
            "the recovery procedure in docs/engines.md, then run this again"
        )
    patch = [
        {"op": "test", "path": "/metadata/uid", "value": uid},
        {"op": "test", "path": "/metadata/resourceVersion", "value": version},
        {"op": "test", "path": "/data/state", "value": state},
        {"op": "add", "path": "/data/" + key.replace("~", "~0"), "value": _b64(token)},
    ]
    _run(
        base,
        ["patch", "secret", name, "--type=json", "--patch-file=/dev/stdin", "-o", "name"],
        json.dumps(patch).encode(),
    )
    return f"Updated the credential in Secret {namespace}/{name}; UID and lease fields unchanged."


def main() -> int:
    """Parse arguments, provision, and report without paths of the token or its contents."""
    if os.name != "posix" or not hasattr(os, "O_DIRECTORY"):
        print("Unsupported platform: POSIX (Linux or macOS) required.", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(
        description="Transfer the owner-local Antigravity token into its Secret."
    )
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--context")
    parser.add_argument("home", help="the private home the owner-local sign-in created")
    args = parser.parse_args()
    try:
        print(provision(args.home, args.namespace, args.name, args.key, args.context))
    except Refused as error:
        print(f"Not provisioned: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
