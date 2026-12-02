"""The supervisor's policy side: GPU-hours, the owner ask at the allowance, and when children are stopped."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import flyte
import pytest
from connectrpc.code import Code
from connectrpc.errors import ConnectError

from flyte_agent_factory import _gpu_budget, _gpu_children, _gpu_grant, _timeline
from flyte_agent_factory._bridge_common import ANSWERS, ASK_GRACE_S
from flyte_agent_factory._gpu_children import GpuChild, Survey
from tests import _sdk_templates as sdk
from tests._wait import wait_for


def _child(
    name: str = "a7", *, placed_s: float = 0.0, in_flight: bool = True, runtime: bool = True
) -> GpuChild:
    return GpuChild(
        name=name,
        accelerator="L4",
        count=1,
        spot=True,
        phase="RUNNING" if in_flight else "SUCCEEDED",
        placed_s=placed_s,
        has_max_runtime=runtime,
        in_flight=in_flight,
    )


class Rig:
    """A Watch whose survey, abort, clock and bridge are fakes."""

    def __init__(self, tmp_path: Path, allowance_h: float, run: str | None = None) -> None:
        self.tmp_path = tmp_path
        self.run = run
        self.clock = 10_000.0
        self.result = Survey()
        self.surveys: list[frozenset[str]] = []
        self.aborted: list[tuple[str, str]] = []
        self.timeline = _timeline._Timeline()
        self.asks: list[tuple[str, float, bool]] = []
        self.bridge = SimpleNamespace(root=tmp_path / "bridge", notify_owner=self._notify)
        (self.bridge.root / ANSWERS).mkdir(parents=True, exist_ok=True)
        self.proc = SimpleNamespace(submitted=[])

        async def submit(text: str, **kwargs: Any) -> bool:
            self.proc.submitted.append((text, kwargs.get("label")))
            return True

        self.proc.submit = submit
        self.allowance_h = allowance_h
        self.watch = self.new_watch()

    def new_watch(self) -> _gpu_budget.Watch:
        return _gpu_budget.Watch(
            self.tmp_path,
            self.allowance_h,
            survey=self._survey,
            abort=self._abort,
            now=lambda: self.clock,
            run=self.run,
        )

    def _survey(self, skip: frozenset[str]) -> Survey:
        self.surveys.append(skip)
        return self.result

    def _abort(self, name: str, why: str) -> None:
        self.aborted.append((name, why))

    def _notify(self, text: str, timeout_s: float, *, approve: bool = False) -> str:
        self.asks.append((text, timeout_s, approve))
        return f"ask{len(self.asks)}"

    async def look(
        self,
        *children: GpuChild,
        error: str = "",
        non_gpu: tuple[str, ...] = (),
        unread: tuple[str, ...] = (),
        unreached: tuple[str, ...] = (),
        absent: tuple[str, ...] = (),
        looked: bool = True,
    ) -> None:
        """Run one survey that returns these children (or this error), and take it in."""
        if self.watch._call is not None:  # an open sweep's continuation, started by the last pass
            await wait_for(self.watch._call.done)
        self.result = Survey(
            gpu=children,
            non_gpu=frozenset(non_gpu),
            error=error,
            unread=unread,
            unread_error="PermissionError: denied" if unread else "",
            unreached=unreached,
            absent=absent,
            looked=looked,
        )
        self.clock += _gpu_budget.GPU_POLL_S
        await self.watch.poll(idle=True, timeline=self.timeline)
        call = self.watch._call
        assert call is not None
        await wait_for(call.done)
        await self.watch.poll(idle=True, timeline=self.timeline)

    def answer(self, request_id: str, payload: dict[str, Any]) -> None:
        (self.bridge.root / ANSWERS / f"{request_id}.json").write_text(json.dumps(payload))

    def rows(self) -> list[str]:
        return [f"{icon} {text}" for _, icon, text in self.timeline._rows]


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path, allowance_h=2.0)


@pytest.mark.asyncio
async def test_first_sight_posts_a_row_and_the_snapshot_shows_the_child(rig):
    await rig.look(_child(placed_s=1800))
    assert any("GPU child a7 (1 x L4, spot): running; 0.5 of 2 GPU-hours used" in row for row in rig.rows())
    gpu = rig.timeline.snapshot()["gpu"]
    assert gpu["allowance_h"] == 2.0 and gpu["used_h"] == 0.5
    assert gpu["children"] == [
        {
            "name": "a7",
            "accelerator": "L4",
            "count": 1,
            "spot": True,
            "phase": "RUNNING",
            "placed_s": 1800,
            "max_runtime": True,
        }
    ]
    await rig.look(_child(placed_s=1900))
    assert sum("GPU child a7" in row and "running" in row for row in rig.rows()) == 1


@pytest.mark.asyncio
async def test_gpu_hours_are_gpus_times_placed_time_and_overwritten_not_accumulated(rig):
    two = GpuChild("a8", "T4", 2, False, "RUNNING", 3600, True, True)
    await rig.look(_child(placed_s=7200), two)
    assert rig.watch.count_used_hours() == 2 + 2
    await rig.look(_child(placed_s=7200), two)
    assert rig.watch.count_used_hours() == 4


@pytest.mark.asyncio
async def test_a_gpu_child_without_max_runtime_gets_one_row(rig):
    await rig.look(_child(runtime=False))
    await rig.look(_child(runtime=False))
    assert sum("no max_runtime" in row for row in rig.rows()) == 1


@pytest.mark.asyncio
async def test_the_survey_skips_known_non_gpu_and_final_children(rig):
    await rig.look(_child("a7", in_flight=False), non_gpu=("a8",))
    await rig.look()
    assert rig.surveys[-1] == {"a7", "a8"}


@pytest.mark.asyncio
async def test_no_ask_below_the_allowance(rig):
    await rig.look(_child(placed_s=3600))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert rig.asks == []


@pytest.mark.asyncio
async def test_at_the_allowance_an_approve_ask_opens_with_a_deadline_once(rig):
    await rig.look(_child(placed_s=2 * 3600))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert len(rig.asks) == 1
    _, timeout_s, approve = rig.asks[0]
    assert (timeout_s, approve) == (_gpu_budget.GPU_ASK_TIMEOUT_S, True)
    assert rig.watch.take_snapshot()["ask"] == {"id": "ask1", "deadline_at": rig.clock + timeout_s}
    assert rig.aborted == []


@pytest.mark.asyncio
async def test_a_yes_adds_one_allowance_and_the_next_ask_comes_at_the_new_limit(rig):
    await rig.look(_child(placed_s=2 * 3600))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    rig.answer("ask1", {"id": "ask1", "value": "yes, go ahead"})
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert rig.watch.granted_h == 2.0 and rig.watch.take_snapshot()["ask"] is None
    assert rig.aborted == [] and not rig.watch.closed
    await rig.look(_child(placed_s=3 * 3600))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert len(rig.asks) == 1
    await rig.look(_child(placed_s=4 * 3600))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert len(rig.asks) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["no", "hold off until Monday"])
async def test_an_answer_that_is_not_a_yes_stops_the_children_and_tells_the_session(rig, value):
    await rig.look(_child(placed_s=2 * 3600))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    rig.answer("ask1", {"id": "ask1", "value": value})
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert [name for name, _ in rig.aborted] == ["a7"]
    assert rig.watch.closed
    assert [label for _, label in rig.proc.submitted] == ["GPU allowance"]
    assert "a7" in rig.proc.submitted[0][0]
    assert sum("stopped GPU child a7" in row for row in rig.rows()) == 1


@pytest.mark.asyncio
async def test_no_answer_by_the_deadline_stops_the_children_and_closes(rig):
    await rig.look(_child(placed_s=2 * 3600))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    rig.clock += _gpu_budget.GPU_ASK_TIMEOUT_S - 1
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert rig.aborted == []
    rig.clock += 2
    await rig.look(_child(placed_s=2 * 3600))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert [name for name, _ in rig.aborted] == ["a7"] and rig.watch.closed


@pytest.mark.asyncio
async def test_while_closed_a_newly_seen_gpu_child_is_stopped(rig):
    await rig.look(_child(placed_s=2 * 3600))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    rig.answer("ask1", {"id": "ask1", "value": "no"})
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    await rig.look(_child("a9"))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert [name for name, _ in rig.aborted] == ["a7", "a9"]
    assert len(rig.asks) == 1


@pytest.mark.asyncio
async def test_raising_the_allowance_reopens_a_closed_project(tmp_path):
    first = Rig(tmp_path, allowance_h=1.0)
    await first.look(_child(placed_s=3600))
    await first.watch.enforce(first.bridge, first.proc, first.timeline)
    first.answer("ask1", {"id": "ask1", "value": "no"})
    await first.watch.enforce(first.bridge, first.proc, first.timeline)
    assert first.watch.closed
    first.allowance_h = 3.0
    again = first.new_watch()
    await again.enforce(first.bridge, first.proc, first.timeline)
    assert not again.closed


@pytest.mark.asyncio
async def test_with_nothing_approved_a_gpu_child_is_stopped_and_the_owner_is_not_asked(tmp_path):
    rig = Rig(tmp_path, allowance_h=0.0)
    await rig.look(_child(placed_s=10 * 3600))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert any("no GPU-hours are pre-approved" in row for row in rig.rows())
    assert rig.timeline.snapshot()["gpu"]["used_h"] == 10.0
    assert rig.asks == []  # the session's `gpu-request` asks; the backstop never does
    assert [name for name, _ in rig.aborted] == ["a7"]
    assert sum("stopped GPU child a7" in row for row in rig.rows()) == 1
    assert rig.watch.closed and rig.watch.take_snapshot()["closed"] is True
    [(text, label)] = rig.proc.submitted
    assert label == "GPU allowance" and "a7" in text and "gpu-request --hours" in text
    assert "no GPU-hours were approved" in text
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert len(rig.aborted) == 1 and len(rig.proc.submitted) == 1 and rig.asks == []  # once, not each pass


@pytest.mark.asyncio
async def test_stop_aborts_exactly_the_running_gpu_children_one_row_each(rig):
    await rig.look(_child("a7"), _child("a8", in_flight=False), _child("a9"))
    stopped = await rig.watch.stop("the session parked", rig.timeline)
    assert stopped == ["a7", "a9"]
    assert rig.aborted == [("a7", "the session parked"), ("a9", "the session parked")]
    assert sum("stopped GPU child" in row for row in rig.rows()) == 2
    assert rig.watch.list_in_flight() == ()
    assert await rig.watch.stop("again", rig.timeline) == []


@pytest.mark.asyncio
async def test_stop_with_nothing_to_stop_says_nothing(rig):
    await rig.look()
    assert await rig.watch.stop("the session parked", rig.timeline) == []
    assert not any("GPU" in row for row in rig.rows())


@pytest.mark.asyncio
async def test_a_failing_abort_is_a_row_and_the_others_are_still_stopped(rig):
    await rig.look(_child("a7"), _child("a9"))

    def abort(name: str, why: str) -> None:
        if name == "a7":
            raise RuntimeError("refused")
        rig.aborted.append((name, why))

    rig.watch._abort = abort
    assert await rig.watch.stop("why", rig.timeline) == ["a9"]
    assert any("could not stop GPU child a7" in row for row in rig.rows())
    assert [c.name for c in rig.watch.list_in_flight()] == ["a7"]


@pytest.mark.asyncio
async def test_a_restored_ledger_alone_stops_nothing(rig):
    await rig.look(_child("a7", placed_s=600))
    restored = rig.new_watch()
    assert restored.list_in_flight() == () and not restored.is_visible()
    await restored.enforce(rig.bridge, rig.proc, rig.timeline)
    assert await restored.stop("the session parked", rig.timeline) == []
    assert rig.aborted == []
    assert restored.count_used_hours() == pytest.approx(600 / 3600)
    assert sum("not visible; nothing stopped" in row for row in rig.rows()) == 1


@pytest.mark.parametrize("granted", [float("nan"), float("inf"), -4.0])
def test_a_restored_grant_that_is_not_a_finite_positive_number_is_none(rig, granted):
    ledger = rig.watch.workspace / _gpu_grant.LEDGER
    rig.watch.granted_h = 1.0
    rig.watch._save()
    ledger.write_text(json.dumps(json.loads(ledger.read_text()) | {"granted_h": granted}))
    assert rig.new_watch().granted_h == 0.0


@pytest.mark.asyncio
async def test_a_gpu_child_with_a_pod_template_is_counted_and_stopped_at_park(rig):
    # The shape the docs recommend for a tainted GPU pool: the SDK moves the GPU into the pod template.
    template = sdk.serialize_task(
        resources=flyte.Resources(cpu=2, gpu="L40s:2"), pod_template=sdk.tolerate_gpu_taint()
    )
    rig.result = _gpu_children.survey(
        "run1",
        "a1",
        ["a7"],
        skip=(),
        list_phases=lambda run: {"a7": "RUNNING"},
        get_facts=lambda run, name: _gpu_children.read_gpu_facts(sdk.wrap_in_details(template)),
    )
    assert [(c.name, c.count, c.in_flight) for c in rig.result.gpu] == [("a7", 2, True)]
    rig.clock += _gpu_budget.GPU_POLL_S
    await rig.watch.poll(idle=True, timeline=rig.timeline)
    assert rig.watch._call is not None
    await wait_for(rig.watch._call.done)
    await rig.watch.poll(idle=True, timeline=rig.timeline)
    assert [c.name for c in rig.watch.list_in_flight()] == ["a7"]
    assert await rig.watch.stop_for_release("the session parked", rig.timeline, state="park")
    assert [name for name, _ in rig.aborted] == ["a7"]


@pytest.mark.asyncio
async def test_a_restored_ask_is_still_answered(rig):
    await rig.look(_child(placed_s=2 * 3600))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    restored = rig.new_watch()
    rig.answer("ask1", {"id": "ask1", "value": "yes"})
    await restored.enforce(rig.bridge, rig.proc, rig.timeline)
    assert restored.granted_h == 2.0 and len(rig.asks) == 1


@pytest.mark.asyncio
async def test_a_failed_survey_is_not_a_look_and_stops_nothing(rig):
    await rig.look(_child("a7"))
    await rig.look(error="ConnectionError: no route")
    assert [c.name for c in rig.watch.list_in_flight()] == ["a7"]  # the last good look stands
    assert rig.watch.take_snapshot()["error"].startswith("ConnectionError")
    assert sum("cannot see GPU children" in row for row in rig.rows()) == 1
    await rig.look(error="ConnectionError: still")
    assert sum("cannot see GPU children" in row for row in rig.rows()) == 1
    # Past the freshness bound the old look no longer counts as seeing.
    rig.clock += 3600
    assert not rig.watch.is_visible()
    assert await rig.watch.stop("the session parked", rig.timeline) == []
    assert rig.aborted == []
    assert sum("not visible; nothing stopped" in row for row in rig.rows()) == 1
    await rig.look(_child("a7"))
    assert any("visible again" in row for row in rig.rows())


@pytest.mark.asyncio
async def test_a_failure_with_no_children_at_stake_is_silent(rig):
    await rig.look(error="ConnectionError: no route")
    assert rig.rows() == []


@pytest.mark.asyncio
async def test_the_nudge_line_names_each_running_gpu_child(rig):
    assert rig.watch.render_nudge_line() == ""
    await rig.look(_child("a7", placed_s=42 * 60), _child("a8", in_flight=False))
    line = rig.watch.render_nudge_line()
    assert line.startswith("GPU children running: a7 (1 x L4, spot, 42m).")
    assert "a8" not in line
    assert "python -m flyte_agent_factory.child abort a7" in line
    assert "if this session parks they are stopped" in line


@pytest.mark.asyncio
async def test_the_ledger_survives_a_restart_without_double_counting(rig):
    await rig.look(_child("a7", placed_s=3600))
    restored = rig.new_watch()
    assert restored.count_used_hours() == 1.0
    rig.result = Survey(gpu=(_child("a7", placed_s=5400),))
    rig.clock += 60
    await restored.poll(idle=True, timeline=rig.timeline)
    await wait_for(restored._call.done)
    await restored.poll(idle=True, timeline=rig.timeline)
    assert restored.count_used_hours() == 1.5


@pytest.mark.asyncio
async def test_poll_without_a_workspace_does_nothing(tmp_path):
    watch = _gpu_budget.Watch(None, 1.0)
    await watch.poll(idle=True, timeline=_timeline._Timeline())
    assert watch._call is None


# --- regressions from the verification of the supervisor's GPU handling -------------------------------


@pytest.mark.asyncio
async def test_a_stopped_child_shows_as_aborted_not_running(rig):
    await rig.look(_child("a7"))
    await rig.watch.stop("parked", rig.timeline)
    for _ in range(3):
        await rig.look(_child("a7"))
    [shown] = rig.watch.take_snapshot()["children"]
    assert shown["phase"] == "ABORTED"


@pytest.mark.asyncio
async def test_a_look_that_lands_after_a_stop_does_not_reopen_the_child(rig):
    await rig.look(_child("a7"))
    gate = threading.Event()

    def slow(skip: frozenset[str]) -> Survey:
        gate.wait(5)
        return Survey(gpu=(_child("a7"),))  # began before the abort: still shows RUNNING

    rig.watch._survey = slow
    rig.clock += 60
    await rig.watch.poll(idle=True, timeline=rig.timeline)
    assert await rig.watch.stop("parked", rig.timeline) == ["a7"]
    gate.set()
    await wait_for(rig.watch._call.done)
    await rig.watch.poll(idle=True, timeline=rig.timeline)
    assert await rig.watch.stop("released", rig.timeline) == []
    assert [name for name, _ in rig.aborted] == ["a7"]


@pytest.mark.asyncio
async def test_nothing_is_stopped_while_the_current_look_is_failing_even_if_the_last_good_one_is_recent(rig):
    await rig.look(_child("a7"))
    await rig.look(error="ConnectionError: details down")
    assert await rig.watch.stop("parked", rig.timeline) == []
    assert rig.aborted == []


@pytest.mark.asyncio
async def test_a_stop_that_could_not_be_done_blind_is_done_by_a_later_good_look(rig):
    await rig.look(_child("a7"))
    await rig.look(error="ConnectionError: down")
    assert await rig.watch.stop_for_release("released", rig.timeline) is False
    assert rig.watch.is_stop_pending()
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert rig.aborted == []
    await rig.look(_child("a7"))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert [name for name, _ in rig.aborted] == ["a7"] and not rig.watch.is_stop_pending()
    assert await rig.watch.stop_for_release("released", rig.timeline) is True


@pytest.mark.asyncio
async def test_a_look_with_nothing_to_ask_is_not_a_sign_the_control_plane_is_back(rig):
    await rig.look(_child("a7"))
    await rig.look(error="ConnectionError: down")
    await rig.look(looked=False)  # nothing unclassified left to look at: no call was made
    assert not any("visible again" in row for row in rig.rows())
    assert not rig.watch.is_visible()


@pytest.mark.asyncio
async def test_unreadable_children_are_reported_once_and_left_out_until_the_retry_wait_has_passed(rig):
    await rig.look(_child("a7"), unread=("a5",))
    await rig.look(_child("a7"), unread=("a5",))
    assert sum("cannot read the details of a5" in row for row in rig.rows()) == 1
    assert rig.watch.take_snapshot()["unread"] == ["a5"]
    await rig.look(_child("a7"))
    assert "a5" in rig.surveys[-1]
    rig.clock += _gpu_budget.GPU_RETRY_S
    await rig.look(_child("a7"))
    assert "a5" not in rig.surveys[-1]


@pytest.mark.asyncio
async def test_a_yes_inside_the_bridges_grace_window_is_still_honoured(tmp_path):
    r = Rig(tmp_path, 1.0)
    await r.look(_child("a7", placed_s=3600))
    await r.watch.enforce(r.bridge, r.proc, r.timeline)
    r.clock += _gpu_budget.GPU_ASK_TIMEOUT_S + 10  # past our deadline, inside the bridge's grace
    await r.watch.enforce(r.bridge, r.proc, r.timeline)
    assert r.aborted == [] and not r.watch.closed
    r.answer("ask1", {"id": "ask1", "value": "yes"})
    await r.watch.enforce(r.bridge, r.proc, r.timeline)
    assert r.watch.granted_h == 1.0 and not r.watch.closed and r.aborted == []


@pytest.mark.asyncio
async def test_a_failing_abort_is_reported_once_and_not_retried_every_pass(tmp_path):
    r = Rig(tmp_path, 1.0)
    attempts: list[str] = []

    def boom(name: str, why: str) -> None:
        attempts.append(name)
        raise RuntimeError("abort refused")

    r.watch._abort = boom
    await r.look(_child("a7", placed_s=3600))
    await r.watch.enforce(r.bridge, r.proc, r.timeline)
    r.clock += _gpu_budget.GPU_ASK_TIMEOUT_S + ASK_GRACE_S + 1
    await r.look(_child("a7", placed_s=3700))
    for _ in range(20):
        await r.watch.enforce(r.bridge, r.proc, r.timeline)
    assert sum("could not stop" in row for row in r.rows()) == 1
    assert len(attempts) == 1 and r.watch.is_stop_pending()
    r.clock += _gpu_budget.GPU_RETRY_S
    await r.look(_child("a7", placed_s=3800))
    await r.watch.enforce(r.bridge, r.proc, r.timeline)
    assert len(attempts) == 2


@pytest.mark.asyncio
async def test_a_restart_after_the_ask_expired_waits_for_a_look_before_telling_the_session(tmp_path):
    r = Rig(tmp_path, 1.0)
    await r.look(_child("a7", placed_s=3600))
    await r.watch.enforce(r.bridge, r.proc, r.timeline)
    r.clock += _gpu_budget.GPU_ASK_TIMEOUT_S + ASK_GRACE_S + 10
    r.watch = r.new_watch()  # restarted: no look yet
    await r.watch.enforce(r.bridge, r.proc, r.timeline)
    assert r.proc.submitted == [] and r.aborted == []
    await r.look(_child("a7", placed_s=3700))
    await r.watch.enforce(r.bridge, r.proc, r.timeline)
    assert [name for name, _ in r.aborted] == ["a7"]
    [(text, _)] = r.proc.submitted
    assert "a7" in text and "none were running" not in text


@pytest.mark.parametrize(
    "bad",
    [
        {"children": "x"},
        {"granted_h": "lots"},
        {"children": {"a7": {}}},
        {"ask": {"id": "x"}},
        ["not", "a dict"],
    ],
)
def test_a_corrupt_ledger_starts_empty_instead_of_raising(tmp_path, bad):
    (tmp_path / ".flyte").mkdir()
    (tmp_path / ".flyte" / "gpu.json").write_text(json.dumps(bad))
    watch = _gpu_budget.Watch(tmp_path, 1.0)
    assert (
        watch.count_used_hours() == 0.0 and watch.take_snapshot()["children"] == [] and watch.granted_h == 0.0
    )


@pytest.mark.asyncio
async def test_a_known_gpu_child_unread_in_the_latest_look_is_reported_but_stopped_only_after_a_good_look(
    rig,
):
    await rig.look(_child("a7"))
    await rig.look(unread=("a7",))
    assert [c.name for c in rig.watch.list_in_flight()] == [
        "a7"
    ]  # still possibly holding a GPU: shown, nudged
    assert "a7" in rig.watch.render_nudge_line()
    assert rig.watch.count_in_flight() == 0  # the pump's own listing is not known to count it
    assert await rig.watch.stop_for_release("released", rig.timeline) is False
    assert rig.aborted == [] and rig.watch.is_stop_pending()  # a failed read is not grounds to abort
    await rig.look(_child("a7"))
    assert await rig.watch.stop_for_release("released", rig.timeline) is True
    assert [name for name, _ in rig.aborted] == ["a7"]


@pytest.mark.asyncio
async def test_a_known_gpu_child_missing_from_the_latest_look_is_not_forgotten_but_waits_for_a_look(rig):
    await rig.look(_child("a7"), _child("a8"))
    await rig.look(_child("a8"))
    await rig.watch.stop("parked", rig.timeline)
    assert rig.aborted == [] and rig.watch.is_stop_pending()  # a7 was not read by the latest look
    await rig.look(_child("a7"), _child("a8"))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert sorted(name for name, _ in rig.aborted) == ["a7", "a8"]
    assert not rig.watch.is_stop_pending()


@pytest.mark.asyncio
async def test_an_unread_child_that_the_look_later_reports_finished_is_not_stopped(rig):
    await rig.look(_child("a7"))
    await rig.look(unread=("a7",))
    await rig.look(_child("a7", in_flight=False))
    assert rig.watch.list_in_flight() == ()
    await rig.watch.stop("parked", rig.timeline)
    assert rig.aborted == []


@pytest.mark.asyncio
async def test_a_pending_stop_is_dropped_when_the_state_it_was_for_no_longer_holds(rig):
    await rig.look(_child("a7"))
    await rig.look(error="ConnectionError: down")
    assert await rig.watch.stop_for_release("parked", rig.timeline, state="park") is False
    await rig.look(_child("a7"))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline, holding=frozenset())
    assert rig.aborted == [] and not rig.watch.is_stop_pending()


@pytest.mark.asyncio
async def test_a_pending_stop_still_runs_while_its_state_holds(rig):
    await rig.look(_child("a7"))
    await rig.look(error="ConnectionError: down")
    await rig.watch.stop_for_release("parked", rig.timeline, state="park")
    await rig.look(_child("a7"))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline, holding=frozenset({"park"}))
    assert [name for name, _ in rig.aborted] == ["a7"]


@pytest.mark.asyncio
async def test_a_release_held_for_a_gpu_stop_says_so_once(rig):
    await rig.look(_child("a7"))
    await rig.look(error="ConnectionError: down")
    for _ in range(5):
        assert await rig.watch.stop_for_release("released", rig.timeline, state="release") is False
    assert sum("release is held" in row for row in rig.rows()) == 1


def _rig_in_run(tmp_path: Path, run: str) -> Rig:
    return Rig(tmp_path, allowance_h=2.0, run=run)


@pytest.mark.asyncio
async def test_a_relaunch_keeps_the_last_runs_gpu_hours_but_not_its_children(tmp_path):
    first = _rig_in_run(tmp_path, "r1")
    await first.look(_child("a7", placed_s=1800))
    assert json.loads((tmp_path / _gpu_budget.LEDGER).read_text())["run"] == "r1"

    # The project is launched again: the workspace, and its ledger, come back in a new run.
    second = _rig_in_run(tmp_path, "r2")
    assert second.watch.list_in_flight() == () and second.watch.render_nudge_line() == ""
    assert second.watch.count_used_hours() == 0.5
    (old,) = second.watch.take_snapshot()["children"]
    assert old["name"] == "r1/a7" and old["phase"] == "ENDED WITH RUN"
    await second.look()  # this run's listing has no a7
    assert await second.watch.stop_for_release("released", second.timeline, state="release")
    assert second.aborted == []
    # A child of the new run given the same name is a new child, not the old one reopened.
    await second.look(_child("a7", placed_s=360))
    assert [c.name for c in second.watch.list_in_flight()] == ["a7"]
    assert second.watch.count_used_hours() == pytest.approx(0.6)


@pytest.mark.asyncio
async def test_a_restart_within_the_same_run_keeps_its_children_in_flight(tmp_path):
    first = _rig_in_run(tmp_path, "r1")
    await first.look(_child("a7", placed_s=1800))
    again = _rig_in_run(tmp_path, "r1")
    await again.look()
    assert [c.name for c in again.watch.list_in_flight()] == ["a7"]


def test_the_watch_counts_a_phase_exactly_when_the_pump_listing_does():
    from flyte.models import ActionPhase

    from flyte_agent_factory import _supervise_support

    for phase in ActionPhase:
        pump = any(p in str(phase) for p in _supervise_support._IN_FLIGHT_PHASES)
        assert _gpu_budget.is_counted(phase.name) == pump, phase


# --- a failed details lookup never authorizes a stop ----------------------------------------------------


@pytest.mark.asyncio
async def test_a_mixed_look_defers_every_abort_reports_once_and_holds_the_release(rig):
    await rig.look(_child("a7"))
    await rig.look(_child("a8"), unread=("a7",))  # a7's details failed, a8 reads as in flight
    assert await rig.watch.stop_for_release("released", rig.timeline, state="release") is False
    for _ in range(3):
        await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert rig.aborted == [] and rig.watch.is_stop_pending()
    assert sum("GPU stop deferred" in row and "a7" in row for row in rig.rows()) == 1
    assert sum("release is held" in row for row in rig.rows()) == 1
    await rig.look(_child("a7"), _child("a8"))  # recovered
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert sorted(name for name, _ in rig.aborted) == ["a7", "a8"]
    assert not rig.watch.is_stop_pending()
    assert await rig.watch.stop_for_release("released", rig.timeline, state="release") is True


@pytest.mark.asyncio
async def test_an_unread_child_later_read_as_final_is_resolved_without_an_abort(rig):
    await rig.look(_child("a7"))
    await rig.look(unread=("a7",))
    await rig.watch.stop("parked", rig.timeline)
    assert rig.watch.is_stop_pending()
    await rig.look(_child("a7", in_flight=False))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert rig.aborted == [] and not rig.watch.is_stop_pending()


@pytest.mark.asyncio
async def test_a_child_never_classified_blocks_the_stop_until_a_look_reads_it(rig):
    await rig.look(_child("a7"), unread=("a5",))  # a5 may be a GPU child: nobody knows yet
    await rig.watch.stop("parked", rig.timeline)
    assert rig.aborted == [] and rig.watch.is_stop_pending()
    await rig.look(_child("a7"), non_gpu=("a5",))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert [name for name, _ in rig.aborted] == ["a7"]


@pytest.mark.asyncio
async def test_a_failed_listing_aborts_nothing_and_keeps_the_stop_pending(rig):
    await rig.look(_child("a7"))
    await rig.look(error="ConnectionError: down")
    await rig.watch.stop("parked", rig.timeline)
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert rig.aborted == [] and rig.watch.is_stop_pending()


@pytest.mark.asyncio
async def test_a_restart_with_children_in_flight_and_no_new_look_aborts_nothing(rig):
    await rig.look(_child("a7"), _child("a8"))
    restored = rig.new_watch()
    assert await restored.stop("parked", rig.timeline) == []
    await restored.enforce(rig.bridge, rig.proc, rig.timeline)
    assert rig.aborted == [] and restored.is_stop_pending()


# --- the zero default is enforced: a request, an ask, a grant, and the backstop ---------------------------


def _request(rig: Rig, hours: float = 2.0, why: str = "train a small model") -> str:
    request, new = _gpu_grant.file_request(rig.tmp_path, hours, why, rig.watch.run)
    assert new
    return str(request["id"])


@pytest.fixture
def zero(tmp_path):
    return Rig(tmp_path, allowance_h=0.0)


@pytest.mark.asyncio
async def test_a_request_becomes_an_owner_approval_ask_for_that_many_hours(zero):
    _request(zero, 2.0)
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    [(text, timeout_s, approve)] = zero.asks
    assert (timeout_s, approve) == (_gpu_budget.GPU_ASK_TIMEOUT_S, True)
    assert "2 GPU-hours" in text and "train a small model" in text
    ask = zero.watch.take_snapshot()["ask"]
    assert ask["kind"] == "request" and ask["hours"] == 2.0 and ask["id"] == "ask1"
    assert ask["deadline_at"] == zero.clock + _gpu_budget.GPU_ASK_TIMEOUT_S
    assert json.loads((zero.tmp_path / _gpu_budget.LEDGER).read_text())["ask"] == ask


@pytest.mark.asyncio
async def test_an_owner_yes_grants_the_hours_once_and_tells_the_session(zero):
    request_id = _request(zero, 2.0)
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    zero.answer("ask1", {"id": "ask1", "value": "yes"})
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    assert zero.watch.granted_h == 2.0 and zero.watch.take_snapshot()["ask"] is None
    assert sum("owner approved 2 GPU-hours" in row for row in zero.rows()) == 1
    [(text, label)] = zero.proc.submitted
    assert label == "GPU request" and "approved 2 GPU-hours" in text
    ledger = json.loads((zero.tmp_path / _gpu_budget.LEDGER).read_text())
    assert ledger["granted_h"] == 2.0 and ledger["handled"] == {request_id: "granted"}
    assert len(zero.asks) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["no", "not now"])
async def test_an_owner_no_is_not_a_grant_and_the_session_is_told(zero, value):
    _request(zero)
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    zero.answer("ask1", {"id": "ask1", "value": value})
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    assert zero.watch.granted_h == 0.0 and len(zero.asks) == 1
    [(text, label)] = zero.proc.submitted
    assert label == "GPU request" and "did not approve 2 GPU-hours" in text
    assert sum("not approved" in row for row in zero.rows()) == 1


@pytest.mark.asyncio
async def test_silence_is_not_a_grant_and_the_request_is_not_asked_again(zero):
    _request(zero)
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    zero.clock += _gpu_budget.GPU_ASK_TIMEOUT_S + 1
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    assert zero.proc.submitted == []  # still inside the bridge's grace for a late yes
    zero.clock += ASK_GRACE_S
    for _ in range(3):
        await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    assert zero.watch.granted_h == 0.0 and len(zero.asks) == 1
    [(text, _)] = zero.proc.submitted
    assert "did not answer in time" in text
    zero.answer("ask1", {"id": "ask1", "value": "yes"})  # too late: past the grace window
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    assert zero.watch.granted_h == 0.0 and len(zero.asks) == 1


@pytest.mark.asyncio
async def test_a_yes_inside_the_grace_window_after_the_deadline_still_grants(zero):
    _request(zero)
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    zero.clock += _gpu_budget.GPU_ASK_TIMEOUT_S + ASK_GRACE_S - 1
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    zero.answer("ask1", {"id": "ask1", "decided": {"approve": True}})
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    assert zero.watch.granted_h == 2.0


@pytest.mark.asyncio
async def test_a_second_request_while_an_ask_is_open_does_not_open_a_second_ask(zero):
    first = _request(zero, 2.0)
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    again, new = _gpu_grant.file_request(zero.tmp_path, 3.0, "more", zero.watch.run)
    assert not new and again["id"] == first  # the filing command does not replace a waiting request
    # Even a request file written behind its back opens nothing while the ask is open.
    (zero.tmp_path / _gpu_grant.REQUEST).write_text(
        json.dumps({"id": "other", "hours": 3, "why": "x", "at": 1, "run": zero.watch.run})
    )
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    assert len(zero.asks) == 1


@pytest.mark.asyncio
async def test_a_restart_keeps_the_open_ask_and_a_request_is_never_answered_twice(zero):
    request_id = _request(zero, 2.0)
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    restored = zero.new_watch()
    await restored.enforce(zero.bridge, zero.proc, zero.timeline)
    assert len(zero.asks) == 1 and restored.take_snapshot()["ask"]["request_id"] == request_id
    zero.answer("ask1", {"id": "ask1", "value": "yes"})
    await restored.enforce(zero.bridge, zero.proc, zero.timeline)
    assert restored.granted_h == 2.0
    again = zero.new_watch()  # restarted after the answer: the request file is still there
    await again.enforce(zero.bridge, zero.proc, zero.timeline)
    assert again.granted_h == 2.0 and len(zero.asks) == 1 and again.take_snapshot()["ask"] is None


@pytest.mark.asyncio
async def test_a_request_from_another_run_is_not_asked(tmp_path):
    rig = Rig(tmp_path, allowance_h=0.0, run="r2")
    _gpu_grant.file_request(tmp_path, 1.0, "old", "r1")
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert rig.asks == []


@pytest.mark.asyncio
async def test_an_ordinary_answer_is_never_a_grant(zero):
    zero.answer("ask-human-1", {"id": "ask-human-1", "value": "yes, use a GPU"})
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    assert zero.watch.granted_h == 0.0 and zero.asks == []


@pytest.mark.asyncio
async def test_the_granted_hours_used_up_under_a_zero_allowance_stop_the_child_without_asking(zero):
    _request(zero, 2.0)
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    zero.answer("ask1", {"id": "ask1", "value": "yes"})
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    await zero.look(_child(placed_s=3600))
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    assert zero.aborted == [] and not zero.watch.closed  # one of two hours used
    await zero.look(_child(placed_s=2 * 3600))
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    assert [name for name, _ in zero.aborted] == ["a7"] and zero.watch.closed
    assert len(zero.asks) == 1  # only the session's request ever asked
    assert "the approved 2 GPU-hours are used" in zero.proc.submitted[-1][0]
    _request(zero, 1.0)
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    zero.answer("ask2", {"id": "ask2", "value": "yes"})
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    assert zero.watch.granted_h == 3.0 and not zero.watch.closed  # reopened by the grant


@pytest.mark.asyncio
async def test_the_backstop_waits_for_a_good_look_and_never_touches_unrecorded_names(zero):
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    assert zero.aborted == []
    await zero.look(error="ConnectionError: down")
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    assert zero.aborted == [] and not zero.watch.closed
    await zero.look(_child("a7"))
    await zero.watch.enforce(zero.bridge, zero.proc, zero.timeline)
    assert [name for name, _ in zero.aborted] == ["a7"]


def test_a_ledger_from_the_previous_code_loads_as_a_positive_allowance_ask(tmp_path):
    (tmp_path / ".flyte").mkdir()
    (tmp_path / _gpu_budget.LEDGER).write_text(
        json.dumps(
            {
                "run": "",
                "children": {},
                "non_gpu": [],
                "granted_h": 0,
                "ask": {"id": "old", "deadline_at": 5.0},
            }
        )
    )
    watch = _gpu_budget.Watch(tmp_path, 2.0, now=lambda: 1.0)
    assert watch.take_snapshot()["ask"] == {"id": "old", "deadline_at": 5.0}  # no kind: the allowance kind
    assert watch._handled == {}


@pytest.mark.asyncio
async def test_a_yes_to_a_restored_old_ask_grants_one_allowance(tmp_path):
    (tmp_path / ".flyte").mkdir()
    (tmp_path / _gpu_budget.LEDGER).write_text(
        json.dumps(
            {
                "run": "",
                "children": {},
                "non_gpu": [],
                "granted_h": 0,
                "ask": {"id": "old", "deadline_at": 5.0},
            }
        )
    )
    rig = Rig(tmp_path, allowance_h=2.0)
    (rig.bridge.root / ANSWERS / "old.json").write_text(json.dumps({"id": "old", "value": "yes"}))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert rig.watch.granted_h == 2.0 and rig.proc.submitted == []


def test_the_ledger_carries_what_the_submission_gate_reads(tmp_path):
    rig = Rig(tmp_path, allowance_h=3.0)
    rig.watch._save()
    ledger = json.loads((tmp_path / _gpu_budget.LEDGER).read_text())
    assert ledger["allowance_h"] == 3.0 and ledger["granted_h"] == 0.0 and ledger["closed"] is False


# --- a look is a sweep: complete before any stop acts ---------------------------------------------------


def _names(count: int) -> list[str]:
    return [f"a{n}" for n in range(1, count + 1)]


async def _open_sweep(rig: Rig) -> list[str]:
    """Record a1..a9 as GPU children, then take a look that read a1..a8 and left a9 unreached."""
    names = _names(9)
    await rig.look(*(_child(n) for n in names))
    await rig.look(*(_child(n) for n in names[:8]), unreached=("a9",))
    return names


@pytest.mark.asyncio
async def test_a_look_that_did_not_reach_every_child_holds_the_stop_until_a_continuation_reads_them(rig):
    names = await _open_sweep(rig)
    assert await rig.watch.stop_for_release("released", rig.timeline, state="release") is False
    assert rig.aborted == [] and rig.watch.is_stop_pending()
    assert any("GPU stop deferred" in row and "a9" in row for row in rig.rows())
    assert rig.watch.take_snapshot()["unreached"] == ["a9"]
    await wait_for(lambda: rig.watch._call is not None and len(rig.surveys) > 2)  # started at once
    assert rig.surveys[-1] >= set(names[:8])  # and skips what the sweep has read
    await rig.look(_child("a9"))  # the continuation
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert sorted(n for n, _ in rig.aborted) == sorted(names) and len(rig.aborted) == 9
    assert not rig.watch.is_stop_pending()
    assert rig.watch.take_snapshot()["unreached"] == []


@pytest.mark.asyncio
async def test_a_continuation_starts_on_the_next_pass_not_after_the_poll_interval(rig):
    await _open_sweep(rig)
    # The look that left a9 unreached started its continuation in the same pass: no clock advance, and
    # it skips what the sweep has read.
    assert rig.watch._call is not None and rig.watch._started_at == rig.clock
    assert len(rig.surveys) == 3 and rig.surveys[-1] >= set(_names(8))
    await rig.look(_child("a9"))
    assert rig.watch._sweep is None and rig.watch._call is None  # complete: the poll interval is back


@pytest.mark.asyncio
async def test_a_failed_listing_during_a_sweep_restarts_it(rig):
    await _open_sweep(rig)
    await rig.look(error="ConnectionError: down")
    assert rig.watch.take_snapshot()["unreached"] == []
    first = len(rig.surveys)
    await rig.look(*(_child(n) for n in _names(9)[:8]), unreached=("a9",))
    # The restarted sweep skips nothing it read before the failure.
    assert not rig.surveys[first] & set(_names(8))
    assert rig.watch.take_snapshot()["unreached"] == ["a9"]
    await rig.look(_child("a9"))
    assert {c.name for c in rig.watch._last.gpu} == set(_names(9))


@pytest.mark.asyncio
async def test_an_unreached_child_later_read_as_non_gpu_releases_the_stop(rig):
    await rig.look(*(_child(n) for n in _names(8)), unreached=("a9",))
    await rig.watch.stop("parked", rig.timeline)
    assert rig.aborted == [] and rig.watch.is_stop_pending()
    await rig.look(non_gpu=("a9",))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert sorted(n for n, _ in rig.aborted) == sorted(_names(8))
    assert not rig.watch.is_stop_pending()


@pytest.mark.asyncio
async def test_an_unreached_child_later_read_as_final_is_not_aborted(rig):
    await _open_sweep(rig)
    await rig.watch.stop("parked", rig.timeline)
    await rig.look(_child("a9", in_flight=False))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert "a9" not in [n for n, _ in rig.aborted] and len(rig.aborted) == 8
    assert not rig.watch.is_stop_pending()


@pytest.mark.asyncio
async def test_a_restart_during_a_sweep_stops_nothing_until_a_complete_look(tmp_path):
    first = _rig_in_run(tmp_path, "r1")
    await first.look(*(_child(n) for n in _names(9)))
    await first.look(*(_child(n) for n in _names(8)), unreached=("a9",))
    again = _rig_in_run(tmp_path, "r1")  # the sweep is in memory only: the new process starts over
    assert again.watch.take_snapshot()["unreached"] == []
    await again.watch.stop("parked", again.timeline)
    assert again.aborted == [] and again.watch.is_stop_pending()
    await again.look(*(_child(n) for n in _names(8)), unreached=("a9",))
    await again.watch.stop("parked", again.timeline)
    assert again.aborted == [] and again.watch.is_stop_pending()
    await again.look(_child("a9"))
    await again.watch.enforce(again.bridge, again.proc, again.timeline)
    assert len(again.aborted) == 9 and not again.watch.is_stop_pending()


@pytest.mark.asyncio
async def test_a_child_the_run_does_not_know_holds_the_stop_once_then_is_settled(rig):
    await rig.look(_child("a7"), absent=("a8",))
    await rig.watch.stop("parked", rig.timeline)
    assert rig.aborted == [] and rig.watch.is_stop_pending()
    assert any("GPU stop deferred" in row and "a8" in row for row in rig.rows())
    await rig.look(_child("a7"), absent=("a8",))  # inside the retry wait: not asked again, not settled
    assert "a8" in rig.surveys[-1] and rig.aborted == [] and rig.watch.is_stop_pending()
    rig.clock += _gpu_budget.GPU_RETRY_S
    await rig.look(_child("a7"), absent=("a8",))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert [name for name, _ in rig.aborted] == ["a7"] and not rig.watch.is_stop_pending()
    assert rig.watch.take_snapshot()["absent"] == ["a8"]
    for _ in range(3):
        await rig.look(_child("a7"), absent=("a8",))
    assert sum("a8 still has no action" in row for row in rig.rows()) == 1


@pytest.mark.asyncio
async def test_an_absent_report_within_the_retry_window_does_not_settle(rig):
    await rig.look(_child("a7"), absent=("a8",))
    await rig.watch.stop("parked", rig.timeline)
    rig.clock += _gpu_budget.GPU_RETRY_S - 2 * _gpu_budget.GPU_POLL_S
    await rig.look(_child("a7"), absent=("a8",))
    await rig.watch.enforce(rig.bridge, rig.proc, rig.timeline)
    assert rig.aborted == [] and rig.watch.is_stop_pending()
    assert rig.watch.take_snapshot()["absent"] == []


@pytest.mark.asyncio
async def test_a_settled_absent_name_later_created_is_seen_as_a_new_child(rig):
    await rig.look(_child("a7"), absent=("a8",))
    rig.clock += _gpu_budget.GPU_RETRY_S
    await rig.look(_child("a7"), absent=("a8",))
    assert rig.watch.take_snapshot()["absent"] == ["a8"]
    await rig.look(_child("a7"), _child("a8"))
    assert "a8" in [c.name for c in rig.watch.list_in_flight()]
    assert any("GPU child a8" in row for row in rig.rows())
    assert rig.watch.take_snapshot()["absent"] == []


def _look_like_the_round_3_reproduction(
    tmp_path: Path, get_facts: Any
) -> tuple[_gpu_budget.Watch, list[str], _timeline._Timeline, Survey]:
    aborted: list[str] = []
    timeline = _timeline._Timeline()
    watch = _gpu_budget.Watch(
        tmp_path, 1, abort=lambda name, why: aborted.append(name), now=lambda: 3600, run="run"
    )
    result = _gpu_children.survey(
        "run",
        "supervisor",
        ["a1", "a2"],
        (),
        list_phases=lambda _: {"a1": "RUNNING"},  # the listing lags: a2 is not shown
        get_facts=get_facts,
        now=lambda: 3600,
    )
    watch._absorb(result, timeline, 3600)
    return watch, aborted, timeline, result


_RUNNING_GPU = _gpu_children.Facts(
    1, "L4", True, True, "RUNNING", (_gpu_children.Attempt("RUNNING", 0, None),)
)


@pytest.mark.asyncio
async def test_the_round_3_reproduction(tmp_path):
    watch, aborted, timeline, result = _look_like_the_round_3_reproduction(tmp_path, lambda *_: _RUNNING_GPU)
    assert [c.name for c in result.gpu] == ["a1", "a2"]
    await watch.stop("park", timeline)
    assert sorted(aborted) == ["a1", "a2"] and not watch.is_stop_pending()


@pytest.mark.asyncio
async def test_the_round_3_reproduction_with_a_child_that_cannot_be_read(tmp_path):
    def get_facts(run: str, name: str) -> _gpu_children.Facts:
        if name == "a2":
            raise PermissionError("denied")
        return _RUNNING_GPU

    watch, aborted, timeline, _ = _look_like_the_round_3_reproduction(tmp_path, get_facts)
    await watch.stop("park", timeline)
    assert aborted == [] and watch.is_stop_pending()


@pytest.mark.asyncio
async def test_the_round_3_reproduction_with_a_child_the_run_does_not_know(tmp_path):
    def get_facts(run: str, name: str) -> _gpu_children.Facts:
        if name == "a2":
            raise ConnectError(Code.NOT_FOUND, "no such action")
        return _RUNNING_GPU

    watch, aborted, timeline, result = _look_like_the_round_3_reproduction(tmp_path, get_facts)
    assert result.absent == ("a2",)
    await watch.stop("park", timeline)
    assert aborted == [] and watch.is_stop_pending()
