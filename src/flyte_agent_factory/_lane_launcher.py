"""Connect the lane CLI to frozen requests and the durable remote controller."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from flyte._initialize import get_init_config

from flyte_agent_factory import (
    _capacity,
    _lane_controller,
    _lane_dynamic_remote,
    _lane_shards,
    _lane_snapshot,
    _slow_lane,
    _state_store,
)
from flyte_agent_factory._errors import REMOTE_ERRORS
from flyte_agent_factory._resources import PROFILE_TOML_ENV

INFRASTRUCTURE = 70


class ImageMissing(ValueError):
    """The pod has no FLYTE_INTERNAL_IMAGE: a configuration error, refused before anything is submitted."""


async def run(
    junit: Path | None,
    args: list[str],
    result: Path | None,
    knobs: _slow_lane.Knobs,
    command: list[str] | None = None,
) -> int:
    """Launch or reopen a request without rebuilding its inputs on restart."""
    # The module entrypoint creates __main__.Knobs, distinct from the snapshot's canonical type.
    knobs = _slow_lane.Knobs(knobs.cpus, knobs.max_shards, knobs.target_s, knobs.budget_s)
    deadline = time.time() + knobs.budget_s
    try:
        cap = _capacity.parse_lane_concurrency(os.environ.get(_capacity.LANE_CONCURRENCY_ENV, ""))
    except _capacity.LaneConcurrencyError as exc:
        # Before the infrastructure handler below, which would take this ValueError for the cluster's: it is
        # the profile's, nothing was submitted, and a relaunch fails the same way. EX_CONFIG (78), recorded as
        # the environment's ("setup"), is what the gate and the checks already read as a failure that is
        # neither the change's tests nor capacity.
        reason = f"configuration error: {exc}"
        print(f"slow lane: {reason}; the lane did not run", file=sys.stderr)
        _slow_lane._write_outcome(result, "setup", _slow_lane.SETUP_UNAVAILABLE, reason)
        return _slow_lane.SETUP_UNAVAILABLE
    try:
        store = await asyncio.to_thread(_state_store.current)
        request = os.environ.get("AGENT_FACTORY_LANE_REQUEST_ID", "")
        head = os.environ.get("AGENT_FACTORY_LANE_HEAD", "")
        if request and not head:
            head = await asyncio.to_thread(
                subprocess.check_output,
                [*_slow_lane._GIT, "rev-parse", "HEAD"],
                text=True,
                timeout=10,
            )
            head = head.strip()
        if not request or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
            raise ValueError("remote lanes require a stable request ID and full HEAD")
        lane = "command" if command else _slow_lane._find_marker(args)
        selections = tuple(command or args)
        intent_key = _lane_snapshot._build_snapshot_key(request, lane).replace(
            "lane-snapshots/", "lane-initializations/"
        )
        intent_raw = await asyncio.to_thread(store.read, intent_key, fresh=True)
        intent = json.loads(intent_raw) if intent_raw is not None else None
        try:
            snap = await asyncio.to_thread(_lane_snapshot.open_snapshot, store, request, lane)
        except _lane_snapshot.SnapshotMissing:
            if intent is not None:
                if not isinstance(intent, dict) or intent.get("ready") is not False:
                    raise ValueError("lane initialization state is missing") from None
                snap = _lane_snapshot._decode(intent["snapshot"].encode(), request, lane)
            else:
                snap = None
        if snap is None:
            recover = False
            if command:
                plan = _slow_lane.LanePlan(((),), ((),), (0.0,), (), lane, 0, 0.0)
            else:
                plan = _slow_lane._plan_lane(args, knobs, _slow_lane.Budget(knobs.budget_s))
            config = get_init_config()
            image = os.environ.get("FLYTE_INTERNAL_IMAGE", "")
            # The image Flyte gave this pod, used as given (tag or digest), as Flyte does for its own tasks.
            if not image:
                raise ImageMissing("remote lanes need FLYTE_INTERNAL_IMAGE, the image this pod runs")
            tree, history = await _slow_lane._upload_lane(Path.cwd())
            snap = _lane_snapshot.LaunchSnapshot(
                request, head, lane, plan, deadline, knobs, tree.path, history.path, selections
            )
            binding = _lane_dynamic_remote.LaneBinding(
                config.project or "",
                config.domain or "",
                knobs.cpus,
                True,
                60,
                image,
                os.environ.get(PROFILE_TOML_ENV, ""),
                head,
                snap.tree_uri,
                snap.history_uri,
                "[]",
                "command" if command else "pytest",
                org=config.org or "",
            ).capture_definition()
        else:
            recover = True
            if snap.head != head or snap.pytest_args != selections:
                raise ValueError("request is already bound to different HEAD or arguments")
            key = _lane_snapshot._build_snapshot_key(request, lane).replace(
                "lane-snapshots/", "lane-bindings/"
            )
            raw = await asyncio.to_thread(store.read, key, fresh=True)
            if raw is None and isinstance(intent, dict) and intent.get("ready") is False:
                raw = intent["binding"].encode()
            if raw is None:
                raise ValueError("lane binding is missing")
            binding = _lane_dynamic_remote.LaneBinding(**json.loads(raw)["lane"])
            # Recovery observes the old task without reconstructing it. A new retry must
            # still pass capture_definition against the current implementation and environment.
            _lane_dynamic_remote._check_namespace(binding)
        print(
            f"slow lane: {snap.plan.file_count} test files, about {snap.plan.total_seconds:.0f}s, "
            f"in {len(snap.plan.shards)} shards of {snap.config.cpus} CPUs "
            f"(budget {snap.config.budget_s}s)",
            file=sys.stderr,
        )
        controller = await asyncio.to_thread(
            _lane_controller.Controller, store, snap, binding, request, cap, recover=recover
        )
        ends = await controller.run(reports=True)
    except asyncio.CancelledError:
        _slow_lane._write_outcome(
            result, "infrastructure", INFRASTRUCTURE, "launcher cancelled; recover the same request"
        )
        raise
    except _slow_lane.UploadFailed:
        raise
    except ImageMissing as exc:
        # Like LaneConcurrencyError: nothing was uploaded or submitted and a relaunch fails the same way, so
        # EX_CONFIG (78) as the environment's ("setup"), not infrastructure that may still be running.
        reason = f"configuration error: {exc}"
        print(f"slow lane: {reason}; the lane did not run", file=sys.stderr)
        _slow_lane._write_outcome(result, "setup", _slow_lane.SETUP_UNAVAILABLE, reason)
        return _slow_lane.SETUP_UNAVAILABLE
    except (*REMOTE_ERRORS, TypeError, subprocess.SubprocessError) as exc:
        reason = f"remote lane infrastructure: {exc}"
        print(reason, file=sys.stderr)
        _slow_lane._write_outcome(result, "infrastructure", INFRASTRUCTURE, reason)
        return INFRASTRUCTURE
    shards = [list(s) for s in snap.plan.shards]
    if any(end.problem == "infrastructure" for end in ends):
        reason = "; ".join(end.tail for end in ends if end.problem == "infrastructure")
        print(f"slow lane: {reason}; recover the same request", file=sys.stderr)
        _slow_lane._write_junit(junit, [e for e in ends if not e.problem])
        _slow_lane._write_outcome(result, "infrastructure", INFRASTRUCTURE, reason)
        _slow_lane._print_verdict(ends, INFRASTRUCTURE, snap.config)
        return INFRASTRUCTURE
    code = _slow_lane._end_lane(ends, shards, junit, result, snap.config)
    if not command and all(not e.problem and e.code not in range(1, 5) for e in ends):
        _lane_shards.record_durations(_lane_shards.merge_junit(e.junit for e in ends), Path.cwd(), lane)
    return code
