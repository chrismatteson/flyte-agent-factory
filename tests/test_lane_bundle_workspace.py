"""A remote test lane submitted from a workspace project folder (unionai-oss/flyte-agent-factory#190).

The pre-review runs a project's lanes from `projects/<name>/`, while the launcher imports the deployed engine
from elsewhere. Submitting then went through the SDK's real run path with its default code bundle
(`loaded_modules` under the init's `root_dir`, the cwd), which found none of the engine's modules there and
raised `CodeBundleError: No files found to bundle`. These tests drive that path for real: only the network
(the run service and the upload) is faked, and the fake refuses what the platform refuses.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from connectrpc.code import Code
from connectrpc.errors import ConnectError
from flyte._initialize import _InitConfig
from flyteidl2.common import identifier_pb2  # type: ignore[import-untyped]
from flyteidl2.dataproxy import dataproxy_service_pb2  # type: ignore[import-untyped]
from flyteidl2.workflow import run_definition_pb2, run_service_pb2  # type: ignore[import-untyped]

from flyte_agent_factory import _lane_dynamic_remote
from flyte_agent_factory._resources import PROFILE_TOML_ENV

#: The platform's limit on a task version (`action.task.id.version: must be at most 63 characters`).
MAX_VERSION_CHARS = 63


class Claims:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def read(self, name: str, *, fresh: bool = True) -> str | None:
        return self.values.get(name)

    async def claim(self, name: str, binding: str) -> bool:
        if name in self.values:
            return False
        self.values[name] = binding
        return True


class RunService:
    """The run service's create call, refusing an over-long task version as the platform does."""

    def __init__(self) -> None:
        self.endpoint = "offline"
        self.dataproxy_service = self
        self.run_service = self
        self.creates: list[Any] = []

    async def upload_inputs(self, request: Any) -> Any:
        return dataproxy_service_pb2.UploadInputsResponse()

    async def create_run(self, request: Any) -> Any:
        version = request.task_spec.task_template.id.version
        if len(version) > MAX_VERSION_CHARS:
            raise ConnectError(
                Code.INVALID_ARGUMENT,
                f"validation error: action.task.id.version: must be at most {MAX_VERSION_CHARS} characters",
            )
        self.creates.append(request)
        return run_service_pb2.CreateRunResponse(
            run=run_definition_pb2.Run(
                action=run_definition_pb2.Action(
                    id=identifier_pb2.ActionIdentifier(run=request.run_id, name="a0")
                )
            )
        )


def _workspace_project(root: Path) -> Path:
    """A workspace with a project folder that has files, none of them a module the test process loaded."""
    project = root / "workspace" / "projects" / "demo"
    (project / "src" / "demo").mkdir(parents=True)
    (project / "tests").mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0"\n')
    (project / "src" / "demo" / "__init__.py").write_text("VALUE = 1\n")
    (project / "tests" / "test_demo.py").write_text("def test_demo():\n    assert True\n")
    return project


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    import flyte._code_bundle
    import flyte._initialize as initialize
    import flyte.remote

    project = _workspace_project(tmp_path)
    # The launcher runs in the project folder: the SDK's root_dir (`init_in_cluster` takes the cwd).
    monkeypatch.chdir(project)
    client = RunService()
    monkeypatch.setattr(
        initialize,
        "_init_config",
        _InitConfig(
            root_dir=project, org="org", project="project", domain="domain", client=cast(Any, client)
        ),
    )

    # The upload is the network; the bundle build stays the SDK's own, only recorded.
    async def upload(path: Any) -> tuple[str, str]:
        return "digest", "s3://bucket/code.tar.gz"

    monkeypatch.setattr(flyte.remote, "upload_file", SimpleNamespace(aio=upload))
    built: list[Any] = []
    real_build = flyte._code_bundle.build_code_bundle

    async def build(*args: Any, **kwargs: Any) -> Any:
        built.append(kwargs.get("from_dir", args[0] if args else None))
        return await real_build(*args, **kwargs)

    monkeypatch.setattr(flyte._code_bundle, "build_code_bundle", build)
    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "example/image:tag")
    monkeypatch.delenv(PROFILE_TOML_ENV, raising=False)
    return SimpleNamespace(client=client, built=built, project=project)


def _binding() -> _lane_dynamic_remote.LaneBinding:
    return _lane_dynamic_remote.LaneBinding(
        "project",
        "domain",
        2,
        True,
        300,
        "example/image:tag",
        "",
        "revision",
        "s3://bucket/tree",
        "s3://bucket/history",
        '["tests/test_demo.py"]',
        "pytest",
        org="org",
    ).capture_definition()


def test_dynamic_lane_submits_from_a_workspace_project_folder(service: SimpleNamespace) -> None:
    binding = _binding()
    backend = _lane_dynamic_remote.DynamicLaneBackend(binding, Claims())

    # On 90f39ae this raised `CodeBundleError: No files found to bundle in '.../projects/demo'`.
    asyncio.run(backend.submit("lane-workspace"))

    assert len(service.client.creates) == 1
    request = service.client.creates[0]
    assert request.run_id.name == "lane-workspace"
    assert request.task_spec.task_template.id.name == binding.task_name
    # The raw-container lane needs no code: nothing is bundled from the project folder or anywhere else.
    assert service.built == []
    assert request.task_spec.task_template.id.version == binding.compute_version("lane-workspace")


def test_dynamic_lane_task_version_fits_the_platform_limit(service: SimpleNamespace) -> None:
    # The whole binding goes into the version; the platform refuses a version over 63 characters, which a
    # full SHA-256 (64 hex characters) is.
    binding = _binding()
    for name in ("lane-a", "lane-" + "b" * 25):
        assert 0 < len(binding.compute_version(name)) <= MAX_VERSION_CHARS
    asyncio.run(_lane_dynamic_remote.DynamicLaneBackend(binding, Claims()).submit("lane-version"))
    assert [r.task_spec.task_template.id.version for r in service.client.creates] == [
        binding.compute_version("lane-version")
    ]


def test_harness_fault_hold_names_the_fault_not_a_cause_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    # #190's lane fault reached the session as "they could not compute what your project changed", which
    # sent it after the wrong cause: the hold says only that the fault below is what failed.
    from flyte_agent_factory import _supervise_support, _timeline

    async def post(*args: Any, **kwargs: Any) -> None:
        return None

    async def head(workspace: Any) -> str:
        return "a" * 40

    sent: list[str] = []

    class Proc:
        async def submit(self, text: str, label: str = "") -> None:
            sent.append(text)

    monkeypatch.setattr(_supervise_support, "_post_verdict", post)
    monkeypatch.setattr(_supervise_support, "_head_sha", head)
    monkeypatch.setattr(_supervise_support, "_escalated", False)
    monkeypatch.setattr(_supervise_support, "_preflight_escalated", False)
    fault = "tests: submitting child action lane-1 failed (CodeBundleError: No files found to bundle in 'x')"
    asyncio.run(_supervise_support._escalate_harness_fault(cast(Any, Proc()), _timeline._Timeline(), fault))

    assert len(sent) == 1
    assert "could not compute what your project changed" not in sent[0]
    assert "the fault below says what failed" in sent[0]
    assert sent[0].endswith(fault)
