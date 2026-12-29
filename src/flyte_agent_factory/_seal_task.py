"""The sealed role pod's task and the launcher that submits it (docs/seal-pod-design.md).

`agent` re-exports `sealed_env` and `run_sealed_role_pod`; importing this module installs the production
launcher on `_seal_role`, so every sealed role started from a task of this package runs in a child action of
that task.
"""

from __future__ import annotations

import asyncio

import flyte
import flyte.errors

from flyte_agent_factory import (
    _profile_oss,
    _resources,
    _reviewer,
    _seal_channel,
    _seal_pod_spec,
    _seal_role,
    _session_config,
)
from flyte_agent_factory._images import agent_image

# A sealed role's engine runs in a pod of its own (docs/seal-pod-design.md): no Flyte secret, no service
# account token, the egress label the NetworkPolicy selects. `env_vars` carry no credential (OSS needs none).
sealed_env = flyte.TaskEnvironment(
    name="agent-factory-sealed",
    image=agent_image(),
    # Reached lazily by `run_sealed_role_pod`, so not in the bundle's import closure.
    include=("_seal_pod_entry.py", "_seal_selfcheck.py", "_seal_channel.py"),
    resources=_resources.for_component(_session_config._PROFILE, "subagent").to_flyte(),
    secrets=[],
    env_vars={"PYTHONUNBUFFERED": "1", **_profile_oss.endpoint_env_and_kind()},
    pod_template=_seal_pod_spec.build_role_template(
        _seal_pod_spec.build_shape_from_profile(_session_config._PROFILE)
    ),
)


# `retries=0`: a platform retry would only meet a burnt claim.
@sealed_env.task(retries=0)
async def run_sealed_role_pod(relay: str, claim: str) -> int:
    """Run the inside of a sealed role: dial the relay at `relay`, claim the role with `claim`, serve it.

    Returns the entry's exit code (`_seal_pod_entry`: 0, 86 not enforced, 87 relay lost, 88 claim refused).
    """
    from flyte_agent_factory import _seal_pod_entry  # lazily: written beside this task, and stdlib only

    return await _seal_pod_entry.main(relay, claim)


class ChildActionLauncher:
    """The production `_seal_channel.Launcher`: each role pod is a child action of the calling task.

    Spot first with a bounded queue, then on demand with the bound cleared (DESIGN.md), like every other
    child action. The action is awaited in a task: `wait` returns the entry's exit status and `cancel`
    aborts the child action.
    """

    async def launch(self, relay_url: str, claim: str) -> _seal_channel.LaunchHandle:
        return ChildActionHandle(asyncio.ensure_future(self._run(relay_url, claim)))

    @staticmethod
    async def _run(relay_url: str, claim: str) -> int:
        try:
            spot = run_sealed_role_pod.override(
                interruptible=True, timeout=flyte.Timeout(max_queued_time=_SEALED_QUEUE_BOUND)
            )
            return int(await spot.aio(relay_url, claim))
        except flyte.errors.MaxQueuedTimeExceededError:
            on_demand = run_sealed_role_pod.override(interruptible=False, timeout=flyte.Timeout())
            return int(await on_demand.aio(relay_url, claim))


#: Re-exported: the handle lives beside the `LaunchHandle` protocol it implements.
ChildActionHandle = _seal_channel.ChildActionHandle


#: How long a role pod may wait for capacity on each pool before the next is tried: a reviewer's bound.
_SEALED_QUEUE_BOUND = _reviewer._REVIEWER_QUEUE_BOUND
_seal_role.launcher = ChildActionLauncher()
