"""The supervisor's read side: which recorded children hold a GPU, and for how long."""

from __future__ import annotations

from typing import Any

import flyte
from connectrpc.code import Code
from connectrpc.errors import ConnectError
from flyteidl2.common import phase_pb2  # type: ignore[import-untyped]  # no py.typed marker
from flyteidl2.core import tasks_pb2  # type: ignore[import-untyped]  # no py.typed marker
from flyteidl2.workflow import run_definition_pb2  # type: ignore[import-untyped]  # no py.typed marker
from google.protobuf import duration_pb2, timestamp_pb2  # type: ignore[import-untyped]  # no stubs installed

from flyte_agent_factory import _gpu_children
from flyte_agent_factory._gpu_children import Attempt, Facts
from tests import _sdk_templates as sdk

_PHASE = phase_pb2.ActionPhase


def _stamp(seconds: float) -> timestamp_pb2.Timestamp:
    return timestamp_pb2.Timestamp(seconds=int(seconds))


def _step(phase: int, start: float, end: float | None = None) -> Any:
    step = run_definition_pb2.PhaseTransition(phase=phase, start_time=_stamp(start))
    if end is not None:
        step.end_time.CopyFrom(_stamp(end))
    return step


def _details(
    *, gpus: int = 0, device: str = "", spot: bool = False, max_runtime_s: int = 0, steps: Any = ()
) -> run_definition_pb2.ActionDetails:
    details = run_definition_pb2.ActionDetails()
    template = details.task.task_template
    template.container.image = "img"
    if gpus:
        template.container.resources.limits.add(name=tasks_pb2.Resources.GPU, value=str(gpus))
    template.container.resources.limits.add(name=tasks_pb2.Resources.CPU, value="2")
    if device:
        template.extended_resources.gpu_accelerator.device = device
    template.metadata.interruptible = spot
    if max_runtime_s:
        template.metadata.timeout.CopyFrom(duration_pb2.Duration(seconds=max_runtime_s))
    details.status.phase = _PHASE.ACTION_PHASE_RUNNING
    attempt = details.attempts.add(attempt=1, phase=_PHASE.ACTION_PHASE_RUNNING)
    attempt.phase_transitions.extend(steps)
    return details


def test_facts_reads_the_request_from_the_details():
    got = _gpu_children.read_gpu_facts(_details(gpus=2, device="L4", spot=True, max_runtime_s=7200))
    assert (got.gpus, got.accelerator, got.interruptible, got.has_max_runtime) == (2, "L4", True, True)
    assert got.phase == "RUNNING"


def test_facts_of_a_cpu_task_has_no_gpu_and_no_max_runtime():
    got = _gpu_children.read_gpu_facts(_details())
    assert (got.gpus, got.accelerator, got.interruptible, got.has_max_runtime) == (0, "", False, False)


def test_a_device_without_a_count_is_one_gpu():
    assert _gpu_children.read_gpu_facts(_details(device="T4")).gpus == 1


def test_a_task_with_only_a_pod_template_reads_as_no_gpu():
    details = run_definition_pb2.ActionDetails()
    details.task.task_template.k8s_pod.metadata.labels["x"] = "y"
    assert _gpu_children.read_gpu_facts(details).gpus == 0


def test_facts_reads_attempts_with_an_open_phase():
    steps = [
        _step(_PHASE.ACTION_PHASE_QUEUED, 100, 160),
        _step(_PHASE.ACTION_PHASE_INITIALIZING, 160, 220),
        _step(_PHASE.ACTION_PHASE_RUNNING, 220),
    ]
    got = _gpu_children.read_gpu_facts(_details(gpus=1, steps=steps))
    assert got.attempts == (
        Attempt("QUEUED", 100, 160),
        Attempt("INITIALIZING", 160, 220),
        Attempt("RUNNING", 220, None),
    )


def test_placed_seconds_counts_both_attempts_and_the_open_one_but_not_queueing():
    attempts = [
        Attempt("QUEUED", 0, 100),
        Attempt("INITIALIZING", 100, 160),  # 60
        Attempt("RUNNING", 160, 460),  # 300
        Attempt("QUEUED", 460, 500),
        Attempt("RUNNING", 500, None),  # open: 1000 - 500
    ]
    assert _gpu_children.sum_placed_seconds(attempts, now=1000.0) == 60 + 300 + 500


def _facts(gpus: int, *, steps: tuple[Attempt, ...] = ()) -> Facts:
    return Facts(gpus, "L4" if gpus else "", True, True, "RUNNING", steps)


def test_survey_splits_gpu_from_non_gpu_and_ignores_a0_own_and_unrecorded():
    asked: list[str] = []

    def get_facts(run: str, name: str) -> Facts:
        asked.append(name)
        return _facts(1 if name == "a7" else 0, steps=(Attempt("RUNNING", 0, None),))

    got = _gpu_children.survey(
        "run1",
        "a1",
        ["a0", "a1", "a7", "a8", "a9"],
        skip={"a9"},
        list_phases=lambda run: {
            "a0": "RUNNING",
            "a1": "RUNNING",
            "a7": "RUNNING",
            "a8": "RUNNING",
            "z": "RUNNING",
        },
        get_facts=get_facts,
        now=lambda: 3600.0,
    )
    assert asked == ["a7", "a8"]
    assert [(c.name, c.count, c.accelerator, c.spot, c.phase, c.placed_s, c.in_flight) for c in got.gpu] == [
        ("a7", 1, "L4", True, "RUNNING", 3600.0, True)
    ]
    assert got.non_gpu == {"a8"}
    assert got.error == ""


def test_survey_marks_a_finished_gpu_child_not_in_flight():
    got = _gpu_children.survey(
        "run1",
        "a1",
        ["a7"],
        skip=(),
        list_phases=lambda run: {"a7": "SUCCEEDED"},
        get_facts=lambda run, name: _facts(1),
    )
    assert got.gpu[0].in_flight is False


def test_a_failed_listing_gives_an_error_and_no_partial_result():
    def boom(run: str) -> dict[str, str]:
        raise ConnectionError("no route")

    got = _gpu_children.survey("run1", "a1", ["a7", "a8"], skip=(), list_phases=boom, get_facts=_unused)
    assert got.gpu == () and got.non_gpu == frozenset()
    assert "ConnectionError" in got.error


def _unused(run: str, name: str) -> Facts:
    raise AssertionError("no details read")


def test_one_unreadable_child_hides_only_itself():
    # Was: any child's failure gave an error and hid every GPU child, which were then never stopped.
    def get_facts(run: str, name: str) -> Facts:
        if name == "a5":
            raise PermissionError("details denied")
        return _facts(1) if name == "a7" else _facts(0)

    got = _gpu_children.survey(
        "run1",
        "a1",
        ["a5", "a7", "a8"],
        skip=(),
        list_phases=lambda run: {"a5": "SUCCEEDED", "a7": "RUNNING", "a8": "RUNNING"},
        get_facts=get_facts,
    )
    assert [c.name for c in got.gpu] == ["a7"] and got.non_gpu == {"a8"}
    assert got.unread == ("a5",) and "PermissionError" in got.unread_error and got.error == ""


def test_the_details_read_in_one_look_are_bounded():
    reads: list[str] = []

    def get_facts(run: str, name: str) -> Facts:
        reads.append(name)
        return _facts(0)

    names = [f"a{n}" for n in range(2, 40)]
    got = _gpu_children.survey(
        "r", "a1", names, skip=(), list_phases=lambda r: dict.fromkeys(names, "RUNNING"), get_facts=get_facts
    )
    assert len(reads) == _gpu_children.MAX_DETAILS_PER_LOOK == len(got.non_gpu)
    assert list(got.unreached) == names[_gpu_children.MAX_DETAILS_PER_LOOK :]


def test_the_details_read_in_one_look_stop_at_the_time_budget():
    clock = iter(range(0, 1000, 15))
    reads: list[str] = []

    def get_facts(run: str, name: str) -> Facts:
        reads.append(name)
        return _facts(0)

    names = ["a2", "a3", "a4", "a5"]
    got = _gpu_children.survey(
        "r",
        "a1",
        names,
        skip=(),
        list_phases=lambda r: dict.fromkeys(names, "RUNNING"),
        get_facts=get_facts,
        now=lambda: float(next(clock)),
    )
    assert len(reads) < len(names)
    assert list(got.unreached) == names[len(reads) :] and got.unreached


def test_survey_of_nothing_new_makes_no_call():
    def boom(*args: Any) -> Any:
        raise AssertionError("no call expected")

    assert _gpu_children.survey("r", "a1", ["a7"], skip={"a7"}, list_phases=boom, get_facts=boom) == (
        _gpu_children.Survey()
    )


def test_a_gpu_in_a_pod_template_is_counted_as_the_gate_counts_it():
    template = sdk.serialize_task(
        resources=flyte.Resources(cpu=2, gpu=2), pod_template=sdk.tolerate_gpu_taint()
    )
    assert not template.HasField("container")  # the SDK moved the request into the pod spec
    assert _gpu_children.read_gpu_facts(sdk.wrap_in_details(template)).gpus == 2
    vendor = sdk.serialize_task(pod_template=sdk.ask_in_pod_spec("amd.com/gpu"))
    assert _gpu_children.read_gpu_facts(sdk.wrap_in_details(vendor)).gpus == 1


def test_children_past_the_cap_are_reported_as_unreached():
    names = [f"a{n}" for n in range(2, 12)]
    got = _gpu_children.survey(
        "r",
        "a1",
        names,
        skip=(),
        list_phases=lambda r: dict.fromkeys(names, "RUNNING"),
        get_facts=lambda r, n: _facts(1),
    )
    cap = _gpu_children.MAX_DETAILS_PER_LOOK
    assert [c.name for c in got.gpu] == names[:cap]
    assert got.unreached == tuple(names[cap:])
    # A continuation that skips what was read reaches the rest, and nothing is left over.
    rest = _gpu_children.survey(
        "r",
        "a1",
        names,
        skip=set(names[:cap]),
        list_phases=lambda r: dict.fromkeys(names, "RUNNING"),
        get_facts=lambda r, n: _facts(1),
    )
    assert [c.name for c in rest.gpu] == names[cap:] and rest.unreached == ()


def test_a_child_the_listing_does_not_show_is_read_from_its_details():
    reads: list[str] = []

    def get_facts(run: str, name: str) -> Facts:
        reads.append(name)
        return _facts(1 if name == "a3" else 0)

    got = _gpu_children.survey(
        "r",
        "a1",
        ["a2", "a3", "a4"],
        skip=(),
        list_phases=lambda r: {"a2": "RUNNING", "a4": "RUNNING"},  # a3 is not shown: the listing can lag
        get_facts=get_facts,
    )
    assert reads == ["a2", "a3", "a4"]
    assert [(c.name, c.phase, c.in_flight) for c in got.gpu] == [("a3", "RUNNING", True)]


def test_a_child_the_run_does_not_know_is_reported_absent():
    def get_facts(run: str, name: str) -> Facts:
        if name == "a3":
            raise ConnectError(Code.NOT_FOUND, "no such action")
        if name == "a4":
            raise ConnectError(Code.UNAVAILABLE, "try later")
        return _facts(0)

    got = _gpu_children.survey(
        "r", "a1", ["a2", "a3", "a4"], skip=(), list_phases=lambda r: {"a2": "RUNNING"}, get_facts=get_facts
    )
    assert got.absent == ("a3",)
    assert got.unread == ("a4",) and got.non_gpu == {"a2"}
    assert "a3" not in got.unread + got.unreached and not got.gpu


def test_an_unlisted_child_counts_against_the_cap(monkeypatch):
    monkeypatch.setattr(_gpu_children, "MAX_DETAILS_PER_LOOK", 1)
    reads: list[str] = []

    def get_facts(run: str, name: str) -> Facts:
        reads.append(name)
        return _facts(0)

    got = _gpu_children.survey(
        "r", "a1", ["a2", "a3"], skip=(), list_phases=lambda r: {"a3": "RUNNING"}, get_facts=get_facts
    )
    assert reads == ["a2"] and got.unreached == ("a3",)


def test_every_recorded_name_leaves_the_look_classified(monkeypatch):
    monkeypatch.setattr(_gpu_children, "MAX_DETAILS_PER_LOOK", 5)

    def get_facts(run: str, name: str) -> Facts:
        if name == "a5":
            raise ConnectError(Code.NOT_FOUND, "no such action")
        if name == "a6":
            raise PermissionError("denied")
        return _facts(0 if name == "a3" else 1)

    names = ["a2", "a3", "a4", "a5", "a6", "a7", "a8"]  # a2 listed GPU, a3 listed CPU, a4 unlisted GPU
    got = _gpu_children.survey(
        "r",
        "a1",
        ["a0", "a1", *names],
        skip=(),
        list_phases=lambda r: {"a2": "RUNNING", "a3": "RUNNING", "a7": "RUNNING", "a8": "RUNNING"},
        get_facts=get_facts,
    )
    sets = [
        {c.name for c in got.gpu},
        set(got.non_gpu),
        set(got.unread),
        set(got.unreached),
        set(got.absent),
    ]
    assert sets == [{"a2", "a4"}, {"a3"}, {"a6"}, {"a7", "a8"}, {"a5"}]
    assert sum(len(x) for x in sets) == len(set().union(*sets)) == len(names)


def test_merge_surveys_keeps_the_later_reading_of_a_child():
    def gpu(name: str, phase: str) -> _gpu_children.GpuChild:
        return _gpu_children.GpuChild(name, "L4", 1, True, phase, 0.0, True, phase == "RUNNING")

    earlier = _gpu_children.Survey(
        gpu=(gpu("a2", "RUNNING"), gpu("a3", "RUNNING")),
        non_gpu=frozenset({"a4"}),
        unread=("a5",),
        unread_error="first",
        unreached=("a8",),
        absent=("a11", "a12"),
    )
    later = _gpu_children.Survey(
        gpu=(gpu("a3", "SUCCEEDED"), gpu("a6", "RUNNING")),
        non_gpu=frozenset({"a7"}),
        unread=("a9",),
        unread_error="second",
        unreached=("a10",),
        absent=("a12", "a13"),
        looked=False,
    )
    got = _gpu_children.merge_surveys(earlier, later)
    assert {c.name: c.phase for c in got.gpu} == {"a2": "RUNNING", "a3": "SUCCEEDED", "a6": "RUNNING"}
    assert got.non_gpu == {"a4", "a7"} and sorted(got.unread) == ["a5", "a9"]
    assert got.unread_error == "first" and got.unreached == ("a10",) and got.looked
    assert got.absent == ("a11", "a12", "a13")
    assert _gpu_children.merge_surveys(_gpu_children.Survey(), later).unread_error == "second"
