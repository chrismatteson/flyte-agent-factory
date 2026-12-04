"""Live evidence for #128: a >128 KiB standards bundle reaches a real pod inside Flyte's code bundle.

Run from projects/standards-transport inside a factory session (it attaches to the session's run):

    PYTHONPATH=src:. .venv/bin/python docs/standards-transport-evidence/live_code_bundle.py

Here: capture a ~2.4 MB incompressible standards set, stage its bundle the way a deploy does, build and upload
the code bundle with Flyte's own `build_code_bundle` (the code `flyte.deploy` uses, `include` = the staged
file). There: a child action of this run downloads and unpacks that bundle with Flyte's own `download_bundle`,
then a fresh process with only `AGENT_FACTORY_PROFILE_TOML` (no cache, no workspace standards) reads the
standards through `Profile.captured_standards()` and reports their sha256. The two hashes must match.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

import flyte
from flyte._code_bundle import build_code_bundle

from flyte_agent_factory import _profile, _standards_bundle
from flyte_agent_factory.child import attach

HERE = Path(__file__).resolve().parents[2]
TEMPLATE = HERE / "src/flyte_agent_factory/_assets/workspace_template/standards"
WORK = HERE / "tests/profiles/work.toml"
#: How long the child may wait for a spot node before it runs on-demand (DESIGN.md: always bound the queue).
QUEUE_BOUND = timedelta(minutes=5)


def write_standards_dir(parent: Path, megabytes_of_hex: float) -> Path:
    """Write the template's engineering and security, each with a random-hex rule, and return the dir."""
    directory = parent / "standards"
    directory.mkdir()
    for name in ("engineering", "security"):
        filler = secrets.token_hex(int(megabytes_of_hex * 1_000_000 / 2))
        rule = f"\n## FILLER-{name.upper()} SHOULD\nWhy: bulk.\nCheck: none.\nEnforced: judgement\n{filler}\n"
        (directory / f"{name}.md").write_text((TEMPLATE / f"{name}.md").read_text() + rule)
    return directory


def build_profile(directory: Path) -> _profile.Profile:
    """Return the work profile with its standards taken from `directory`."""
    return _profile.parse(WORK.read_text() + f'\n[standards]\ndir = "{directory}"\n', str(WORK))


env = flyte.TaskEnvironment(
    name="standards-transport-live",
    image=os.environ["FLYTE_INTERNAL_IMAGE"],
    resources=flyte.Resources(cpu=1, memory="1Gi"),
)


def hash_files(files: dict[str, str]) -> str:
    """Return the sha256 of `files`, the same way in the pod and here."""
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


@env.task
async def read_in_pod(tgz: str, version: str, profile_text: str) -> str:
    """In a child pod: extract the code bundle, then read the standards as a pod would; report what it got."""
    import subprocess

    from flyte._code_bundle.bundle import download_bundle
    from flyte.models import CodeBundle

    dest = Path(tempfile.mkdtemp(prefix="bundle-"))
    await download_bundle(CodeBundle(computed_version=version, destination=str(dest), tgz=tgz))
    empty = Path(tempfile.mkdtemp(prefix="empty-"))
    code = (
        "import hashlib, json\n"
        "from flyte_agent_factory import _profile, _standards_bundle\n"
        "files = _profile.current().captured_standards()\n"
        "print(json.dumps({'module': _standards_bundle.__file__, 'files': len(files),"
        " 'bytes': sum(len(t) for t in files.values()),"
        " 'sha256': hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()}))\n"
    )
    run = subprocess.run(
        [sys.executable, "-c", code],
        env={
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(dest),
            "HOME": str(empty),
            "XDG_CACHE_HOME": str(empty),
            "TMPDIR": str(empty),
            "AGENT_FACTORY_PROFILE_TOML": profile_text,
        },
        cwd=dest,
        capture_output=True,
        text=True,
        timeout=300,
    )
    where = f"exit={run.returncode} pod={os.uname().nodename} env_bytes={len(profile_text)}"
    return f"{where}\n{run.stdout}{run.stderr[-3000:]}"


async def main() -> None:
    """Build a real code bundle holding a >128 KiB staged bundle and check a child pod reads it intact."""
    attach()
    work = Path(tempfile.mkdtemp(prefix="standards-live-"))
    profile = build_profile(write_standards_dir(work, megabytes_of_hex=1.2))
    files = profile.captured_standards()
    text = profile.deployment_text()
    digest = profile.resolve_bundle_digest()
    src = HERE / "src"
    with _standards_bundle.stage_bundles(src, [digest]):
        staged = _standards_bundle.find_staging_dir(src) / (digest.removeprefix("sha256:") + ".bundle")
        encoded = staged.stat().st_size
        bundle = await build_code_bundle(
            src, copy_style="loaded_modules", additional_files=(str(staged),), skip_cache=True
        )
    assert bundle.tgz and bundle.computed_version  # a real (not dry-run) bundle has both
    print(f"here: files={len(files)} bytes={sum(len(t) for t in files.values())} sha256={hash_files(files)}")
    print(f"here: encoded bundle {encoded} bytes (> 128 KiB: {encoded > 128 * 1024})")
    print(f"here: profile text {len(text)} bytes")
    # Only the object name: the storage location names the deployment's bucket, which is not for the log.
    print(f"here: code bundle .../{bundle.tgz.rsplit('/', 1)[-1]} version {bundle.computed_version}")
    args = (bundle.tgz, bundle.computed_version, text)
    try:
        report = await read_in_pod.override(
            interruptible=True, timeout=flyte.Timeout(max_queued_time=QUEUE_BOUND)
        ).aio(*args)
    except flyte.errors.MaxQueuedTimeExceededError:
        report = await read_in_pod.override(interruptible=False, timeout=flyte.Timeout()).aio(*args)
    print("pod:", report)


if __name__ == "__main__":
    asyncio.run(main())
