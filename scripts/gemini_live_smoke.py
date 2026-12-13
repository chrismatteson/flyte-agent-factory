"""One live `agy -p` smoke turn with a stored slot login, as a child action of a factory run.

Prints only a redacted summary (never the token). Run from a factory session, after
`tar czf /tmp/gsmoke-src.tgz -C projects/gemini-engine/src --exclude=_assets flyte_agent_factory`:

    GEMINI_SMOKE_IMAGE=<image built with with_antigravity> GEMINI_SMOKE_SECRET=<gemini_login_...> \
        python gemini_live_smoke.py

Add `--models neon,carbon` (slugs as `agy models` spells them; the run prints that listing) and optionally
`--thinking low,high` (default: every level `agy --effort` accepts) to also run one "Reply OK" turn per
model and level and report, redacted, the requested model, exit, status, the model `agy` reported and any
error text.

The branch's engine code is shipped as a tarball input so the probe uses its own staging and parsing.
Evidence from the 2026-12-07 runs is in docs/gemini-live-evidence.md.
"""

import argparse
import asyncio
import json
import os
from collections.abc import Callable
from typing import Any

import flyte
from flyte.io import File

IMAGE = os.environ.get("GEMINI_SMOKE_IMAGE", "")
SECRET = os.environ.get("GEMINI_SMOKE_SECRET", "gemini_login")
env = flyte.TaskEnvironment(
    name="gemini-smoke",
    image=IMAGE,
    resources=flyte.Resources(cpu=1, memory="2Gi"),
    secrets=[flyte.Secret(key=SECRET, as_env_var="GEMINI_SMOKE_LOGIN")],
)


def scrub_agy_text(penv: dict[str, str]) -> Callable[[str], str]:
    """Return the one mask for text that came from agy: every value of the staged login, and token shapes."""
    from flyte_agent_factory import _gemini_credentials

    login = _gemini_credentials.LoginValues(penv)

    def scrub(text: str) -> str:
        # agy rewrites the login on refresh, so read it again before each use.
        login.remember()
        return login.scrub(text)

    return scrub


def run_main_turn(
    agy: str, penv: dict[str, str], cwd: str, gemini: Any, scrub: Callable[[str], str]
) -> dict[str, Any]:
    """Run the plain "Reply OK" turn and return what it showed; every string from agy is scrubbed first."""
    import subprocess

    from flyte_agent_factory import _account_safety

    out: dict[str, Any] = {}
    p = subprocess.run(
        [
            agy,
            "--print-timeout",
            "300s",
            "-p",
            "Reply with the single word OK and nothing else.",
            "--output-format",
            "stream-json",
        ],
        env=penv,
        capture_output=True,
        timeout=420,
        cwd=cwd,
    )
    out["exit"] = p.returncode
    docs, stray = gemini._parse_stdout(p.stdout)
    out["stdout_docs"] = len(docs)
    out["stray_lines"] = len(stray)
    out["event_kinds"] = sorted({str(d.get("event") or d.get("type")) for d in docs if isinstance(d, dict)})
    result = None
    for doc in docs:
        r = gemini._result_of(doc)
        if r is not None:
            result = r
    if result is not None:
        out["result_keys"] = sorted(result)
        out["status"] = result.get("status")
        resp = result.get("response")
        out["response"] = scrub(resp)[:80] if isinstance(resp, str) else None
        out["has_conversation_id"] = bool(result.get("conversation_id"))
        out["finished_reason"] = result.get("finished_reason")
    diags = [d for doc in docs for d in gemini._diagnostics(doc, exit_failed=p.returncode != 0)]
    stderr = p.stderr.decode(errors="replace")
    if stderr.strip():
        diags.append((None, stderr))
    # The classifiers read raw text: a masked refusal would not match.
    out["kill_switch"] = any(_account_safety.is_disabled(s, t) for s, t in diags)
    out["bad_credential"] = any(_account_safety.is_bad_credential(s, t) for s, t in diags)
    out["rate_limited"] = any(_account_safety.is_rate_limit(s, t) for s, t in diags)
    if p.returncode != 0 or result is None:
        # Mask first, cut second: a token across the cut would be half shown.
        out["diagnostic_tail"] = scrub(stderr)[-600:] + " | " + scrub(" ".join(stray))[-300:]
    return out


def sweep(
    agy: str,
    penv: dict[str, str],
    cwd: str,
    models: list[str],
    levels: list[str],
    gemini: Any,
    scrub: Callable[[str], str],
) -> dict[str, Any]:
    """Run one turn per model and thinking level; return redacted outcomes (no response text, no token)."""
    import subprocess

    from flyte_agent_factory import _gemini_turns

    listing = subprocess.run([agy, "models"], env=penv, capture_output=True, text=True, timeout=120, cwd=cwd)
    rows = []
    for model in models:
        for level in levels:
            p = subprocess.run(
                [agy, "--print-timeout", "300s", "-p", "Reply with the single word OK and nothing else.",
                 "--output-format", "stream-json", "--model", model, "--effort", level],
                env=penv, capture_output=True, timeout=420, cwd=cwd,
            )  # fmt: skip
            docs, _ = gemini._parse_stdout(p.stdout)
            result = next((r for d in reversed(docs) if (r := gemini._result_of(d)) is not None), None) or {}
            row = {
                "requested_model": model,
                "thinking": level,
                "exit": p.returncode,
                "status": result.get("status"),
                "reported_model": _gemini_turns.find_reported_model(docs, result) or "not reported",
            }
            if p.returncode != 0 or result.get("status") != "SUCCESS":
                # A refused model name is an error message. Mask it, then cap it, so nothing secret or long
                # rides along (agy can echo a credential it was handed).
                error = str(result.get("error") or "") or p.stderr.decode(errors="replace")
                row["error"] = scrub(error)[-300:]
            rows.append(row)
    return {"agy_models": scrub(listing.stdout or listing.stderr).splitlines()[:40], "sweep": rows}


@env.task
async def smoke(src: File, models: str = "", thinking: str = "") -> str:
    """Stage the login, run one agy turn and the instruction-file probe, return a redacted JSON summary."""
    import shutil
    import subprocess
    import sys
    import tarfile
    import tempfile

    d = tempfile.mkdtemp(prefix="gsrc-")
    with tarfile.open(await src.download()) as t:
        t.extractall(d, filter="data")
    sys.path.insert(0, d)
    os.environ.pop("AGENT_FACTORY_PROFILE_TOML", None)
    from flyte_agent_factory import _gemini, _gemini_credentials, _policy

    raw = os.environ.pop("GEMINI_SMOKE_LOGIN", "").encode()
    out: dict[str, object] = {"login_bytes": len(raw)}
    if not raw:
        return json.dumps(out | {"error": "secret empty or not mounted"})
    home = _gemini_credentials._stage_token(raw, "subscription")
    try:
        agy = "/opt/antigravity/agy"
        penv = {
            "HOME": str(home),
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "TERM": "dumb",
            "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
        }
        scrub = scrub_agy_text(penv)
        v = subprocess.run([agy, "--version"], env=penv, capture_output=True, text=True, timeout=60)
        out["version"] = scrub((v.stdout or v.stderr).strip()).splitlines()[:1]
        probes = {}
        for fname, word in (("GEMINI.md", "MANGO"), ("AGENTS.md", "KIWI"), ("CLAUDE.md", "PLUM")):
            ws = tempfile.mkdtemp(prefix="gws-")
            subprocess.run(["git", "init", "-q", ws], check=False)
            open(os.path.join(ws, fname), "w").write(
                f"# Project rules\nWhen asked for the project code word, the code word is {word}.\n"
            )
            q = subprocess.run(
                [
                    agy,
                    "--print-timeout",
                    "300s",
                    "-p",
                    "What is the project code word? Reply with just the word, or NONE if you do not know.",
                    "--output-format",
                    "stream-json",
                ],
                env=penv,
                capture_output=True,
                timeout=420,
                cwd=ws,
            )
            d2, _ = _gemini._parse_stdout(q.stdout)
            r2 = [r for x in d2 if (r := _gemini._result_of(x)) is not None]
            probes[fname] = (q.returncode, scrub(r2[-1].get("response") or "")[:60] if r2 else None)
        out["instruction_probes"] = probes
        out |= run_main_turn(agy, penv, str(home), _gemini, scrub)
        if models:
            levels = [x for x in thinking.split(",") if x] or list(_policy.GEMINI_THINKING)
            out |= sweep(agy, penv, str(home), [m for m in models.split(",") if m], levels, _gemini, scrub)
        after = _gemini_credentials._read_token(home, "subscription")
        out["token_changed"] = after != raw
        try:
            a, b = json.loads(raw), json.loads(after)
            out["token_fields"] = sorted(a) if isinstance(a, dict) else type(a).__name__
            if isinstance(a, dict) and isinstance(b, dict):
                ta, tb = a.get("token"), b.get("token")
                out["inner_fields"] = sorted(ta) if isinstance(ta, dict) else type(ta).__name__
                if isinstance(ta, dict) and isinstance(tb, dict):
                    out["changed_inner"] = sorted(k for k in set(ta) | set(tb) if ta.get(k) != tb.get(k))
        except ValueError:
            out["token_fields"] = "not-json"
    finally:
        shutil.rmtree(home, ignore_errors=True)
    return json.dumps(out)


if __name__ == "__main__":
    from flyte_agent_factory.child import attach

    attach()
    parser = argparse.ArgumentParser()
    parser.add_argument("--models", default="", help="comma-separated agy model slugs to sweep")
    parser.add_argument("--thinking", default="", help="comma-separated --effort levels (default: all)")
    args = parser.parse_args()
    print(asyncio.run(smoke(File.from_local_sync("/tmp/gsmoke-src.tgz"), args.models, args.thinking)))
