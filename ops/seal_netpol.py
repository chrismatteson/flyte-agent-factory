"""Print the NetworkPolicy that enforces the sealed-role egress label, for a profile's `[seal]` table.

`python ops/seal_netpol.py [--profile NAME_OR_PATH] [--namespace NS] | kubectl apply -f -`

Without `--profile` it renders the defaults, which is what `docs/seal/networkpolicy-gke.yaml` holds (a test
keeps the two equal). `--namespace` overrides `[seal] namespace`. docs/k8s-native-seal-cluster.md says
what else the cluster needs.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Run under `uv run`, which does not install this project (`package = false`), as in ops/deploy_as_key.py.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from flyte_agent_factory import _profile, _profile_policy, _seal_netpol, _seal_pod_spec


def main(argv: list[str] | None = None) -> int:
    """Print the policy; return 2, with nothing on stdout, for an unreadable profile or a bad namespace."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--profile", help="profile name (profiles/<name>.toml) or path; default: [seal] defaults"
    )
    parser.add_argument(
        "--namespace", help="namespace to apply it in (default: the profile's [seal] namespace)"
    )
    args = parser.parse_args(argv)
    try:
        profile = _profile.load(args.profile) if args.profile else None
    except _profile.ProfileError as exc:
        print(f"seal_netpol: {exc}", file=sys.stderr)
        return 2
    shape = _seal_pod_spec.build_shape_from_profile(profile)
    namespace = shape.namespace if args.namespace is None else args.namespace
    if not _profile_policy.valid_namespace(namespace):
        print(f"seal_netpol: --namespace must be a DNS-1123 label, got {namespace!r}", file=sys.stderr)
        return 2
    policy = _seal_netpol.render(shape, namespace)
    sys.stdout.write(_seal_netpol.dump_yaml(policy))
    return 0


if __name__ == "__main__":
    sys.exit(main())
