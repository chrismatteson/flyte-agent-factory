"""Named top-level runs of the dynamically constructed lane task.

The caller persists the entire binding in a shared, durable write-once claim store,
keeps the referenced objects immutable, and supplies a revision that identifies the
lane implementation. All writers to the run namespace must honor the same claims.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, replace
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

from flyte_agent_factory._lane_remote import Claims, FlyteBackend

#: Hex characters of a lane task's version: 128 bits, within the 63 Flyte allows a task version.
VERSION_CHARS = 32


class BindingMismatch(RuntimeError):
    """A remote run or its configuration differs from its durable binding."""


@dataclass(frozen=True)
class LaneBinding:
    """Everything needed to reconstruct one dynamic lane submission."""

    project: str
    domain: str
    cpus: int
    interruptible: bool
    runtime_seconds: int
    image: str
    profile: str
    revision: str
    tree_uri: str
    history_uri: str
    pytest_args: str
    mode: str
    org: str = ""
    definition_fingerprint: str = ""

    def __post_init__(self) -> None:
        if not all(isinstance(v, str) and v for v in (self.project, self.domain, self.image, self.revision)):
            raise ValueError("namespace, image and lane revision are required")
        if (
            type(self.cpus) is not int
            or self.cpus < 1
            or type(self.runtime_seconds) is not int
            or self.runtime_seconds < 1
        ):
            raise ValueError("invalid lane resources or runtime")
        if (
            type(self.interruptible) is not bool
            or not isinstance(self.profile, str)
            or not isinstance(self.org, str)
        ):
            raise ValueError("invalid lane configuration")
        for uri in (self.tree_uri, self.history_uri):
            if not isinstance(uri, str) or not urlsplit(uri).scheme or urlsplit(uri).scheme == "file":
                raise ValueError("lane files require stable remote URIs")
        try:
            args = json.loads(self.pytest_args)
        except (ValueError, TypeError) as exc:
            raise ValueError("pytest_args must be a JSON list of strings") from exc
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise ValueError("pytest_args must be a JSON list of strings")
        if self.mode not in {"pytest", "command"}:
            raise ValueError("invalid lane mode")

    @property
    def task_name(self) -> str:
        from flyte_agent_factory._slow_lane import _name_task

        return _name_task(self.cpus, self.interruptible, timedelta(seconds=self.runtime_seconds))[0]

    def serialize(self, name: str) -> str:
        if not name:
            raise ValueError("a stable run name is required")
        lane = asdict(self)
        if not self.definition_fingerprint:
            del lane["definition_fingerprint"]
        return json.dumps({"name": name, "lane": lane}, sort_keys=True, separators=(",", ":"))

    def capture_definition(self) -> LaneBinding:
        """Capture the current task definition for a new durable binding."""
        _check_configuration(self)
        fingerprint = _fingerprint_definition(_make_task(self))
        if self.definition_fingerprint and self.definition_fingerprint != fingerprint:
            raise BindingMismatch("lane definition changed since the binding was created")
        return replace(self, definition_fingerprint=fingerprint)

    def bind_attempt(
        self, *, cpus: int, interruptible: bool, runtime_seconds: int, pytest_args: str
    ) -> LaneBinding:
        """Construct a binding for an attempt from this frozen binding."""
        if not self.definition_fingerprint:
            raise BindingMismatch("source binding has no definition fingerprint")
        self.capture_definition()
        # A retry can change the task definition; never carry the source fingerprint forward.
        return replace(
            self,
            cpus=cpus,
            interruptible=interruptible,
            runtime_seconds=runtime_seconds,
            pytest_args=pytest_args,
            definition_fingerprint="",
        ).capture_definition()

    def compute_version(self, name: str) -> str:
        # Flyte refuses a task version over 63 characters (`action.task.id.version`); a full SHA-256 is 64.
        return hashlib.sha256(self.serialize(name).encode()).hexdigest()[:VERSION_CHARS]


def _check_namespace(binding: LaneBinding) -> None:
    from flyte._initialize import get_init_config

    config = get_init_config()
    if (config.org or "", config.project, config.domain) != (binding.org, binding.project, binding.domain):
        raise BindingMismatch("Flyte initialized in a different namespace")


def _check_configuration(binding: LaneBinding) -> None:
    from flyte_agent_factory._resources import PROFILE_TOML_ENV

    if (os.environ.get("FLYTE_INTERNAL_IMAGE", "auto"), os.environ.get(PROFILE_TOML_ENV, "")) != (
        binding.image,
        binding.profile,
    ):
        raise BindingMismatch("lane configuration changed since the binding was created")


def _make_task(binding: LaneBinding) -> Any:
    from flyte_agent_factory._slow_lane import make_lane_task

    # The cache key omits image and profile, which can change between invocations.
    return make_lane_task.__wrapped__(
        binding.cpus, binding.interruptible, timedelta(seconds=binding.runtime_seconds)
    )


def _fingerprint_definition(task: Any) -> str:
    # ContainerTask has no complete public serialization independent of a Flyte
    # serialization context. These SDK fields describe the lane we construct;
    # image references (including tags and auto) do not identify image bytes.
    def name_types(values: dict[str, type]) -> dict[str, str]:
        return {name: f"{value.__module__}.{value.__qualname__}" for name, value in values.items()}

    def count_microseconds(value: timedelta | None) -> int | None:
        return None if value is None else value // timedelta(microseconds=1)

    timeout = task.timeout
    definition = {
        "command": task._cmd,
        "arguments": task._args,
        "inputs": name_types(task._inputs or {}),
        "outputs": name_types(task._outputs or {}),
        "resources": asdict(task.resources),
        "interruptible": task.interruptible,
        "timeout": {
            key: count_microseconds(getattr(timeout, key)) for key in ("max_runtime", "max_queued_time")
        },
        "deadline": str(timeout.deadline) if timeout.deadline else None,
        "image": asdict(task._image),
        "input_data_dir": str(task._input_data_dir),
        "output_data_dir": str(task._output_data_dir),
        "metadata_format": task._metadata_format,
        "file_input_layout": task._file_input_layout,
        "data_loading": task._data_loading,
    }
    encoded = json.dumps(definition, sort_keys=True, separators=(",", ":"))
    return "v1:" + hashlib.sha256(encoded.encode()).hexdigest()


class DynamicLaneBackend(FlyteBackend):
    """Recover a dynamic lane using a complete durable submission claim."""

    claims: Claims

    def __init__(self, binding: LaneBinding, claims: Claims) -> None:
        self.binding = binding
        self.claims = claims
        # Names whose claim this backend has seen match its binding. Claims are write-once, so the
        # proof holds for the backend's life and a repeat poll needs no state-store fetch.
        self._claimed: set[str] = set()

    async def _check_claim(self, name: str) -> None:
        if name in self._claimed:
            return
        expected = self.binding.serialize(name)
        if await self.claims.read(name, fresh=False) != expected and await self.claims.read(name) != expected:
            raise BindingMismatch("run does not have the expected submission claim")
        self._claimed.add(name)

    async def prepare(self, name: str) -> None:
        """Do the claim check's state-store reads now, so the controller can do them outside a call's cap.

        A claim that does not match is left for the operation itself to refuse (a missing one is how
        `lookup` learns the child was never created), so this never raises `BindingMismatch`.
        """
        try:
            await self._check_claim(name)
        except BindingMismatch:
            pass

    async def _check_owned(self, name: str, run: Any) -> None:
        from flyte.io import File

        await self._check_claim(name)
        details = await run.details.aio()
        task = details.action_details.pb2.metadata.task.id
        inputs = dict(await run.inputs.aio())
        # OSS Flyte has no organizations: it reports a task's org as "" while the client initializes as
        # "local". An empty org is the server having none, not another tenant's; a named one must match.
        if (task.org or self.binding.org, task.project, task.domain, task.name, task.version) != (
            self.binding.org,
            self.binding.project,
            self.binding.domain,
            self.binding.task_name,
            self.binding.compute_version(name),
        ):
            raise BindingMismatch("run task does not match its claim")
        if set(inputs) != {"tree", "history", "pytest_args", "mode"}:
            raise BindingMismatch("run inputs do not match its claim")
        if not isinstance(inputs["tree"], File) or not isinstance(inputs["history"], File):
            raise BindingMismatch("run file inputs do not match its claim")
        if (inputs["tree"].path, inputs["history"].path, inputs["pytest_args"], inputs["mode"]) != (
            self.binding.tree_uri,
            self.binding.history_uri,
            self.binding.pytest_args,
            self.binding.mode,
        ):
            raise BindingMismatch("run inputs do not match its claim")

    async def _get(self, name: str) -> Any:
        from flyte import remote

        _check_namespace(self.binding)
        run = await remote.Run.get.aio(name=name)
        await self._check_owned(name, run)
        return run

    async def submit(self, name: str) -> None:
        import flyte
        from flyte.io import File

        _check_namespace(self.binding)
        _check_configuration(self.binding)
        task = _make_task(self.binding)
        if not self.binding.definition_fingerprint or (
            _fingerprint_definition(task) != self.binding.definition_fingerprint
        ):
            raise BindingMismatch("lane definition changed or fingerprint is missing")
        if not await self.claims.claim(name, self.binding.serialize(name)):
            if await self.claims.read(name) != self.binding.serialize(name):
                raise BindingMismatch("run does not have the expected submission claim")
            return
        # The lane is a raw container: its inputs carry the tree, so no code bundle. The SDK's default
        # (`loaded_modules`) bundles this process's modules found under the init's `root_dir`, the cwd: a
        # workspace project's folder, which holds none of the engine's, so it failed with "No files found to
        # bundle" (#190). `none` needs the explicit version, which identifies the binding.
        await flyte.with_runcontext(
            mode="remote",
            project=self.binding.project,
            domain=self.binding.domain,
            name=name,
            version=self.binding.compute_version(name),
            copy_style="none",
        ).run.aio(
            task,
            tree=File.from_existing_remote(self.binding.tree_uri),
            history=File.from_existing_remote(self.binding.history_uri),
            pytest_args=self.binding.pytest_args,
            mode=self.binding.mode,
        )
