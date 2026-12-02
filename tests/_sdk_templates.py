"""Wire `TaskTemplate`s made by the installed Flyte SDK's own serializer, the shape the controllers submit."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import flyte
from flyte._internal.runtime.task_serde import translate_task_to_wire
from flyte.models import SerializationContext
from flyteidl2.common import phase_pb2  # type: ignore[import-untyped]  # no py.typed marker
from flyteidl2.workflow import run_definition_pb2  # type: ignore[import-untyped]  # no py.typed marker
from kubernetes.client import V1Container, V1PodSpec, V1ResourceRequirements, V1Toleration

_made = 0


def serialize_task(**environment: Any) -> Any:
    """Return the wire template the SDK makes for a one-line task in an environment with these settings."""
    global _made
    _made += 1
    env = flyte.TaskEnvironment(name=f"sdk-template-{_made}", image="python:3.12", **environment)

    @env.task
    async def echo(x: int) -> int:
        return x

    context = SerializationContext(
        version="v1", project="p", domain="d", org="o", root_dir=Path(__file__).parent
    )
    return translate_task_to_wire(echo, context).task_template


def tolerate_gpu_taint() -> flyte.PodTemplate:
    """A pod template that only tolerates a GPU taint: the SDK then moves the task's resources into it."""
    toleration = V1Toleration(key="nvidia.com/gpu", operator="Exists", effect="NoSchedule")
    return flyte.PodTemplate(
        pod_spec=V1PodSpec(containers=[V1Container(name="primary")], tolerations=[toleration])
    )


def ask_in_pod_spec(key: str, value: str = "1") -> flyte.PodTemplate:
    """A pod template whose primary container itself limits `key` (a vendor GPU resource, say)."""
    resources = V1ResourceRequirements(limits={key: value})
    return flyte.PodTemplate(
        primary_container_name="primary",
        pod_spec=V1PodSpec(containers=[V1Container(name="primary", resources=resources)]),
    )


def wrap_in_details(template: Any) -> run_definition_pb2.ActionDetails:
    """`ActionDetails` for a running child of this template, as the supervisor reads them."""
    details = run_definition_pb2.ActionDetails()
    details.task.task_template.CopyFrom(template)
    details.status.phase = phase_pb2.ActionPhase.ACTION_PHASE_RUNNING
    return details
