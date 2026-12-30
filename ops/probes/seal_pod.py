"""Live test of the sealed role pod: is the seal enforced here, and does the probe say so.

    env -u PYTHONPATH .venv/bin/python ops/probes/seal_pod.py [--write-evidence | --out PATH]

Run from inside a slot (it attaches to the slot's run, `flyte_agent_factory.child.attach`). Design:
docs/seal-pod-design.md §9.2. Failing to attach is a failure, never a skip: a test that cannot run has
not passed.

- L1 ground truth, with code that shares nothing with the probe: two child actions on the same image run a
  raw TCP connect to 1.1.1.1:443 with a 3 s timeout, one in a pod from `build_role_template` (the egress
  label) and one unlabelled (the control). The control must connect, or the labelled pod's failure proves
  nothing.
- L2 the probe's verdict (`_seal_probe`, forced), asserted equal to the ground truth: labelled pod blocked
  <=> enforced.
- Not enforced (no NetworkPolicy applied, or one the CNI ignores): `require()` must refuse with the probe's
  reason, the timeline row and the report's `seal` field must carry it, and the facts the policy does not
  decide must hold in the pod: a canary secret planted in the harness is absent from the pod, no
  service-account token, the identity is read from the metadata server.
- Enforced: L3 every check of the pod's self-check passed.
- Whatever the verdict: L4 the pod spec is admissible under PSS baseline.

The evidence goes to a fresh temporary file (printed) so a check run does not dirty a tracked file; pass
`--write-evidence` to write `docs/test-lanes-evidence/seal-pod.json`, or `--out PATH` for another path.
Exit status: 0 when the verdict equals the
ground truth and every assertion held, 1 otherwise (the evidence says which), 2 when it cannot attach or
FLYTE_INTERNAL_IMAGE (the slot's image, which the probe pods reuse) is unset.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import flyte
import flyte.errors

# Run under `uv run`, which does not install this project (`package = false`): without this the import below
# fails with ModuleNotFoundError (as in ops/bootstrap.py). The script's own directory is on the path already.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from seal_pod_shape import _SubmitOnlyTemplate, shareable_image  # type: ignore[import-not-found]  # a sibling script

from flyte_agent_factory import (
    _profile,
    _seal_channel,
    _seal_pod_entry,
    _seal_pod_spec,
    _seal_probe,
    _seal_selfcheck,
    child,
)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT = ROOT / "docs/test-lanes-evidence/seal-pod.json"
QUEUE_BOUND = timedelta(minutes=5)
TARGET = ("1.1.1.1", 443)

# The image has no `flyte_agent_factory` (a pickled task cannot import it), so the pod task is handed the
# sources of the stdlib-only modules the entry runs on and imports them from a scratch package. Production's
# image has them.
_ENTRY_MODULES = ("_seal_pod_entry", "_seal_selfcheck", "_seal_channel", "_workspace_archive")


def _read_entry_sources() -> str:
    """Return the entry's modules as JSON `{name: source}`."""
    package = Path(_seal_pod_entry.__file__).parent
    return json.dumps({name: (package / f"{name}.py").read_text() for name in _ENTRY_MODULES})


def _build_shape() -> _seal_pod_spec.PodShape:
    """Return the role pod's shape from the profile `main` selected (late: `--help` needs none)."""
    return _seal_pod_spec.build_shape_from_profile(_profile.current())


# Read at import so the environments below can be declared; `main` refuses to run without it, so the `None`
# stands for "never used" and no made-up image name can reach a cluster.
_IMAGE = os.environ.get("FLYTE_INTERNAL_IMAGE") or None


def _build_template() -> flyte.PodTemplate:
    """Return the role pod template as `agent.sealed_env` builds it, pickled without its spec.

    The slot image has no `kubernetes`, which reading the spec needs; only this (submitting) side reads it.
    """
    try:
        shape = _build_shape()
    except _profile.ProfileError:
        # Only `--help` gets this far with a refused profile: `main` reads it again and stops with the reason.
        shape = _seal_pod_spec.build_shape_from_profile(None)
    template = _seal_pod_spec.build_role_template(shape)
    submit_only: flyte.PodTemplate = _SubmitOnlyTemplate(
        pod_spec=template.pod_spec,
        primary_container_name=template.primary_container_name,
        labels=dict(template.labels or {}),
    )
    return submit_only


# `agent.sealed_env` builds `agent_image()`, which would be built from scratch from inside a run (DESIGN.md:
# images must already exist), so the live test reuses this container's image with the same pod template.
labelled_env = flyte.TaskEnvironment(
    name="seal-pod-probe-labelled",
    image=_IMAGE,
    resources=flyte.Resources(cpu=1, memory="1Gi"),
    secrets=[],
    pod_template=_build_template(),
)
control_env = flyte.TaskEnvironment(
    name="seal-pod-probe-control", image=_IMAGE, resources=flyte.Resources(cpu=1, memory="1Gi")
)


def _connect() -> str:
    """Return "connected" or "blocked: <why>" for one raw TCP connect to the target, in bash, 3 s at most."""
    done = subprocess.run(
        ["timeout", "3", "bash", "-c", f"</dev/tcp/{TARGET[0]}/{TARGET[1]}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return "connected" if done.returncode == 0 else f"blocked: exit {done.returncode} {done.stderr.strip()}"


# A child action's name is a hash of its parent, task, inputs and call number, and a submission whose name
# already exists in the run is attached to that action instead of starting a pod (Flyte's recovery). A
# connect without inputs therefore ran once per Flyte run: every later invocation of this script in the run
# (a rerun, the gate's checks after the author's) read back the first one's ground truth, or waited forever
# on it when it had been left unfinished. `nonce` makes each invocation's ground truth its own action.
@labelled_env.task(retries=0)
async def connect_from_labelled_pod(nonce: str) -> str:
    """Ground truth from a pod with the egress label (`nonce`: unique per invocation, unused)."""
    del nonce
    return _connect()


@control_env.task(retries=0)
async def connect_from_control_pod(nonce: str) -> str:
    """Ground truth control from a pod without it (`nonce`: unique per invocation, unused)."""
    del nonce
    return _connect()


@labelled_env.task(retries=0)
async def run_sealed_role_pod(relay: str, claim: str, sources: str) -> int:
    """Run the probe's role pod: what `agent.run_sealed_role_pod` runs, on modules from `sources`."""
    import importlib
    import tempfile

    root = Path(tempfile.mkdtemp())
    package = root / "flyte_agent_factory"
    package.mkdir()
    (package / "__init__.py").write_text("")
    for name, text in json.loads(sources).items():
        (package / f"{name}.py").write_text(text)
    sys.path.insert(0, str(root))
    entry = importlib.import_module("flyte_agent_factory._seal_pod_entry")
    return int(await entry.main(relay, claim))


async def submit(task: Any, *args: Any) -> Any:
    """Run `task` as a child action: spot with a bounded queue, then on demand with the bound cleared."""
    try:
        return await task.override(
            interruptible=True, timeout=flyte.Timeout(max_queued_time=QUEUE_BOUND)
        ).aio(*args)
    except flyte.errors.MaxQueuedTimeExceededError:
        return await task.override(interruptible=False, timeout=flyte.Timeout()).aio(*args)


class ChildActionLauncher:
    """`_seal_task.ChildActionLauncher` on this script's pod task (see the comment above `labelled_env`)."""

    async def launch(self, relay_url: str, claim: str) -> _seal_channel.LaunchHandle:
        """Submit the pod as a child action."""
        return _seal_channel.ChildActionHandle(
            asyncio.ensure_future(submit(run_sealed_role_pod, relay_url, claim, _read_entry_sources()))
        )


class Rows:
    """A timeline that records its rows, as the probe's `_Timeline` protocol asks."""

    def __init__(self) -> None:
        """Start with no rows."""
        self.rows: list[tuple[str, str]] = []

    def row(self, icon: str, text: str) -> None:
        """Keep the row."""
        self.rows.append((icon, text))


def _check(checks: list[dict[str, Any]], name: str, ok: bool, detail: str = "") -> bool:
    """Record one assertion of this test in `checks` (printed as it goes) and return whether it held."""
    checks.append({"name": name, "ok": ok, "detail": detail})
    print(f"{'ok  ' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}", flush=True)
    return ok


def _facts_hold(checks: list[dict[str, Any]], pod_checks: list[dict[str, Any]]) -> None:
    """Assert the pod facts that do not depend on a NetworkPolicy, from the probe pod's own self-check."""
    by_name = {c["name"]: c for c in pod_checks}
    for name in (
        "PID 1 environment read",
        "no secret env names",
        "no secret values",
        "no service account token",
    ):
        found = by_name.get(name)
        _check(checks, f"pod fact: {name}", bool(found and found["ok"]), str(found and found["detail"]))
    identity = by_name.get("identity")
    _check(checks, "pod fact: identity read from the metadata server", bool(identity and identity["ok"]),
           str(identity and identity["detail"]))  # fmt: skip


def _check_spec_is_admissible(checks: list[dict[str, Any]]) -> None:
    shape = _build_shape()
    violations = _seal_pod_spec.admissible(_seal_pod_spec.build_role_pod_spec(shape), shape)
    _check(checks, "L4 the pod spec is admissible (PSS baseline)", not violations, "; ".join(violations))


async def run(checks: list[dict[str, Any]]) -> dict[str, Any]:
    """Run L1 and L2, then the branch of the table that the verdict selects; return the evidence."""
    # Imported here, on the submitting side only: `_factory_status` reads the deployment profile when it is
    # imported, which the role pod (this module is imported there too) does not have.
    from flyte_agent_factory import _factory_status

    evidence: dict[str, Any] = {}
    nonce = secrets.token_hex(8)  # fresh actions, never a result recorded by an earlier invocation
    labelled, control = await asyncio.gather(
        submit(connect_from_labelled_pod, nonce), submit(connect_from_control_pod, nonce)
    )
    evidence["ground_truth"] = {
        "target": "%s:%d" % TARGET,
        "nonce": nonce,
        "labelled": labelled,
        "control": control,
    }
    if not _check(checks, "L1 control reaches the target", control == "connected", control):
        return evidence  # a blocked connect proves nothing when the unlabelled pod cannot connect either
    truth = "not-enforced" if labelled == "connected" else "enforced"
    _check(checks, "L1 ground truth", True, f"labelled pod: {labelled}")
    evidence["ground_truth"]["verdict"] = truth

    # A canary where the probe looks for secrets: a value the harness holds that no pod may.
    os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "canary-" + secrets.token_hex(16)
    probe = _seal_probe.SealProbe(launcher=ChildActionLauncher())
    rows = Rows()
    result = await probe.get_verdict(timeline=rows, force=True)
    evidence["probe"] = {"verdict": result.verdict, "reason": result.reason, "checks": list(result.checks)}
    _check(checks, "L2 verdict == ground truth", result.verdict == truth, f"{result.verdict} vs {truth}")
    _check_spec_is_admissible(checks)  # the spec is what we ship whatever the cluster enforces

    if result.verdict == "not-enforced" and truth == "not-enforced":
        try:
            await probe.require(rows)
            refused = False
        except _seal_selfcheck.SealUnavailable as exc:
            refused = exc.reason == result.reason
        _check(checks, "require() raises with the reason", refused, result.reason)
        row = f"seal: not enforced - {result.reason}; sealed roles refused"
        _check(checks, "timeline row carries the reason", ("🛑", row) in rows.rows, row)
        carried = _factory_status.report_seal_fields({"seal": probe.read_last_report()})["seal"]
        _check(
            checks,
            "report seal field carries it",
            bool(carried) and carried["verdict"] == "not-enforced" and carried["reason"] == result.reason,
            json.dumps(carried),
        )
        _facts_hold(checks, list(result.checks))
    elif result.enforced and truth == "enforced":
        failed = [c["name"] for c in result.checks if not c["ok"]]
        _check(checks, "L3 every self-check passed", not failed, ", ".join(failed))
    return evidence


#: What the evidence vouches for: the seal's code and this probe. Uncommitted changes to them would make
#: the recorded `commit` a lie about what ran.
_EVIDENCE_PATHS = ("src/flyte_agent_factory/_seal_*.py", "ops/probes/")


def _run_git(*args: str) -> str:
    # `check=True`: an empty answer must never be recorded as a commit.
    done = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
    )
    return done.stdout.strip()


def _read_commit() -> str:
    return _run_git("rev-parse", "HEAD")


def _read_dirty_status() -> str:
    """Return `git status --porcelain` for the paths the evidence vouches for: empty when committed."""
    return _run_git("status", "--porcelain", "--", *_EVIDENCE_PATHS)


def main(argv: list[str] | None = None) -> int:
    """Run the live test and write the evidence; see the module docstring for the exit status."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("--out", type=Path, help="write the evidence JSON here")
    parser.add_argument(
        "--write-evidence", action="store_true", help=f"write the tracked evidence file, {DEFAULT_OUT}"
    )
    args = parser.parse_args(argv)
    if not os.environ.get("FLYTE_INTERNAL_IMAGE"):
        print(
            "seal_pod: FLYTE_INTERNAL_IMAGE is not set; the test reuses the slot's own image (images must "
            "already exist), so run it from inside a slot",
            file=sys.stderr,
        )
        return 2
    if args.write_evidence and _read_dirty_status():
        print(
            "seal_pod: refusing --write-evidence: uncommitted changes in the seal code or ops/probes/; "
            "commit them first, so the evidence names the commit it ran",
            file=sys.stderr,
        )
        return 2
    try:
        child.attach()
    except FileNotFoundError as exc:
        print(f"seal_pod: cannot attach: {exc}", file=sys.stderr)
        return 2
    # A run that selects no profile (a CI checkout) gets the shareable OSS example: what is read of it here is
    # its `[seal]` section, which the example leaves at the defaults.
    if _profile.current() is None:
        os.environ[_profile.PROFILE_ENV] = "oss-example"
    checks: list[dict[str, Any]] = []
    started = time.monotonic()
    evidence: dict[str, Any] = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "commit": _read_commit(),
    }
    evidence["image"] = shareable_image(_IMAGE)
    try:
        evidence |= asyncio.run(run(checks))
    except Exception as exc:
        # Whatever broke the run is the evidence: it is written, then the run fails with the error itself.
        _check(checks, "the test ran to the end", False, f"{type(exc).__name__}: {exc}")
        _write_evidence(args, evidence, checks, started)
        raise
    return 0 if _write_evidence(args, evidence, checks, started) else 1


def _write_evidence(
    args: argparse.Namespace, evidence: dict[str, Any], checks: list[dict[str, Any]], started: float
) -> bool:
    """Write the evidence JSON (to `--out`, the tracked file with `--write-evidence`, else a temp file).

    Returns whether every check passed.
    """
    evidence["checks"] = checks
    evidence["passed"] = bool(checks) and all(c["ok"] for c in checks)
    evidence["wall_s"] = round(time.monotonic() - started, 1)
    if args.out is None and args.write_evidence:
        args.out = DEFAULT_OUT
    elif args.out is None:
        args.out = Path(tempfile.mkdtemp(prefix="seal-pod-evidence-")) / "seal-pod.json"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(evidence, indent=2) + "\n")
    print(f"seal_pod: {'passed' if evidence['passed'] else 'FAILED'}; evidence in {args.out}")
    return bool(evidence["passed"])


if __name__ == "__main__":
    sys.exit(main())
