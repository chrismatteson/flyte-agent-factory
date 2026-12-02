"""The pump and GPU children: not "waiting", named in the nudge, stopped at park and at release."""

from __future__ import annotations

import json
from typing import Any

import flyte
import pytest
from connectrpc.code import Code
from connectrpc.errors import ConnectError

from flyte_agent_factory import (
    _gpu_budget,
    _gpu_children,
    _inbox,
    _profile_compute,
    _supervise_support,
    child,
)
from flyte_agent_factory._gpu_children import Attempt, Facts
from tests.test_release import HALF_HOUR, Bridge, Rig, passed


@pytest.fixture(autouse=True)
def offline_report(monkeypatch):
    async def _aio(*_a, **_k) -> None:
        return None

    monkeypatch.setattr(flyte.report, "replace", type("R", (), {"aio": staticmethod(_aio)}))


class Gpu:
    """The run as the control plane would show it: phases and request facts per action name."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rig: Rig) -> None:
        self.rig = rig
        self.phases: dict[str, str] = {}
        self.facts: dict[str, Facts] = {}
        self.fail = ""
        self.fail_details: set[str] = set()
        self.hide: set[str] = set()  # actions the listing omits (it can lag), though their details exist
        self.aborted: list[str] = []
        # The watch's clock is the pump's: staleness and retry waits are then driven by `advance`.
        # These tests are about park, release and the nudge, with GPU work already approved: at the default
        # of zero the supervisor stops a GPU child at once (tests/test_gpu_budget.py).
        monkeypatch.setattr(_profile_compute, "read_allowance", lambda profile: 1000.0)
        monkeypatch.setattr(_gpu_budget, "time", rig.clock)
        monkeypatch.setattr(_gpu_budget, "GPU_POLL_S", 0)
        monkeypatch.setattr(_gpu_budget, "GPU_SCAN_S", 0)
        self.watch: _gpu_budget.Watch | None = None
        poll = _gpu_budget.Watch.poll

        async def watching(watch: _gpu_budget.Watch, **kwargs: Any) -> None:
            self.watch = watch  # the pump makes its own: this is how the test reaches the look in flight
            await poll(watch, **kwargs)

        monkeypatch.setattr(_gpu_budget.Watch, "poll", watching)
        rig.in_flight.append(self._is_look_out)
        monkeypatch.setattr(_gpu_budget.Watch, "_survey_here", lambda watch, skip: self._survey(skip))
        monkeypatch.setattr(
            _gpu_budget.Watch, "_abort_here", lambda watch, name, why: self.aborted.append(name)
        )

    def _is_look_out(self) -> bool:
        call = self.watch._call if self.watch is not None else None
        return call is not None and not call.done()

    def _survey(self, skip: frozenset[str]) -> _gpu_children.Survey:
        # What `_survey_here` does, with this run's fakes: its own action and run come from a task context.
        recorded = child.recorded_children(self.rig.workspace or "", "a1")
        return _gpu_children.survey("run1", "a1", recorded, skip, list_phases=self._list, get_facts=self._get)

    def _list(self, run_name: str) -> dict[str, str]:
        if self.fail:
            raise ConnectionError(self.fail)
        return {name: phase for name, phase in self.phases.items() if name not in self.hide}

    def _get(self, run_name: str, name: str) -> Facts:
        if name in self.fail_details:
            raise PermissionError(f"details of {name} denied")
        if name not in self.facts:
            raise ConnectError(Code.NOT_FOUND, f"no action {name} in this run")
        return self.facts[name]

    def submit(self, name: str, *, gpus: int, phase: str = "RUNNING", record: bool = True) -> None:
        assert self.rig.workspace is not None
        if record:
            child.record_child(self.rig.workspace, "a1", name)
        self.phases[name] = phase
        self.facts[name] = Facts(
            gpus, "L4" if gpus else "", True, True, phase, (Attempt("RUNNING", 0.0, None),)
        )
        self.count()

    def count(self) -> None:
        """What the pump's own listing counts: running or queued, whatever else the child is."""
        self.rig.children = sum(1 for p in self.phases.values() if p in ("RUNNING", "QUEUED"))


@pytest.fixture
def run(monkeypatch, tmp_path):
    rig = Rig(monkeypatch, tmp_path)
    # Count the listing for real: `Rig` fakes it by `rig.children`, which `Gpu.submit` keeps in step.
    return rig, Gpu(monkeypatch, rig)


async def quiet_session(rig: Rig) -> None:
    rig.bridge = Bridge([])
    rig.start()


@pytest.mark.asyncio
async def test_a_session_with_only_a_gpu_child_in_flight_is_nudged_and_the_nudge_names_it(run):
    rig, gpu = run
    gpu.submit("a7", gpus=1)
    await quiet_session(rig)
    await rig.advance(1500)
    assert rig.proc.submitted, (rig.rows(), rig.timeline._activity, gpu.rig.children)
    assert "GPU children running: a7 (1 x L4, spot," in rig.proc.submitted[0]
    assert "waiting on" not in (rig.timeline._activity or "")
    await rig.finish()


@pytest.mark.asyncio
async def test_a_session_waiting_on_a_cpu_child_is_still_not_nudged(run):
    rig, gpu = run
    gpu.submit("a7", gpus=0)
    await quiet_session(rig)
    await rig.advance(1500)
    assert rig.proc.submitted == []
    assert "waiting on 1 child action" in (rig.timeline._activity or "")
    await rig.finish()


@pytest.mark.asyncio
async def test_parking_stops_exactly_the_recorded_gpu_children(run):
    rig, gpu = run
    gpu.submit("a7", gpus=1)
    gpu.submit("a8", gpus=0, phase="SUCCEEDED")
    # Another pod's child: running a GPU, but not in this caller's record.
    gpu.submit("a9", gpus=1, record=False)
    gpu.rig.children -= 1  # ...and not counted here, so only a7 keeps the session from being "idle"
    gpu.phases.update({"a0": "RUNNING", "a1": "RUNNING"})
    gpu.facts.update({"a0": gpu.facts["a7"], "a1": gpu.facts["a7"]})
    await quiet_session(rig)
    await rig.advance(6 * 3600)
    assert any("parked" in row for row in rig.rows()), rig.rows()
    assert gpu.aborted == ["a7"]
    assert sum("stopped GPU child a7" in row for row in rig.rows()) == 1
    await rig.finish()


@pytest.mark.asyncio
async def test_the_release_after_a_passed_review_stops_the_gpu_children_first(run):
    rig, gpu = run
    gpu.submit("a7", gpus=1)
    await passed(rig)
    await rig.advance(HALF_HOUR + 600)
    assert rig.released, rig.rows()
    assert gpu.aborted == ["a7"]
    rows = rig.rows()
    stopped = next(i for i, row in enumerate(rows) if "stopped GPU child a7" in row)
    assert stopped < next(i for i, row in enumerate(rows) if row.startswith("💤 released after"))
    await rig.finish()


@pytest.mark.asyncio
async def test_a_restart_with_gpu_children_in_flight_stops_nothing(run):
    rig, gpu = run
    assert rig.workspace is not None
    ledger = rig.workspace / ".flyte" / "gpu.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps(
            {
                "children": {
                    "a7": {
                        "gpus": 1,
                        "accelerator": "L4",
                        "spot": True,
                        "placed_s": 600,
                        "final": False,
                        "max_runtime": True,
                    }
                },
                "non_gpu": [],
                "granted_h": 0.0,
                "ask": None,
                "closed": False,
            }
        )
    )
    gpu.fail = "ConnectionError: no route"  # and the control plane is not answering yet
    await passed(rig)
    await rig.advance(HALF_HOUR + 600)
    assert gpu.aborted == []
    assert sum("not visible; nothing stopped" in row for row in rig.rows()) <= 1
    await rig.finish()


def test_the_nudge_text_appends_the_gpu_line_to_every_nudge_and_only_then():
    line = "GPU children running: a7 (1 x L4, spot, 42m)."
    assert _supervise_support._nudge_text(1, "") == _supervise_support._NUDGE
    assert _supervise_support._nudge_text(1, "", line) == f"{_supervise_support._NUDGE} {line}"
    later: Any = _supervise_support._nudge_text(2, "2 commits are not pushed", line)
    assert later.endswith(line) and "2 commits are not pushed" in later
    assert _supervise_support._nudge_text(2, "x") == _supervise_support._nudge_text(2, "x", "")


@pytest.mark.asyncio
async def test_a_paused_gpu_child_is_not_taken_off_the_count_of_a_running_cpu_child(run):
    rig, gpu = run
    gpu.submit("a7", gpus=1, phase="PAUSED")  # the pump's listing does not count a paused child
    gpu.submit("a8", gpus=0)
    await quiet_session(rig)
    await rig.advance(1500)
    assert rig.proc.submitted == []
    assert "waiting on 1 child action" in (rig.timeline._activity or "")
    await rig.finish()


@pytest.mark.asyncio
async def test_a_finished_gpu_child_seen_while_the_look_fails_does_not_hide_a_cpu_child(run):
    rig, gpu = run
    gpu.submit("a7", gpus=1)
    await quiet_session(rig)
    await rig.advance(120)  # one good look: a7 is running
    gpu.fail = "ConnectionError: details down"
    gpu.phases["a7"] = "SUCCEEDED"
    gpu.submit("a8", gpus=0)
    await rig.advance(1500)
    assert rig.proc.submitted == []
    await rig.finish()


@pytest.mark.asyncio
async def test_a_park_while_blind_stops_nothing_then_a_good_look_stops_it_before_the_release(run):
    rig, gpu = run
    gpu.submit("a7", gpus=1, phase="PAUSED")  # holds its GPU, but the session is not waiting on it
    await quiet_session(rig)
    await rig.advance(600)
    gpu.fail = "ConnectionError: details down"
    await rig.advance(6 * 3600)
    rows = rig.rows()
    assert any("parked" in row for row in rows), rows
    assert gpu.aborted == [] and not rig.released, rows
    assert sum("not visible; nothing stopped" in row for row in rows) == 1
    gpu.fail = ""
    await rig.advance(3600)
    assert gpu.aborted == ["a7"]
    assert sum("stopped GPU child a7" in row for row in rig.rows()) == 1
    await rig.advance(3600)
    assert rig.released, rig.rows()
    await rig.finish()


@pytest.mark.asyncio
async def test_a_passed_review_is_not_released_while_a_gpu_stop_waits_for_a_look(run):
    rig, gpu = run
    gpu.submit("a7", gpus=1, phase="PAUSED")
    await passed(rig)
    await rig.advance(120)  # one good look: a7 is known
    gpu.fail = "ConnectionError: details flaky"
    await rig.advance(HALF_HOUR + 600)
    assert not rig.released and gpu.aborted == []
    gpu.fail = ""
    await rig.advance(600)
    assert gpu.aborted == ["a7"] and rig.released
    await rig.finish()


@pytest.mark.asyncio
async def test_a_park_stops_nothing_while_one_childs_details_fail_and_stops_the_rest_once_they_read(run):
    rig, gpu = run
    gpu.submit("a5", gpus=0, phase="SUCCEEDED")
    gpu.fail_details = {"a5"}
    gpu.submit("a7", gpus=1)
    await quiet_session(rig)
    await rig.advance(6 * 3600)
    # a5 may be a GPU child: the park does not abort a7 on a look that could not read it.
    assert gpu.aborted == [], rig.rows()
    assert any("GPU stop deferred" in row and "a5" in row for row in rig.rows())
    gpu.fail_details = set()
    await rig.advance(3600)
    assert gpu.aborted == ["a7"]
    await rig.finish()


@pytest.mark.asyncio
async def test_a_pending_park_stop_is_dropped_when_the_session_speaks_again(run):
    rig, gpu = run
    gpu.submit("a7", gpus=1, phase="PAUSED")
    await quiet_session(rig)
    await rig.advance(600)
    gpu.fail = "ConnectionError: down"
    for _ in range(2000):
        await rig.advance(30)
        if any("parked:" in row for row in rig.rows()):
            break
    assert any("parked:" in row for row in rig.rows()), rig.rows()
    assert gpu.aborted == []
    rig.bridge._notes.append("back: resuming the GPU training")
    await rig.advance(60)
    gpu.fail = ""
    await rig.advance(300)
    assert gpu.aborted == [], rig.rows()
    await rig.finish()


@pytest.mark.asyncio
async def test_direction_during_a_held_release_drops_the_pending_stop(run):
    rig, gpu = run
    gpu.submit("a7", gpus=1, phase="PAUSED")
    await passed(rig)
    await rig.advance(120)
    gpu.fail = "ConnectionError: flaky"
    await rig.advance(HALF_HOUR + 600)
    assert not rig.released and gpu.aborted == []
    assert sum("release is held" in row for row in rig.rows()) == 1
    _inbox._record_direction("please train another epoch on the GPU child", "Union", rig.timeline)
    await rig.advance(60)
    gpu.fail = ""
    await rig.advance(240)
    assert gpu.aborted == [] and not rig.released, rig.rows()
    await rig.finish()


@pytest.mark.asyncio
async def test_the_session_speaking_during_a_held_release_drops_the_pending_stop(run):
    rig, gpu = run
    gpu.submit("a7", gpus=1, phase="PAUSED")
    await passed(rig)
    await rig.advance(120)
    gpu.fail = "ConnectionError: flaky"
    await rig.advance(HALF_HOUR + 600)
    assert not rig.released and gpu.aborted == []
    rig.bridge._notes.append("back: resuming the GPU training")
    await rig.advance(60)
    gpu.fail = ""
    await rig.advance(240)
    assert gpu.aborted == [] and not rig.released, rig.rows()
    await rig.finish()


@pytest.mark.asyncio
async def test_a_known_gpu_child_whose_details_fail_once_is_stopped_before_the_release(run):
    rig, gpu = run
    gpu.submit("a7", gpus=1, phase="PAUSED")
    await passed(rig)
    await rig.advance(HALF_HOUR - 240)
    gpu.fail_details = {"a7"}
    await rig.advance(600)
    assert not (rig.released and gpu.aborted == []), rig.rows()
    gpu.fail_details = set()
    await rig.advance(3600)
    assert gpu.aborted == ["a7"] and rig.released
    await rig.finish()


@pytest.mark.asyncio
async def test_a_gpu_child_waiting_for_resources_does_not_keep_a_quiet_session_from_its_nudge(run):
    rig, gpu = run
    gpu.submit("a7", gpus=1, phase="WAITING_FOR_RESOURCES")
    rig.children = 1  # the pump's listing counts it: "WAITING" is in "ActionPhase.WAITING_FOR_RESOURCES"
    await quiet_session(rig)
    await rig.advance(1500)
    assert rig.proc.submitted and "a7" in rig.proc.submitted[0], rig.rows()
    await rig.finish()


@pytest.mark.asyncio
async def test_direction_to_a_session_parked_for_ever_drops_its_pending_park_stop(run, monkeypatch):
    monkeypatch.setenv("AGENT_FACTORY_PARK_RELEASE_MIN", "0")
    rig, gpu = run
    gpu.submit("a7", gpus=1, phase="PAUSED")
    await quiet_session(rig)
    await rig.advance(600)
    gpu.fail = "ConnectionError: down"
    for _ in range(2000):
        await rig.advance(30)
        if any("parked:" in row for row in rig.rows()):
            break
    assert any("parked:" in row for row in rig.rows()), rig.rows()
    assert gpu.aborted == []
    await rig.advance(120)
    _inbox._record_direction("keep the GPU child running, I will look at it tomorrow", "Union", rig.timeline)
    await rig.advance(60)
    gpu.fail = ""
    await rig.advance(300)
    assert gpu.aborted == [], rig.rows()
    await rig.finish()


@pytest.mark.asyncio
async def test_a_park_stops_all_gpu_children_when_one_look_cannot_read_them_all(run, monkeypatch):
    monkeypatch.setattr(_gpu_children, "MAX_DETAILS_PER_LOOK", 2)
    rig, gpu = run
    for n in range(5, 10):
        gpu.submit(f"a{n}", gpus=1)
    await quiet_session(rig)
    await rig.advance(6 * 3600)
    assert any("parked" in row for row in rig.rows()), rig.rows()
    assert sorted(gpu.aborted) == ["a5", "a6", "a7", "a8", "a9"]
    await rig.finish()


@pytest.mark.asyncio
async def test_a_release_stops_all_gpu_children_when_one_look_cannot_read_them_all(run, monkeypatch):
    monkeypatch.setattr(_gpu_children, "MAX_DETAILS_PER_LOOK", 2)
    rig, gpu = run
    for n in range(5, 10):
        gpu.submit(f"a{n}", gpus=1)

    def abort(watch: _gpu_budget.Watch, name: str, why: str) -> None:
        # As the control plane would: an aborted child leaves the pump's running count. The stop may land
        # on a pass after the release check (the sweep was open then), and only then can the release follow.
        gpu.aborted.append(name)
        gpu.phases[name] = "ABORTED"
        gpu.count()

    monkeypatch.setattr(_gpu_budget.Watch, "_abort_here", abort)
    await passed(rig)
    await rig.advance(HALF_HOUR + 600)
    # The sweep takes several calls, each a worker thread racing the fake clock: allow it a bounded hour.
    for _ in range(60):
        if rig.released:
            break
        await rig.advance(60)
    assert rig.released, rig.rows()
    assert sorted(gpu.aborted) == ["a5", "a6", "a7", "a8", "a9"]
    await rig.finish()


@pytest.mark.asyncio
async def test_a_recorded_child_the_listing_omits_is_still_stopped_at_park(run):
    rig, gpu = run
    gpu.submit("a7", gpus=1)
    gpu.hide.add("a7")
    await quiet_session(rig)
    await rig.advance(6 * 3600)
    assert any("parked" in row for row in rig.rows()), rig.rows()
    assert gpu.aborted == ["a7"]
    await rig.finish()


@pytest.mark.asyncio
async def test_a_recorded_child_the_listing_omits_is_still_stopped_at_release(run, monkeypatch):
    rig, gpu = run
    gpu.submit("a7", gpus=1)
    gpu.hide.add("a7")

    def abort(watch: _gpu_budget.Watch, name: str, why: str) -> None:
        gpu.aborted.append(name)
        gpu.phases[name] = "ABORTED"
        gpu.count()

    monkeypatch.setattr(_gpu_budget.Watch, "_abort_here", abort)
    await passed(rig)
    await rig.advance(HALF_HOUR + 600)
    for _ in range(60):
        if rig.released:
            break
        await rig.advance(60)
    assert rig.released, rig.rows()
    assert gpu.aborted == ["a7"]
    await rig.finish()


@pytest.mark.asyncio
async def test_a_stale_recorded_name_holds_the_first_stop_then_is_settled(run, monkeypatch):
    # The park comes well after the first look: a longer retry wait keeps `old` unsettled until then.
    monkeypatch.setattr(_gpu_budget, "GPU_RETRY_S", 4 * 3600)
    rig, gpu = run
    assert rig.workspace is not None
    gpu.submit("a7", gpus=1)
    child.record_child(rig.workspace, "a1", "old")  # a name no action has: a failed submission, an old run
    await quiet_session(rig)
    for _ in range(2000):
        await rig.advance(30)
        if any("parked:" in row for row in rig.rows()):
            break
    assert any("GPU stop deferred" in row and "old" in row for row in rig.rows()), rig.rows()
    assert gpu.aborted == []
    await rig.advance(_gpu_budget.GPU_RETRY_S + 60)
    for _ in range(20):  # a worker thread races the fake clock: a bounded few more passes
        if gpu.aborted:
            break
        await rig.advance(60)
    assert gpu.aborted == ["a7"], rig.rows()
    await rig.advance(3600)
    assert gpu.aborted == ["a7"]
    assert sum("stopped GPU child a7" in row for row in rig.rows()) == 1
    await rig.finish()
