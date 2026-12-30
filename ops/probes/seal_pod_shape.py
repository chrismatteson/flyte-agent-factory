"""Prove a child action with the sealed role pod template (`_seal_pod_spec.build_role_template`) runs.

    uv run python ops/probes/seal_pod_shape.py [--out docs/test-lanes-evidence/seal-pod-shape.json]

Run from inside a slot (it attaches to the slot's run, `flyte_agent_factory.child.attach`) with CPU only. It
submits one task on `$FLYTE_INTERNAL_IMAGE` with the role pod template, on spot with a bounded queue and then
on-demand (DESIGN.md), and the task reports what the pod looks like from inside: whether the service account
token is mounted, `id`, the names (never the values) of the environment variables, `/etc/resolv.conf`,
`/etc/hosts`, and the kernel's view of the container's capabilities, seccomp mode and no-new-privileges.
The output is evidence of which pod-template fields the Flyte backend honours: `automountServiceAccountToken`,
`dnsPolicy`/`dnsConfig`, `hostAliases`, the security contexts and the label. It checks no NetworkPolicy
(there is none to check here); the live test `ops/probes/seal_pod.py` does that.

Exit status: 0 when the pod ran, 1 when it did not (the error is in the output file), 2 when it cannot
attach or FLYTE_INTERNAL_IMAGE (the slot's image, which the probe pod reuses) is unset.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import flyte
import flyte.errors

# Run under `uv run`, which does not install this project (`package = false`): without this the import
# below fails with ModuleNotFoundError (as in ops/bootstrap.py).
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT = ROOT / "docs/test-lanes-evidence/seal-pod-shape.json"
QUEUE_BOUND = timedelta(minutes=5)

#: Flyte runs the task from the pickled code bundle of this script. The slot image has no `kubernetes`
#: (the sealed role image, `agent_image()`, does) and an engine copy that predates `_seal_pod_spec`, so the
#: pod must import neither: the submitting side builds the template, and `_SubmitOnlyTemplate` pickles
#: without its spec.
IN_POD = not (Path(__file__).resolve().parents[2] / "src/flyte_agent_factory/_seal_pod_spec.py").is_file()
#: `--dns` is read from the environment here because the template is fixed when this module is imported.
DNS = os.environ.get("SEAL_PROBE_DNS", "none")
if not IN_POD:
    from flyte_agent_factory import _seal_pod_spec, child

    SHAPE = _seal_pod_spec.PodShape(dns=DNS)


def shareable_image(image: str | None) -> str | None:
    """Return the image reference with its registry owner replaced by `<owner>`, as evidence records it.

    Evidence is published with the engine, and the owner path (`docker.io/<user>/...`) names the person
    who built the slot image. The registry, repository and tag stay, so the record still says which
    build ran.
    """
    if not image:
        return image
    parts = image.split("/")
    if len(parts) >= 3:
        return "/".join([parts[0], "<owner>", parts[-1]])
    if len(parts) == 2 and not any(c in parts[0] for c in ".:") and parts[0] != "localhost":
        return "/".join(["<owner>", parts[1]])
    return image


class _SubmitOnlyTemplate(flyte.PodTemplate):
    """The role pod template, pickled as a spec-less `PodTemplate`: only the submitting side reads it."""

    def __reduce__(self) -> tuple[Any, tuple[Any, ...]]:
        return flyte.PodTemplate, (None, self.primary_container_name, dict(self.labels or {}))

    def __copy__(self) -> "_SubmitOnlyTemplate":
        # `copy` would go through `__reduce__` and lose the spec the submitting side needs.
        return _SubmitOnlyTemplate(self.pod_spec, self.primary_container_name, dict(self.labels or {}))

    def __deepcopy__(self, memo: dict[int, Any]) -> "_SubmitOnlyTemplate":
        return self.__copy__()


def _build_plain_template() -> flyte.PodTemplate:
    template = _seal_pod_spec.build_role_template(SHAPE)
    return _SubmitOnlyTemplate(
        pod_spec=template.pod_spec,
        primary_container_name=template.primary_container_name,
        labels=dict(template.labels or {}),
    )


env = flyte.TaskEnvironment(
    name="seal-pod-shape-probe-v6",
    image=os.environ.get("FLYTE_INTERNAL_IMAGE") or None,  # `main` refuses to run without it
    resources=flyte.Resources(cpu=1, memory="1Gi"),
    secrets=[],
    env_vars={"SEAL_PROBE_IN_POD": "1"},
    pod_template=None if IN_POD else _build_plain_template(),
)


def _read(path: str) -> str:
    try:
        with open(path) as handle:
            return handle.read()
    except OSError as exc:
        return f"<unreadable: {exc.strerror}>"


@env.task(retries=0)
async def inspect_pod() -> str:
    """Return the pod's own view of its shape; stdlib only, and no environment value is read out."""
    token_dir = "/var/run/secrets/kubernetes.io/serviceaccount"
    status = dict(line.split(":\t", 1) for line in _read("/proc/self/status").splitlines() if ":\t" in line)
    report = {
        "service_account_dir_exists": os.path.isdir(token_dir),
        "service_account_dir": sorted(os.listdir(token_dir)) if os.path.isdir(token_dir) else None,
        # Read in-process rather than by running `id`: no child process, so nothing to time-bound.
        "id": f"uid={os.getuid()} gid={os.getgid()} groups={','.join(map(str, os.getgroups()))}",
        "env_names": sorted(os.environ),
        "resolv_conf": _read("/etc/resolv.conf"),
        "hosts": _read("/etc/hosts"),
        "proc_status": {
            k: status.get(k) for k in ("Uid", "Gid", "CapEff", "CapBnd", "NoNewPrivs", "Seccomp")
        },
    }
    # JSON text: Flyte will not carry a `None` inside a returned dict.
    return json.dumps(report)


async def run() -> dict[str, Any]:
    """Submit `inspect_pod` on spot, falling back to on-demand when the queue bound passes."""
    try:
        out = await inspect_pod.override(
            interruptible=True, timeout=flyte.Timeout(max_queued_time=QUEUE_BOUND)
        ).aio()
    except flyte.errors.MaxQueuedTimeExceededError:
        out = await inspect_pod.override(interruptible=False, timeout=flyte.Timeout()).aio()
    shape: dict[str, Any] = json.loads(out)
    return shape


def main(argv: list[str] | None = None) -> int:
    """Run the probe and write the evidence; see the module docstring for the exit status."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="where to write the evidence JSON")
    parser.add_argument(
        "--dns", choices=("none", "cluster"), default="none", help="the [seal] dns value to try"
    )
    args = parser.parse_args(argv)
    if not os.environ.get("FLYTE_INTERNAL_IMAGE"):
        print(
            "seal_pod_shape: FLYTE_INTERNAL_IMAGE is not set; the probe reuses the slot's own image "
            "(images must already exist), so run it from inside a slot",
            file=sys.stderr,
        )
        return 2
    if args.dns != DNS:
        # The module-level template was built from the environment: start over with it set.
        os.environ["SEAL_PROBE_DNS"] = args.dns
        os.execv(sys.executable, [sys.executable, *sys.argv])
    try:
        child.attach()
    except FileNotFoundError as exc:
        print(f"seal_pod_shape: cannot attach: {exc}", file=sys.stderr)
        return 2
    requested = _seal_pod_spec.build_role_pod_spec(SHAPE)
    evidence: dict[str, Any] = {
        "dns": DNS,
        "requested": requested,
        "image": shareable_image(os.environ.get("FLYTE_INTERNAL_IMAGE")),
    }
    try:
        evidence["observed"] = asyncio.run(run())
    except (RuntimeError, OSError) as exc:  # a backend refusal (flyte.errors) is evidence
        evidence["error"] = f"{type(exc).__name__}: {exc}"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(evidence, indent=2) + "\n")
    print(json.dumps(evidence, indent=2))
    return 0 if "observed" in evidence else 1


if __name__ == "__main__":
    sys.exit(main())
