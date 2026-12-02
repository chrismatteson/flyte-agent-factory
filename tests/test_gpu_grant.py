"""The zero-default GPU approval, from the session's side: the request command and the submission gate."""

from __future__ import annotations

import json
import math
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import flyte
import pytest
from flyteidl2.core import tasks_pb2  # type: ignore[import-untyped]  # no py.typed marker
from google.protobuf import struct_pb2  # type: ignore[import-untyped]  # no stubs installed

from flyte_agent_factory import _gpu_budget, _gpu_grant, _timeline, child
from flyte_agent_factory._bridge_common import ANSWERS
from flyte_agent_factory._gpu_children import Survey
from tests import _sdk_templates as sdk

RUN = "run-1"


def _template(*, gpu: bool = False, accelerator: str = "", pod_gpu: str = "", cpu: bool = True) -> Any:
    template = tasks_pb2.TaskTemplate()
    template.id.name = "task"
    if cpu:
        template.container.resources.requests.add(name=tasks_pb2.Resources.CPU, value="1")
    if gpu:
        template.container.resources.limits.add(name=tasks_pb2.Resources.GPU, value="1")
    if accelerator:
        template.extended_resources.gpu_accelerator.device = accelerator
    if pod_gpu:
        limits = struct_pb2.Struct()
        limits.update({pod_gpu: "1"})
        spec = struct_pb2.Struct()
        spec.update({"containers": [{"name": "primary", "resources": {"limits": dict(limits)}}]})
        template.k8s_pod.pod_spec.CopyFrom(spec)
    return template


GPU = _template(gpu=True)
CPU = _template()


@pytest.fixture
def attached(monkeypatch, tmp_path):
    """The real `attach()` over fake SDK context and controller; restores the SDK function it wraps."""
    import flyte
    from flyte._internal import controllers
    from flyte._internal.runtime import convert

    monkeypatch.setattr(convert, "generate_task_identity_hash", convert.generate_task_identity_hash)
    monkeypatch.setattr(
        convert, "generate_sub_action_id_and_output_path", convert.generate_sub_action_id_and_output_path
    )
    monkeypatch.setattr(child, "_process_sink", None)
    monkeypatch.setattr(child, "_gpu_gate", None)
    monkeypatch.setattr(
        flyte,
        "load_interactive_ctx",
        lambda path=None: SimpleNamespace(action=SimpleNamespace(name="a0", run_name=RUN)),
    )
    monkeypatch.setattr(controllers, "get_controller", lambda: "existing")
    child.context_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    child.context_path(tmp_path).write_text(json.dumps({"run_name": RUN}))
    return convert, tmp_path


class Session:
    """A zero-allowance project: the supervisor's `Watch` and the bridge, driven by hand."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.asks: list[str] = []
        self.bridge = SimpleNamespace(root=tmp_path / "bridge", notify_owner=self._notify)
        (self.bridge.root / ANSWERS).mkdir(parents=True)
        self.proc = SimpleNamespace(submit=self._submit)
        self.timeline = _timeline._Timeline()
        self.clock = 1000.0
        self.watch = self.new_watch()

    async def _submit(self, text: str, **_kw: Any) -> bool:
        return True

    def _notify(self, text: str, timeout_s: float, *, approve: bool = False) -> str:
        self.asks.append(text)
        return f"ask{len(self.asks)}"

    def new_watch(self) -> _gpu_budget.Watch:
        return _gpu_budget.Watch(
            self.tmp_path,
            0.0,
            survey=lambda skip: Survey(),
            abort=lambda n, w: None,
            now=lambda: self.clock,
            run=RUN,
        )

    async def enforce(self) -> None:
        await self.watch.enforce(self.bridge, self.proc, self.timeline)

    def answer(self, value: str) -> None:
        (self.bridge.root / ANSWERS / f"ask{len(self.asks)}.json").write_text(json.dumps({"value": value}))


def refused(convert: Any, template: Any = GPU) -> str:
    with pytest.raises(_gpu_grant.GpuNotApprovedError) as err:
        convert.generate_task_identity_hash(template)
    return str(err.value)


def test_the_gate_is_a_runtime_error_and_names_the_command_and_cpu(attached):
    convert, base = attached
    child.attach(base)
    message = refused(convert)
    assert issubclass(_gpu_grant.GpuNotApprovedError, RuntimeError)
    assert "gpu-request --hours N --why" in message and "CPU tasks are unaffected" in message
    assert "no GPU ledger" in message  # no ledger yet: GPU is refused, and it says why
    assert convert.generate_task_identity_hash(CPU)  # the SDK's own answer


@pytest.mark.asyncio
async def test_a_zero_profile_session_is_refused_until_a_request_is_granted(attached):
    convert, base = attached
    child.attach(base)
    session = Session(base)
    await session.enforce()  # the supervisor writes the ledger
    assert "0 of 0" in refused(convert) or "0.0 of 0" in refused(convert)
    # A request alone, and the owner's silence, a no, and an ordinary answer, authorize nothing.
    _gpu_grant.file_request(base, 2.0, "train", RUN)
    await session.enforce()
    refused(convert)
    session.answer("no")
    await session.enforce()
    refused(convert)
    assert session.watch.granted_h == 0.0
    # An approved grant does, and so does a restarted supervisor reading the same ledger.
    _gpu_grant.file_request(base, 2.0, "train again", RUN)
    await session.enforce()
    session.answer("yes")
    await session.enforce()
    assert convert.generate_task_identity_hash(GPU)
    session.watch = session.new_watch()
    await session.enforce()
    assert convert.generate_task_identity_hash(GPU)
    assert convert.generate_task_identity_hash(CPU)


@pytest.mark.asyncio
async def test_silence_does_not_authorize(attached):
    convert, base = attached
    child.attach(base)
    session = Session(base)
    _gpu_grant.file_request(base, 2.0, "train", RUN)
    await session.enforce()
    session.clock += _gpu_budget.GPU_ASK_TIMEOUT_S + 100
    await session.enforce()
    assert session.watch.take_snapshot()["ask"] is None
    refused(convert)


def _write_ledger(base: Path, **fields: Any) -> None:
    ledger = {"run": RUN, "allowance_h": 0.0, "granted_h": 0.0, "closed": False, "children": {}} | fields
    path = base / _gpu_grant.LEDGER
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(ledger))


@pytest.mark.parametrize(
    ("fields", "why"),
    [
        ({"granted_h": 0.0}, "0.0 of 0"),  # a zero grant authorizes nothing
        ({"granted_h": 2.0, "closed": True}, "closed"),
        ({"granted_h": 2.0, "run": "another"}, "another run"),
        (
            {"granted_h": 1.0, "children": {"a7": {"gpus": 2, "placed_s": 3600}}},
            "2.0 of 1",  # used up
        ),
        ({"allowance_h": 0, "granted_h": -1.0}, "of -1"),
        ({"granted_h": float("nan")}, "of nan"),  # a NaN compares false both ways: it must not authorize
        ({"allowance_h": float("nan"), "granted_h": 5.0}, "of nan"),
    ],
)
def test_the_gate_refuses_a_ledger_that_does_not_authorize(attached, fields, why):
    convert, base = attached
    child.attach(base)
    _write_ledger(base, **fields)
    assert why in refused(convert)


@pytest.mark.parametrize(
    "fields", [{"granted_h": 0.5}, {"allowance_h": 2.0}, {"allowance_h": 1.0, "granted_h": 1.0}]
)
def test_the_gate_authorizes_hours_left(attached, fields):
    convert, base = attached
    child.attach(base)
    _write_ledger(base, **fields)
    assert convert.generate_task_identity_hash(GPU)


def test_a_corrupt_ledger_refuses_gpu_and_never_cpu(attached):
    convert, base = attached
    child.attach(base)
    (base / _gpu_grant.LEDGER).write_text("{not json")
    assert "unreadable" in refused(convert)
    assert convert.generate_task_identity_hash(CPU)


@pytest.mark.parametrize(
    "template",
    [
        _template(gpu=True),
        _template(cpu=False, accelerator="L4"),
        _template(pod_gpu="nvidia.com/gpu"),
        _template(pod_gpu="amd.com/gpu"),
        _template(pod_gpu="gpu"),  # the key the SDK itself writes into a pod template
    ],
)
def test_every_way_of_asking_for_a_gpu_is_gated(attached, template):
    convert, base = attached
    child.attach(base)
    assert child.requests_gpu(template)
    refused(convert, template)


@pytest.mark.parametrize(
    ("environment", "gpus"),
    [
        ({"resources": flyte.Resources(gpu=1)}, 1),
        ({"resources": flyte.Resources(gpu="T4:1")}, 1),
        ({"resources": flyte.Resources(gpu="L4:2")}, 2),
        # With a pod template the SDK leaves `container` empty and writes the GPU into the pod spec.
        ({"resources": flyte.Resources(cpu=2, gpu=1), "pod_template": sdk.tolerate_gpu_taint()}, 1),
        ({"resources": flyte.Resources(cpu=2, gpu="L40s:2"), "pod_template": sdk.tolerate_gpu_taint()}, 2),
        ({"pod_template": sdk.ask_in_pod_spec("nvidia.com/gpu", "3")}, 3),
    ],
)
def test_a_gpu_task_serialized_by_the_sdk_is_gated_and_counted(attached, environment, gpus):
    convert, base = attached
    child.attach(base)
    template = sdk.serialize_task(**environment)
    assert child.count_template_gpus(template) == gpus
    refused(convert, template)


@pytest.mark.parametrize(
    "environment",
    [
        {"resources": flyte.Resources(cpu=1)},
        {"resources": flyte.Resources(cpu=2, memory="1Gi"), "pod_template": sdk.tolerate_gpu_taint()},
        {"pod_template": sdk.ask_in_pod_spec("example.com/fpga")},
    ],
)
def test_a_cpu_task_serialized_by_the_sdk_passes_the_gate(attached, environment):
    convert, base = attached
    child.attach(base)
    template = sdk.serialize_task(**environment)
    assert child.count_template_gpus(template) == 0
    assert convert.generate_task_identity_hash(template)


@pytest.mark.parametrize("limit", ["0", ""])
def test_a_zero_or_empty_gpu_limit_does_not_hide_a_gpu_request(attached, limit):
    convert, base = attached
    child.attach(base)
    template = _template()
    template.container.resources.limits.add(name=tasks_pb2.Resources.GPU, value=limit)
    template.container.resources.requests.add(name=tasks_pb2.Resources.GPU, value="1")
    assert child.count_template_gpus(template) == 1
    refused(convert, template)
    pod = _template(cpu=False)
    spec = struct_pb2.Struct()
    spec.update(
        {
            "containers": [
                {"name": "primary", "resources": {"limits": {"gpu": limit}, "requests": {"gpu": "2"}}}
            ]
        }
    )
    pod.k8s_pod.pod_spec.CopyFrom(spec)
    assert child.count_template_gpus(pod) == 2
    refused(convert, pod)


@pytest.mark.parametrize(
    "spec",
    [
        {"containers": {"primary": {"resources": {"limits": {"gpu": "1"}}}}},
        {"containers": ["primary"]},
        {"containers": [{"resources": ["gpu"]}]},
        {"containers": [{"resources": {"limits": "gpu"}}], "initContainers": None},
    ],
)
def test_a_pod_spec_of_the_wrong_shape_is_read_without_raising(spec):
    template = _template(cpu=False)
    struct = struct_pb2.Struct()
    struct.update(spec)
    template.k8s_pod.pod_spec.CopyFrom(struct)
    assert child.count_template_gpus(template) == 0


def test_a_cpu_task_never_reads_the_ledger(attached, monkeypatch):
    convert, base = attached
    child.attach(base)

    def boom(*_a: object) -> str:
        raise AssertionError("a CPU task must not read the ledger")

    monkeypatch.setattr(_gpu_grant, "explain_refusal", boom)
    for template in (CPU, _template(pod_gpu="example.com/memory"), tasks_pb2.TaskTemplate()):
        assert not child.requests_gpu(template)
        assert convert.generate_task_identity_hash(template)


def test_a_process_that_never_attached_is_not_gated(attached):
    convert, base = attached
    child.attach(base)
    child._gpu_gate = None  # what a process that did not call attach() has
    assert convert.generate_task_identity_hash(GPU)


def test_attaching_twice_installs_one_wrapper(attached):
    convert, base = attached
    child.attach(base)
    wrapper = convert.generate_task_identity_hash
    child.attach(base)
    assert convert.generate_task_identity_hash is wrapper
    assert wrapper.__wrapped__ if hasattr(wrapper, "__wrapped__") else True
    refused(convert)


# --- the command ------------------------------------------------------------------------------------------


@pytest.fixture
def cli(tmp_path):
    child.context_path(tmp_path).parent.mkdir(parents=True)
    child.context_path(tmp_path).write_text(json.dumps({"run_name": RUN}))
    return tmp_path


def test_gpu_request_writes_one_request_beside_the_ledger(cli, capsys):
    assert child.main(["gpu-request", "--hours", "1.5", "--why", "fine-tune"], cli) == 0
    request = json.loads((cli / _gpu_grant.REQUEST).read_text())
    assert (request["hours"], request["why"], request["run"]) == (1.5, "fine-tune", RUN)
    assert request["id"] and request["at"] > 0
    assert (cli / _gpu_grant.REQUEST).parent == (cli / _gpu_grant.LEDGER).parent
    assert not list((cli / ".flyte").glob(".*.tmp"))
    assert "requested 1.5 GPU-hours" in capsys.readouterr().out
    assert child.main(["gpu-request", "--hours", "9", "--why", "again"], cli) == 0
    assert "already waiting" in capsys.readouterr().out
    assert json.loads((cli / _gpu_grant.REQUEST).read_text())["id"] == request["id"]


@pytest.mark.parametrize("hours", ["0", "-1", "nan", "inf", "-inf", "abc", ""])
def test_gpu_request_refuses_hours_that_are_not_finite_and_positive(cli, capsys, hours):
    with pytest.raises(SystemExit) as exit_:
        child.main(["gpu-request", f"--hours={hours}", "--why", "x"], cli)
    assert exit_.value.code == 2
    assert "hours must be a finite number above 0" in capsys.readouterr().err
    assert not (cli / _gpu_grant.REQUEST).exists()


@pytest.mark.parametrize(
    "argv",
    [
        ["gpu-request", "--why", "x"],
        ["gpu-request", "--hours", "1"],
        ["gpu-request", "--hours", "1", "--why", " "],
    ],
)
def test_gpu_request_needs_hours_and_a_reason(cli, capsys, argv):
    with pytest.raises(SystemExit) as exit_:
        child.main(argv, cli)
    assert exit_.value.code == 2
    assert not (cli / _gpu_grant.REQUEST).exists()


@pytest.mark.parametrize("hours", [float("nan"), float("inf"), 0.0, -3.0, "two"])
@pytest.mark.asyncio
async def test_a_request_file_with_bad_hours_is_ignored_and_never_asked(cli, hours):
    # The session can write the file without the command: the supervisor holds it to the command's rule.
    request = {"id": "r1", "hours": hours, "why": "train", "at": 1.0, "run": RUN}
    (cli / _gpu_grant.REQUEST).parent.mkdir(exist_ok=True)
    (cli / _gpu_grant.REQUEST).write_text(json.dumps(request))
    assert _gpu_grant.read_request(cli) is None
    session = Session(cli)
    await session.enforce()
    await session.enforce()
    assert session.asks == [] and session.watch.granted_h == 0.0
    assert _gpu_grant.explain_refusal(cli, RUN)


def test_concurrent_requests_file_exactly_one(cli):
    results: list[tuple[dict[str, Any], bool]] = []
    start = threading.Barrier(8)

    def file(hours: float) -> None:
        start.wait()
        results.append(_gpu_grant.file_request(cli, hours, f"why {hours}", RUN))

    threads = [threading.Thread(target=file, args=(float(h),)) for h in range(1, 9)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    filed = [request["id"] for request, new in results if new]
    assert len(filed) == 1
    assert {request["id"] for request, _ in results} == set(filed)  # the rest were told the one waiting
    assert (_gpu_grant.read_request(cli) or {}).get("id") == filed[0]


def test_parse_hours_accepts_only_finite_positive_numbers():
    assert _gpu_grant.parse_hours("0.25") == 0.25
    for bad in ("0", "-2", "nan", "inf"):
        with pytest.raises(ValueError):
            _gpu_grant.parse_hours(bad)
    assert math.isfinite(_gpu_grant.parse_hours("1e3"))


@pytest.mark.asyncio
async def test_status_shows_allowance_grants_use_the_pending_request_and_whether_closed(cli, capsys):
    session = Session(cli)
    child.main(["gpu-request", "--status"], cli)
    assert "no GPU ledger yet" in capsys.readouterr().out
    child.main(["gpu-request", "--hours", "2", "--why", "train"], cli)
    child.main(["gpu-request", "--status"], cli)
    assert "supervisor has not asked the owner yet" in capsys.readouterr().out
    await session.enforce()
    child.main(["gpu-request", "--status"], cli)
    out = capsys.readouterr().out
    assert "allowance 0 GPU-hours, granted 0, used 0.0" in out and "not closed" in out
    assert "pending request" in out and "2 GPU-hours, train" in out and "the deadline is" in out
    session.answer("yes")
    await session.enforce()
    child.main(["gpu-request", "--status"], cli)
    out = capsys.readouterr().out
    assert "granted 2" in out and "no request is pending" in out


def test_status_says_when_gpu_work_is_closed(cli, capsys):
    _write_ledger(cli, closed=True)
    child.main(["gpu-request", "--status"], cli)
    assert "GPU work is closed" in capsys.readouterr().out


def test_gpu_request_outside_a_run_refuses_cleanly(tmp_path, capsys):
    assert child.main(["gpu-request", "--status"], tmp_path) == 1
    assert "no run context" in capsys.readouterr().err
