"""Durable controller for named lane shard runs."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any, cast

from flyte_agent_factory import (
    _lane_admission,
    _lane_claims,
    _lane_dynamic_remote,
    _lane_permit,
    _lane_recovery,
    _lane_remote,
    _lane_report,
    _lane_snapshot,
    _state_store,
)
from flyte_agent_factory._errors import REMOTE_ERRORS

log = logging.getLogger(__name__)

#: The longest one remote lookup, outputs read or abort may take before it is retried.
CALL_CAP_S = 10.0

#: After a submit raised, how long Flyte may go on not knowing the child before the shard fails with the
#: submit error rather than waiting out the lane deadline. A submit that reached Flyte appears well inside it.
SUBMIT_GRACE_S = 60.0


class NoSlot(_lane_remote.RetryLater):
    """No child runs for the shard: waiting for a concurrency slot used up the budget, or the request closed.

    Closed: another shard, of either lane, found no capacity, so this one was never submitted, or its child
    was aborted while still queued (a confirmed terminal abort).
    """


class Controller:
    """Run a frozen lane with durable admission and submission ownership.

    The owner must be stable across restarts; it does not fence overlapping controllers.
    The backend cannot condition an abort on still being queued, so the run may
    start between the last observation and the abort.
    The binding must contain a captured task definition and immutable image reference.
    Reopening a request requires recover=True so missing durable state fails closed.
    """

    def __init__(
        self,
        store: _state_store.Store,
        snapshot: _lane_snapshot.LaunchSnapshot,
        binding: _lane_dynamic_remote.LaneBinding,
        owner: str,
        cap: int | None,
        *,
        factory: Callable[[_lane_dynamic_remote.LaneBinding], _lane_remote.Backend] | None = None,
        delay: float = 1.0,
        attempts: int = 2,
        recover: bool = False,
    ) -> None:
        if not owner or delay <= 0 or attempts < 1:
            raise ValueError("invalid controller settings")
        if (binding.tree_uri, binding.history_uri) != (snapshot.tree_uri, snapshot.history_uri):
            raise ValueError("binding and snapshot files differ")
        self.snapshot = snapshot
        self.binding, self.owner, self.delay, self.attempts = binding, owner, delay, attempts
        self.recover = recover
        claims = _lane_claims.StateClaims(store, binding.org, binding.project, binding.domain)
        self.factory = factory or (lambda b: _lane_dynamic_remote.DynamicLaneBackend(b, claims))
        self.admission = _lane_admission.Admission(store, snapshot.request_id, cap, _defer=True)
        plan = _lane_recovery.Plan(
            snapshot.request_id,
            snapshot.head,
            snapshot.lane,
            tuple(s or ("<empty>",) for s in snapshot.plan.shards),
            len(snapshot.plan.shards) * attempts,
            snapshot.config.budget_s,
        )
        self.journal = _lane_recovery.Journal(store, plan, _defer=True)
        self._journal_deadline: float | None = None  # read once; see `_read_seconds_left`
        snapshot_key = _lane_snapshot._build_snapshot_key(snapshot.request_id, snapshot.lane)
        binding_key = snapshot_key.replace("lane-snapshots/", "lane-bindings/")
        encoded = binding.serialize("binding").encode()

        # Bucket and volume transactions commit one key at a time; the intent lets a restart
        # finish the same frozen inputs without repairing incomplete legacy state.
        intent_key = snapshot_key.replace("lane-snapshots/", "lane-initializations/")
        snapshot_body = _lane_snapshot._encode(snapshot)
        admission_body = self.admission._encode({})

        def record_intent(view: _state_store.SnapshotView) -> tuple[dict[str, bytes | None], bytes | None]:
            raw = view.read(intent_key)
            if raw is not None:
                return {}, raw
            stored_snapshot = view.read(snapshot_key)
            stored_binding = view.read(binding_key)
            stored_journal = view.read(self.journal.key)
            admission = view.read(self.admission.key)
            entries = self.admission._decode(admission) if admission is not None else {}
            if stored_snapshot is not None or stored_binding is not None or stored_journal is not None:
                # Older controllers have no intent record. Never repair their partial state.
                if (
                    stored_snapshot is None
                    or stored_binding is None
                    or stored_journal is None
                    or admission is None
                ):
                    raise ValueError("lane initialization state is missing")
                if _lane_snapshot._decode(stored_snapshot, snapshot.request_id, snapshot.lane) != snapshot:
                    raise ValueError("snapshot differs from stored inputs")
                if stored_binding != encoded:
                    raise ValueError("lane binding changed")
                if _lane_recovery._decode(stored_journal).plan != plan:
                    raise ValueError("existing plan differs from requested plan")
                return {}, None
            if recover:
                raise ValueError("lane initialization state is missing")
            if any(entry["lane"] == snapshot.lane for entry in entries.values()):
                raise ValueError("incomplete lane initialization")
            journal = _lane_recovery._encode(_lane_recovery.State(plan, (), time.time() + plan.wall_timeout))
            raw = json.dumps(
                {
                    "version": 1,
                    "ready": False,
                    "snapshot": snapshot_body.decode(),
                    "binding": encoded.decode(),
                    "journal": journal.decode(),
                    "admission": admission_body.decode(),
                },
                sort_keys=True,
            ).encode()
            return {intent_key: raw}, raw

        raw = store.transact(record_intent, "initialize lane")
        if raw is not None:
            try:
                saved = json.loads(raw)
                if (
                    not isinstance(saved, dict)
                    or set(saved) != {"version", "ready", "snapshot", "binding", "journal", "admission"}
                    or type(saved["version"]) is not int
                    or saved["version"] != 1
                    or type(saved["ready"]) is not bool
                ):
                    raise ValueError("invalid lane initialization")
                if saved["snapshot"].encode() != snapshot_body:
                    raise ValueError("snapshot differs from stored inputs")
                if saved["binding"].encode() != encoded:
                    raise ValueError("lane binding changed")
                if saved["admission"].encode() != admission_body:
                    raise ValueError("lane admission changed")
                journal_body = saved["journal"].encode()
                if _lane_recovery._decode(journal_body).plan != plan:
                    raise ValueError("existing plan differs from requested plan")
            except (TypeError, KeyError, AttributeError, UnicodeError) as exc:
                raise ValueError("invalid lane initialization") from exc

            records = (
                (snapshot_key, snapshot_body),
                (binding_key, encoded),
                (self.journal.key, journal_body),
                (self.admission.key, admission_body),
            )
            for key, body in records:

                def ensure(
                    view: _state_store.SnapshotView, key: str = key, body: bytes = body
                ) -> tuple[dict[str, bytes | None], None]:
                    current = view.read(key)
                    marker = view.read(intent_key)
                    if marker is None:
                        raise ValueError("lane initialization state is missing")
                    marker_data = json.loads(marker)
                    if current is None:
                        if marker_data.get("ready") is not False:
                            raise ValueError("lane initialization state is missing")
                        return {key: body}, None
                    if key == self.admission.key:
                        self.admission._decode(current)
                    elif key == self.journal.key:
                        if _lane_recovery._decode(current).plan != plan:
                            raise ValueError("existing plan differs from requested plan")
                    elif current != body:
                        raise ValueError("lane initialization inputs changed")
                    return {}, None

                store.transact(ensure, "complete lane initialization")

            def finish(view: _state_store.SnapshotView) -> tuple[dict[str, bytes | None], None]:
                marker = view.read(intent_key)
                if marker is None:
                    raise ValueError("lane initialization state is missing")
                data = json.loads(marker)
                if data.get("ready") is True:
                    return {}, None
                if data != saved or any(view.read(key) is None for key, _ in records):
                    raise ValueError("lane initialization state is missing")
                data["ready"] = True
                return {intent_key: json.dumps(data, sort_keys=True).encode()}, None

            store.transact(finish, "finish lane initialization")

    def _build_binding(self, shard: int, *, reports: bool = False) -> _lane_dynamic_remote.LaneBinding:
        args = [*self.snapshot.plan.where, *self.snapshot.plan.selections[shard], *self.snapshot.pytest_args]
        if (
            reports
            and self.binding.mode == "pytest"
            and not any(arg.startswith("-m") for arg in self.snapshot.pytest_args)
        ):
            args = ["-m", "slow", *args]
        return replace(self.binding, pytest_args=json.dumps(args))

    async def run(self, *, reports: bool = False) -> list[Any]:
        """Return each shard's output; unresolved remote work raises RetryLater."""
        authorized: set[int] = set()
        tasks = [
            asyncio.create_task(
                self._run_report(i, authorized) if reports else self._run_shard_attempts(i, authorized)
            )
            for i in range(len(self.snapshot.plan.shards))
        ]
        cancelled = False
        try:
            return list(await asyncio.gather(*tasks))
        except BaseException as exc:
            cancelled = isinstance(exc, asyncio.CancelledError)
            try:
                if cancelled and authorized:
                    await asyncio.to_thread(self.journal.begin_cancel, "controller cancelled")
            except (*REMOTE_ERRORS, TypeError):
                # Cancellation must still reach every shard if the journal is unavailable.
                pass
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            raise
        finally:
            if self.recover:
                try:
                    if cancelled or await self._read_seconds_left() <= 0:
                        await asyncio.wait_for(self._reconcile_recovered(), 30)
                except (*REMOTE_ERRORS, TypeError):
                    # Unconfirmed attempts keep their permits for the next recovery.
                    pass

    async def _reconcile_recovered(self) -> None:
        state = await asyncio.to_thread(self.journal.read)
        admitted = await asyncio.to_thread(
            self.admission.list_owned,
            self.snapshot.request_id,
            self.snapshot.head,
            self.snapshot.lane,
            self.owner,
        )
        attempts = {(a.shard, a.number): a for a in state.attempts}
        cleanup = []
        for shard, number, execution in admitted:
            attempt = attempts.get((shard, number))
            if attempt and (
                attempt.remote != execution or attempt.submission_owner not in (None, self.owner)
            ):
                raise ValueError("admission and journal differ")
            if attempt and attempt.submission_owner is None:
                await asyncio.to_thread(
                    self.admission.reclaim_unclaimed, self.journal, shard, number, self.owner, execution
                )
                continue
            binding = self._build_binding(shard)
            if execution.binding:
                binding = _lane_dynamic_remote.LaneBinding(**json.loads(execution.binding)["lane"])
                if attempt:
                    binding = self._rebuild_submitted_binding(binding, attempt.submitted_runtime_s)
            cleanup.append(
                self._cancel(self.factory(binding), execution, shard, number, journaled=attempt is not None)
            )
        await asyncio.gather(*cleanup)

    def _acquire(
        self,
        shard: int,
        number: int,
        execution: _lane_recovery.RemoteExecution,
        handoff: tuple[int, _lane_recovery.TerminalEvidence] | None = None,
    ) -> bool:
        # Only a retry hands a permit over; every other call is the plain acquire.
        options = {} if handoff is None else {"handoff": handoff}
        try:
            return self.admission.acquire(
                self.snapshot.request_id,
                self.snapshot.head,
                self.snapshot.lane,
                shard,
                number,
                self.owner,
                execution,
                **options,
            )
        finally:
            # Cancellation does not stop a to_thread transaction. If it finishes after
            # cleanup, release its late permit against the durable journal tombstone.
            state = self.journal.read()
            if any(
                (a.shard, a.number, a.remote, a.submission_owner, a.charged)
                == (shard, number, execution, None, 0)
                for a in state.attempts
            ):
                self.admission.reclaim_unclaimed(self.journal, shard, number, self.owner, execution)

    @staticmethod
    def _rebuild_submitted_binding(
        binding: _lane_dynamic_remote.LaneBinding, runtime_seconds: int | None
    ) -> _lane_dynamic_remote.LaneBinding:
        """Return the binding the attempt's child was submitted with.

        The journal and the admission freeze the binding before the attempt waits for a concurrency slot, and
        the wait can leave less time than its runtime cap. The cap the child really got is recorded by the
        claim instead (`Attempt.submitted_runtime_s`, passed here), so the frozen records, which recovery
        compares byte for byte, never change. The submission claim holds this binding.
        """
        if runtime_seconds is None or runtime_seconds == binding.runtime_seconds:
            return binding
        return replace(
            binding, runtime_seconds=runtime_seconds, definition_fingerprint=""
        ).capture_definition()

    async def _read_seconds_left(self) -> float:
        # The journal's deadline is written once, with the plan, and every later journal write keeps it, so
        # one read is enough. A read per poll queued behind every other fresh read in the pod (the state
        # store takes one lock for each) and slowed every poll and Flyte call.
        if self._journal_deadline is None:
            state = await asyncio.to_thread(self.journal.read)
            self._journal_deadline = state.deadline
        return min(self.snapshot.deadline, self._journal_deadline) - time.time()

    @staticmethod
    async def _prepare(backend: Any, name: str) -> None:
        """Let the backend read the state store before a call, so the call's cap covers Flyte only."""
        prepare = getattr(backend, "prepare", None)
        if prepare is not None:
            await prepare(name)

    async def _lookup(self, backend: Any, name: str) -> Any:
        await self._prepare(backend, name)
        return await self._call(backend.lookup(name))

    async def _read_outputs(self, backend: Any, name: str) -> Any:
        await self._prepare(backend, name)
        return await self._call(backend.read_outputs(name))

    async def _call(self, operation: Any, *, capped: bool = True) -> Any:
        try:
            left = await self._read_seconds_left()
        except BaseException:
            operation.close()
            raise
        if left <= 0:
            operation.close()
            raise TimeoutError("lane deadline expired")
        return await asyncio.wait_for(operation, min(left, CALL_CAP_S) if capped else left)

    async def _submit(self, backend: Any, name: str) -> None:
        # Not capped like a lookup: a submit first builds and uploads the code bundle, local work that took
        # over 10 s on a loaded pod. Cut off there, it has already written its claim, and a claimed run Flyte
        # does not know is unknown, not absent, so it is never resubmitted: the shard would wait out the lane.
        await self._call(backend.submit(name), capped=False)

    @staticmethod
    def _describe_submit_error(name: str, exc: BaseException) -> str:
        # Only the type and message: an exception's other attributes can carry request details or credentials.
        reason = f"submitting child action {name} failed ({type(exc).__name__}: {exc})"
        log.warning("%s", reason)
        return reason

    async def _run_report(self, shard: int, authorized: set[int]) -> _lane_report.ShardEnd:
        try:
            return cast(
                _lane_report.ShardEnd, await self._run_shard_attempts(shard, authorized, reports=True)
            )
        except NoSlot as exc:
            return _lane_report.ShardEnd(shard + 1, problem="no slot", tail=str(exc))
        except _lane_remote.RetryLater as exc:
            return _lane_report.ShardEnd(shard + 1, problem="infrastructure", tail=str(exc))

    async def _run_shard_attempts(self, shard: int, authorized: set[int], *, reports: bool = False) -> Any:
        # An unplaced attempt's permit, kept for the shard's retry (see `_settle`). A shard that ends before
        # its retry takes it over (no time left, an error, cancellation) gives it back here.
        held: list[tuple[int, _lane_recovery.TerminalEvidence]] = []
        try:
            return await self._attempt_shard(shard, authorized, held, reports=reports)
        finally:
            if held:
                number, terminal = held.pop()
                try:
                    await asyncio.shield(self._release(shard, number, terminal))
                except (*REMOTE_ERRORS, TypeError):
                    # Its journal attempt is finished: recovery confirms it terminal and releases the permit.
                    pass

    async def _release(
        self, shard: int, number: int, terminal: _lane_recovery.TerminalEvidence, *, close: bool = False
    ) -> None:
        snap = self.snapshot
        await asyncio.to_thread(
            self.admission.release,
            snap.request_id,
            snap.head,
            snap.lane,
            shard,
            number,
            self.owner,
            terminal=terminal,
            close=close,
        )

    async def _settle(
        self,
        shard: int,
        number: int,
        terminal: _lane_recovery.TerminalEvidence,
        held: list[tuple[int, _lane_recovery.TerminalEvidence]],
        unplaced: str,
    ) -> None:
        """Record a terminal attempt and free its permit, as `unplaced` (from `_classify_unplaced`) says.

        "retry": the permit is kept for the shard's next attempt, which takes it over in its admission
        transaction; released and contested, every waiting shard's spot attempt could run before this shard's
        on-demand one, and a full cluster would take each shard's bounds in turn to prove itself full.
        "close": the attempt was the shard's last and never placed. The release closes the request in the same
        transaction, so neither lane submits anything more.
        """
        await asyncio.to_thread(self.journal.finish, shard, number, 1, terminal=terminal)
        if unplaced == "retry":
            held.append((number, terminal))
            return
        await self._release(shard, number, terminal, close=unplaced == "close")

    def _classify_unplaced(
        self, observation: _lane_remote.Observation, cancelled: bool, number: int, first: str
    ) -> str:
        """Say what a terminal attempt of a reporting shard means for capacity: "retry", "close" or ""."""
        if observation.state == _lane_remote.State.ABORTED and cancelled:
            # Aborted at the queue bound, confirmed: capacity whatever the first attempt was.
            confirmed = True
        elif (
            observation.state == _lane_remote.State.FAILED
            and observation.failure == _lane_remote.Failure.QUEUE_TIMEOUT
        ):
            confirmed = first in ("", "unplaced")
        else:
            return ""
        if number < self.attempts:
            return "retry"
        return "close" if confirmed else ""

    def _describe_closed(self, closed: _lane_admission.Closed) -> str:
        # Follows "<n> of <m> shards" in the lane's capacity reason (`_lane_report._describe_capacity_waits`).
        return (
            f"stopped before running: shard {closed.shard + 1} of the {closed.lane!r} lane found no capacity "
            f"(LANE_CONCURRENCY={self.admission.cap})"
        )

    async def _attempt_shard(
        self,
        shard: int,
        authorized: set[int],
        held: list[tuple[int, _lane_recovery.TerminalEvidence]],
        *,
        reports: bool = False,
    ) -> Any:
        snap = self.snapshot
        if await self._read_seconds_left() <= 0:
            raise _lane_remote.RetryLater("lane deadline expired", cleanup_confirmed=False)
        binding = self._build_binding(shard, reports=reports)
        on_demand = False
        first_problem = ""
        first_evidence = ""
        if reports:
            from flyte_agent_factory import _slow_lane

            budget = _lane_permit.Budget(max(0, await self._read_seconds_left()))
            initial_spot = (
                binding.interruptible
                and snap.plan.expected_seconds[shard] <= budget.runtime_after_spot_wait_s()
            )
        for number in range(1, self.attempts + 1):
            identity = _lane_recovery.build_attempt_id(snap.request_id, snap.head, snap.lane, shard, number)
            state = await asyncio.to_thread(self.journal.read)
            previous = next((a for a in state.attempts if (a.shard, a.number) == (shard, number)), None)
            if previous is None:
                admitted = await asyncio.to_thread(
                    self.admission.find_existing,
                    snap.request_id,
                    snap.head,
                    snap.lane,
                    shard,
                    number,
                    self.owner,
                )
                if admitted is not None:
                    if not admitted.binding:
                        raise ValueError("admitted attempt binding is missing")
                    saved = _lane_dynamic_remote.LaneBinding(**json.loads(admitted.binding)["lane"])
                    expected = replace(
                        binding,
                        interruptible=saved.interruptible,
                        runtime_seconds=saved.runtime_seconds,
                        definition_fingerprint=saved.definition_fingerprint,
                    )
                    if (
                        saved != expected
                        or admitted.name
                        not in (
                            _lane_recovery.build_run_name(identity),
                            _lane_recovery.legacy_run_name(identity),
                        )
                        or (
                            admitted.project,
                            admitted.domain,
                            admitted.tree,
                            admitted.history,
                            admitted.pytest_args,
                            admitted.mode,
                            admitted.image,
                        )
                        != (
                            saved.project,
                            saved.domain,
                            saved.tree_uri,
                            saved.history_uri,
                            tuple(json.loads(saved.pytest_args)),
                            saved.mode,
                            saved.image,
                        )
                    ):
                        raise ValueError("admitted attempt binding changed")
                    await asyncio.to_thread(self.journal.start, shard, number, 1, remote=admitted)
                    previous = next(
                        a
                        for a in (await asyncio.to_thread(self.journal.read)).attempts
                        if (a.shard, a.number) == (shard, number)
                    )
            if reports:
                if previous and previous.remote.binding:
                    binding = _lane_dynamic_remote.LaneBinding(**json.loads(previous.remote.binding)["lane"])
                    if number == 1:
                        initial_spot = binding.interruptible
                else:
                    binding.capture_definition()
                    spot = initial_spot if number == 1 else not initial_spot
                    budget = _lane_permit.Budget(max(0, await self._read_seconds_left()))
                    runtime = budget.runtime_s(spot)
                    if runtime < _slow_lane.MIN_RUNTIME_S and previous is None:
                        return _lane_report.ShardEnd(shard + 1, problem="no time left")
                    binding = replace(
                        binding, interruptible=spot, runtime_seconds=runtime, definition_fingerprint=""
                    ).capture_definition()
            if on_demand:
                if previous and previous.remote.binding:
                    # Replaying an existing attempt must not fingerprint the current task definition.
                    saved_lane = json.loads(previous.remote.binding)["lane"]
                    fingerprint = saved_lane.get("definition_fingerprint", "")
                    if bool(binding.definition_fingerprint) != bool(fingerprint):
                        raise ValueError("attempt binding changed")
                    binding = replace(binding, interruptible=False, definition_fingerprint=fingerprint)
                else:
                    binding = self._bind_on_demand(binding)
                on_demand = False
            if previous and previous.remote.binding:
                saved = json.loads(previous.remote.binding)
                if saved != json.loads(binding.serialize("binding")):
                    raise ValueError("attempt binding changed")
                binding = _lane_dynamic_remote.LaneBinding(**saved["lane"])
            backend = self.factory(binding)
            # An attempt recorded under the old, longer name keeps it: its run is found, not submitted again.
            legacy = _lane_recovery.legacy_run_name(identity)
            recorded = previous is not None and getattr(previous.remote, "name", "") == legacy
            execution = _lane_recovery.RemoteExecution(
                legacy if recorded else _lane_recovery.build_run_name(identity),
                binding.project,
                binding.domain,
                binding.tree_uri,
                binding.history_uri,
                tuple(json.loads(binding.pytest_args)),
                binding.mode,
                binding.image,
                binding.serialize("binding") if not previous or previous.remote.binding else "",
            )
            if previous and previous.remote != execution:
                raise ValueError("attempt binding changed")
            if previous and previous.submitted_runtime_s is not None:
                binding = self._rebuild_submitted_binding(binding, previous.submitted_runtime_s)
                backend = self.factory(binding)
            if previous and previous.submission_owner not in (None, self.owner):
                raise _lane_remote.RetryLater(
                    "attempt belongs to another controller", cleanup_confirmed=False
                )
            if previous and previous.submission_owner is None and previous.charged == 0:
                # Given up before it was submitted, its permit returned. In a closed request that is final:
                # the lookup below would find no child and submit one without a permit.
                closed = await asyncio.to_thread(self.admission.read_closed)
                if closed is not None:
                    raise NoSlot(self._describe_closed(closed), cleanup_confirmed=True)
            acquired = False
            claimed = False
            terminal = None
            queue_cleanup = False
            create_attempts = 0
            # The last submit's error while Flyte has not shown the child; reported if the shard gives up.
            submit_error = ""
            unknown_since: float | None = None
            # Observed queued time: the time between two queued lookups counts in full, however slow the
            # polls between them were (a busy state store stretches a poll, not the child's time in the
            # queue). Only when a lookup failed in between is the gap capped to the continuity window: the
            # child was not seen then, and failures must neither restart the bound nor count unseen time.
            queued_for = 0.0
            last_queued_at: float | None = None
            lookup_failed = False
            # What the journal holds as this attempt's queued flag. Only this controller writes it (it won the
            # claim), so a poll that sees no change writes nothing: each write fetches under the lock.
            journaled_queued: bool | None = None
            try:
                if (
                    previous
                    and previous.submission_owner == self.owner
                    and await self._read_seconds_left() <= 0
                ):
                    raise _lane_remote.RetryLater("lane deadline expired", cleanup_confirmed=False)
                if previous is None or previous.charged is None:
                    admission_started = time.time()
                    while await self._read_seconds_left() > 0:
                        if reports and previous is None:
                            budget = _lane_permit.Budget(max(0, await self._read_seconds_left()))
                            runtime = budget.runtime_s(binding.interruptible)
                            if runtime < _slow_lane.MIN_RUNTIME_S:
                                return _lane_report.ShardEnd(shard + 1, problem="no time left")
                            if runtime != binding.runtime_seconds:
                                binding = replace(
                                    binding, runtime_seconds=runtime, definition_fingerprint=""
                                ).capture_definition()
                                execution = replace(execution, binding=binding.serialize("binding"))
                                backend = self.factory(binding)
                        if previous is None:
                            await asyncio.to_thread(self.journal.start, shard, number, 1, remote=execution)
                            previous = next(
                                a
                                for a in (await asyncio.to_thread(self.journal.read)).attempts
                                if (a.shard, a.number) == (shard, number)
                            )
                        try:
                            granted = await asyncio.to_thread(
                                self._acquire, shard, number, execution, held[-1] if held else None
                            )
                        except _lane_admission.RequestClosed as exc:
                            # Committed: the transaction released any handed-over permit before refusing.
                            held.clear()
                            # Bar the attempt in the journal (and free a permit a lost reply may have left) so
                            # that no restart submits it either. Nothing was submitted: no child exists.
                            await asyncio.to_thread(
                                self.admission.reclaim_unclaimed,
                                self.journal,
                                shard,
                                number,
                                self.owner,
                                execution,
                            )
                            raise NoSlot(self._describe_closed(exc.closed), cleanup_confirmed=True) from exc
                        # Committed, so the transaction released any handed-over permit, whatever it granted.
                        held.clear()
                        if granted:
                            acquired = True
                            break
                        await asyncio.sleep(min(self.delay, max(0, await self._read_seconds_left())))
                    if not acquired:
                        raise _lane_remote.RetryLater("admission deadline expired", cleanup_confirmed=False)
                    if not (previous and previous.submission_owner):
                        left = await self._read_seconds_left()
                        waited = time.time() - admission_started
                        bound = (
                            _lane_permit.QUEUE_BOUND
                            if binding.interruptible
                            else _lane_permit.ON_DEMAND_QUEUE_BOUND
                        ).total_seconds()
                        # Waiting for a slot is how a capped run works (the scaled deadline pays for serial
                        # shards), so it must not fail the shard: only a budget that cannot hold the queue
                        # bound and the minimum runtime does. Nothing was submitted, so it is certain no child
                        # exists and the cause is the cap: capacity (exit 69), not an uncertain outcome.
                        if reports and left < bound + _slow_lane.MIN_RUNTIME_S:
                            raise NoSlot(
                                f"waited {waited:.0f}s for a concurrency slot "
                                f"(LANE_CONCURRENCY={self.admission.cap}); {max(0, left):.0f}s left, "
                                f"less than the {bound:.0f}s queue bound + {_slow_lane.MIN_RUNTIME_S}s "
                                "minimum runtime",
                                cleanup_confirmed=True,
                            )
                        if left <= 0:
                            raise _lane_remote.RetryLater(
                                "admission deadline expired", cleanup_confirmed=False
                            )
                        # The runtime cap was frozen with the binding before the slot wait, which may have
                        # left less than it. The child's own timeout must fire inside the deadline, where the
                        # existing paths classify it (`ran out`, `short`), not after the controller aborts
                        # it. So the child gets what fits now; the claim records it
                        # (see `_rebuild_submitted_binding`).
                        submitted_runtime = None
                        if reports:
                            fitted = _lane_permit.Budget(left).runtime_s(binding.interruptible)
                            if fitted < binding.runtime_seconds:
                                submitted_runtime = fitted
                                binding = self._rebuild_submitted_binding(binding, fitted)
                                backend = self.factory(binding)
                        claimed = await asyncio.to_thread(
                            self.journal.claim,
                            shard,
                            number,
                            self.owner,
                            deadline=snap.deadline,
                            runtime_seconds=submitted_runtime,
                        )
                        if claimed:
                            authorized.add(shard)
                            try:
                                create_attempts += 1
                                await self._submit(backend, execution.name)
                            except _lane_dynamic_remote.BindingMismatch:
                                raise
                            except REMOTE_ERRORS as exc:
                                submit_error = self._describe_submit_error(execution.name, exc)
                while await self._read_seconds_left() > 0:
                    try:
                        observation = await self._lookup(backend, execution.name)
                    except _lane_dynamic_remote.BindingMismatch:
                        raise
                    except REMOTE_ERRORS:
                        # A failed lookup says nothing about the child, so it keeps the queued time already
                        # observed (here and in the journal): lookups failing now and then must not restart
                        # the queue bound. The next queued observation counts the gap, capped.
                        lookup_failed = True
                        await asyncio.sleep(min(self.delay, max(0, await self._read_seconds_left())))
                        continue
                    if observation.state == _lane_remote.State.NEVER_CREATED:
                        # Only a backend with a durable submission fence can prove absence.
                        if create_attempts >= self.attempts:
                            raise _lane_remote.RetryLater(
                                "remote creation attempts exhausted", cleanup_confirmed=False
                            )
                        create_attempts += 1
                        try:
                            await self._submit(backend, execution.name)
                            submit_error = ""
                        except _lane_dynamic_remote.BindingMismatch:
                            raise
                        except REMOTE_ERRORS as exc:
                            submit_error = self._describe_submit_error(execution.name, exc)
                        unknown_since = None
                        lookup_failed = True  # the child was not seen this poll
                        continue
                    if observation.state == _lane_remote.State.UNKNOWN and submit_error:
                        # The submit raised and Flyte does not know the child. It may still appear (the
                        # request can land after the error), so it is not resubmitted; past the grace the
                        # shard fails with the submit's error; the handler below aborts a child that appeared
                        # by then, and one that has not keeps its permit (`_cancel`).
                        now = time.monotonic()
                        unknown_since = now if unknown_since is None else unknown_since
                        lookup_failed = True
                        if now - unknown_since >= SUBMIT_GRACE_S:
                            raise _lane_remote.RetryLater(submit_error, cleanup_confirmed=False)
                        await asyncio.sleep(min(self.delay, max(0, await self._read_seconds_left())))
                        continue
                    submit_error = ""
                    unknown_since = None
                    if observation.state in (
                        _lane_remote.State.SUCCEEDED,
                        _lane_remote.State.FAILED,
                        _lane_remote.State.ABORTED,
                    ):
                        terminal = _lane_recovery.TerminalEvidence(execution, observation.state.value)
                        if acquired or (previous and previous.charged is not None):
                            unplaced = (
                                self._classify_unplaced(
                                    observation,
                                    bool(previous and previous.cancel_requested),
                                    number,
                                    first_problem,
                                )
                                if reports
                                else ""
                            )
                            await self._settle(shard, number, terminal, held, unplaced)
                        if (
                            observation.state == _lane_remote.State.ABORTED
                            and previous
                            and previous.cancel_requested
                        ):
                            if reports:
                                if number < self.attempts:
                                    first_problem = "unplaced"
                                    first_evidence = f"unplaced; child action {execution.name} (queue bound)"
                                    break
                                return self._build_observed_capacity_end(
                                    binding, execution, shard, first_problem
                                )
                            raise self._build_no_capacity(binding, number, aborted=True)
                        if reports:
                            end = await self._report(
                                backend, execution, binding, observation, shard, number, first_problem
                            )
                            if end.problem not in {"unplaced", "unreported", "setup"}:
                                return end
                            if number == self.attempts:
                                if end.problem == "unplaced" and first_problem in ("", "unplaced"):
                                    # Never placed on either kind (server queue timeout): no child ran, so
                                    # this is capacity (exit 69), not an unresolved remote outcome.
                                    return end
                                return replace(
                                    end,
                                    problem="infrastructure",
                                    tail=(
                                        f"remote attempts exhausted: {end.problem}; "
                                        f"child action {end.action} ({end.kind}); "
                                        f"first attempt: {first_evidence or end.problem}\n{end.tail}"
                                    ),
                                )
                            first_problem = end.problem
                            first_evidence = (
                                f"{end.problem}; child action {end.action} ({end.kind})\n{end.tail}"
                            )
                            break
                        if observation.failure == _lane_remote.Failure.QUEUE_TIMEOUT:
                            if binding.interruptible and number < self.attempts:
                                on_demand = True
                                break
                            raise self._build_no_capacity(binding, number, aborted=False)
                        if observation.state == _lane_remote.State.ABORTED:
                            raise _lane_remote.RetryLater(
                                "remote execution history unknown", cleanup_confirmed=True
                            )
                        if observation.state == _lane_remote.State.SUCCEEDED:
                            try:
                                return await self._read_outputs(backend, execution.name)
                            except _lane_dynamic_remote.BindingMismatch:
                                raise
                            except REMOTE_ERRORS as exc:
                                raise _lane_remote.RetryLater(
                                    "successful attempt outputs unavailable", cleanup_confirmed=True
                                ) from exc
                        break
                    if observation.state == _lane_remote.State.RUNNING:
                        # Only the controller that won the claim can write queue history.
                        # A restart or an unknown observation cannot establish continuity; a failed lookup
                        # (above) neither breaks nor extends it.
                        # `now` is taken as the lookup returns, before any state-store work of this poll.
                        now = time.monotonic()
                        if observation.queued:
                            if last_queued_at is not None and now >= last_queued_at:
                                gap = now - last_queued_at
                                queued_for += min(gap, max(10.0, 2 * self.delay)) if lookup_failed else gap
                            last_queued_at = now
                            lookup_failed = False
                        else:
                            queued_for = 0.0
                            last_queued_at = None
                            lookup_failed = False
                        if claimed and journaled_queued != observation.queued:
                            await asyncio.to_thread(
                                self.journal.observe_queue, shard, number, queued=observation.queued
                            )
                            journaled_queued = observation.queued
                        bound = (
                            _lane_permit.QUEUE_BOUND
                            if binding.interruptible
                            else _lane_permit.ON_DEMAND_QUEUE_BOUND
                        ).total_seconds()
                        # Another shard (either lane) found no capacity: a child still queued is stopped now
                        # rather than at its bound, and not retried on-demand. A running child finishes.
                        stop = (
                            reports
                            and observation.queued
                            and claimed
                            and await asyncio.to_thread(self.admission.read_closed) is not None
                        )
                        if observation.queued and (queued_for >= bound or stop):
                            if not claimed:
                                raise _lane_remote.RetryLater(
                                    "queued attempt ownership is ambiguous", cleanup_confirmed=False
                                )
                            await asyncio.to_thread(
                                self.journal.observe_queue, shard, number, queued=True, cancel=True
                            )
                            queue_cleanup = True
                            try:
                                try:
                                    await self._prepare(backend, execution.name)
                                    await asyncio.wait_for(backend.abort(execution.name), CALL_CAP_S)
                                except _lane_dynamic_remote.BindingMismatch:
                                    raise
                                except REMOTE_ERRORS:
                                    # The abort may have succeeded even when its reply was lost.
                                    pass
                                for _ in range(3):
                                    observation = await asyncio.wait_for(
                                        backend.lookup(execution.name), CALL_CAP_S
                                    )
                                    if observation.state in (
                                        _lane_remote.State.SUCCEEDED,
                                        _lane_remote.State.FAILED,
                                        _lane_remote.State.ABORTED,
                                    ):
                                        break
                                    await asyncio.sleep(min(self.delay, 10))
                            except _lane_dynamic_remote.BindingMismatch:
                                raise
                            except REMOTE_ERRORS as exc:
                                raise _lane_remote.RetryLater(
                                    "queued abort unconfirmed", cleanup_confirmed=False
                                ) from exc
                            if observation.state not in (
                                _lane_remote.State.SUCCEEDED,
                                _lane_remote.State.FAILED,
                                _lane_remote.State.ABORTED,
                            ):
                                raise _lane_remote.RetryLater(
                                    "queued abort unconfirmed", cleanup_confirmed=False
                                )
                            terminal = _lane_recovery.TerminalEvidence(execution, observation.state.value)
                            unplaced = (
                                self._classify_unplaced(observation, True, number, first_problem)
                                if reports and not stop
                                else ""
                            )
                            await self._settle(shard, number, terminal, held, unplaced)
                            if observation.state == _lane_remote.State.ABORTED:
                                if stop:
                                    closed = await asyncio.to_thread(self.admission.read_closed)
                                    assert closed is not None, "a closed request cannot reopen"
                                    raise NoSlot(self._describe_closed(closed), cleanup_confirmed=True)
                                if reports:
                                    # Like a server-side queue timeout: the other kind is tried before
                                    # capacity is reported.
                                    if number < self.attempts:
                                        first_problem = "unplaced"
                                        first_evidence = (
                                            f"unplaced; child action {execution.name} (queue bound)"
                                        )
                                        break
                                    return self._build_observed_capacity_end(
                                        binding, execution, shard, first_problem
                                    )
                                raise self._build_no_capacity(binding, number, aborted=True)
                            if reports:
                                end = await self._report(
                                    backend, execution, binding, observation, shard, number, first_problem
                                )
                                if end.problem not in {"unplaced", "unreported", "setup"}:
                                    return end
                                if number == self.attempts:
                                    if end.problem == "unplaced" and first_problem in ("", "unplaced"):
                                        return end
                                    return replace(
                                        end,
                                        problem="infrastructure",
                                        tail=(
                                            f"remote attempts exhausted: {end.problem}; "
                                            f"child action {end.action} ({end.kind}); "
                                            f"first attempt: {first_evidence or end.problem}\n{end.tail}"
                                        ),
                                    )
                                first_problem = end.problem
                                first_evidence = (
                                    f"{end.problem}; child action {end.action} ({end.kind})\n{end.tail}"
                                )
                                break
                            if observation.state == _lane_remote.State.SUCCEEDED:
                                try:
                                    return await self._read_outputs(backend, execution.name)
                                except _lane_dynamic_remote.BindingMismatch:
                                    raise
                                except REMOTE_ERRORS as exc:
                                    raise _lane_remote.RetryLater(
                                        "successful attempt outputs unavailable", cleanup_confirmed=True
                                    ) from exc
                            if observation.failure == _lane_remote.Failure.QUEUE_TIMEOUT:
                                if binding.interruptible and number < self.attempts:
                                    on_demand = True
                                    break
                                raise self._build_no_capacity(binding, number, aborted=False)
                            if observation.state == _lane_remote.State.ABORTED:
                                raise _lane_remote.RetryLater(
                                    f"remote execution history unknown (CPU {binding.cpus}, memory unknown)",
                                    cleanup_confirmed=True,
                                )
                            raise _lane_remote.RetryLater("remote run failed", cleanup_confirmed=True)
                    if observation.state != _lane_remote.State.RUNNING:
                        queued_for = 0.0
                        last_queued_at = None
                        if claimed and journaled_queued is not False:
                            await asyncio.to_thread(self.journal.observe_queue, shard, number, queued=False)
                            journaled_queued = False
                    await asyncio.sleep(min(self.delay, max(0, await self._read_seconds_left())))
                if terminal is None and reports and acquired and claimed and last_queued_at is None:
                    # The deadline reached a child that was running. Abort it here, so that a confirmed abort
                    # is reported as what it was (it ran out of the lane's time) and not as an unresolved
                    # remote result. A child last seen queued keeps the unresolved outcome below: nothing
                    # shows it ever started, and the handler still aborts it.
                    observation = await asyncio.shield(self._cancel(backend, execution, shard, number))
                    if observation is not None:
                        terminal = _lane_recovery.TerminalEvidence(execution, observation.state.value)
                        if observation.state == _lane_remote.State.ABORTED:
                            return _lane_report.ShardEnd(
                                shard + 1,
                                code=1,
                                kind=_lane_report._name_kind(binding.interruptible),
                                action=execution.name,
                                problem="ran out",
                                runtime_s=binding.runtime_seconds,
                            )
                        end = await self._report(
                            backend, execution, binding, observation, shard, number, first_problem
                        )
                        if end.problem not in {"unplaced", "unreported", "setup"}:
                            return end
                if terminal is None:
                    unresolved = "remote result unresolved"
                    reason = f"{unresolved}; {submit_error}" if submit_error else unresolved
                    raise _lane_remote.RetryLater(reason, cleanup_confirmed=False)
            except BaseException as exc:
                # An uncertain admission response must remain recoverable. Cancellation
                # still tombstones it, including a transaction that completes late.
                if previous and not claimed and (acquired or isinstance(exc, asyncio.CancelledError)):
                    try:
                        await asyncio.shield(
                            asyncio.to_thread(
                                self.admission.reclaim_unclaimed,
                                self.journal,
                                shard,
                                number,
                                self.owner,
                                execution,
                            )
                        )
                    except (*REMOTE_ERRORS, TypeError):
                        pass
                if acquired and claimed and terminal is None and not queue_cleanup:
                    try:
                        await asyncio.shield(self._cancel(backend, execution, shard, number))
                    except (*REMOTE_ERRORS, TypeError):
                        # Keep the original failure; unresolved work retains its permit.
                        pass
                raise
        raise _lane_remote.RetryLater("remote attempts exhausted", cleanup_confirmed=True)

    async def _report(
        self,
        backend: _lane_remote.Backend,
        execution: _lane_recovery.RemoteExecution,
        binding: _lane_dynamic_remote.LaneBinding,
        observation: _lane_remote.Observation,
        shard: int,
        number: int,
        first: str,
    ) -> _lane_report.ShardEnd:
        from flyte_agent_factory import _slow_lane

        end = _lane_report.ShardEnd(
            shard + 1,
            kind=_lane_report._name_kind(binding.interruptible),
            action=execution.name,
            runtime_s=binding.runtime_seconds,
            first=first,
        )
        if observation.state == _lane_remote.State.SUCCEEDED:
            try:
                values = await self._read_outputs(backend, execution.name)
                code, tail, junit = await self._call(_lane_report.read_outputs(values))
            except _lane_dynamic_remote.BindingMismatch:
                raise
            except REMOTE_ERRORS as exc:
                raise _lane_remote.RetryLater(
                    "successful attempt outputs unavailable", cleanup_confirmed=True
                ) from exc
            if code == _slow_lane.SETUP_FAILED:
                return replace(end, problem="setup", tail=tail)
            if binding.mode == "pytest" and code not in range(6):
                raise _lane_remote.RetryLater("invalid lane exit code", cleanup_confirmed=True)
            return replace(end, code=code, tail=tail, junit=junit)
        if observation.state == _lane_remote.State.ABORTED:
            raise _lane_remote.RetryLater("remote execution history unknown", cleanup_confirmed=True)
        if observation.failure == _lane_remote.Failure.RUNTIME_TIMEOUT:
            return replace(end, code=1, problem="ran out" if number == 1 else "short")
        if observation.failure == _lane_remote.Failure.OOM:
            from flyte_agent_factory import _resources

            memory = _resources.for_lane_shard(binding.profile, binding.cpus).memory_limit or "unlimited"
            return replace(end, code=1, problem="out of memory", memory=memory)
        problem = "unplaced" if observation.failure == _lane_remote.Failure.QUEUE_TIMEOUT else "unreported"
        return replace(end, problem=problem)

    def _build_observed_capacity_end(
        self,
        binding: _lane_dynamic_remote.LaneBinding,
        execution: _lane_recovery.RemoteExecution,
        shard: int,
        first: str,
    ) -> _lane_report.ShardEnd:
        return _lane_report.ShardEnd(
            shard + 1,
            kind=_lane_report._name_kind(binding.interruptible),
            action=execution.name,
            problem="observed capacity",
            # The launcher's reason names the shard's requests once and says the abort was confirmed, so what
            # the execution did is known too; this names the bounds it waited.
            tail=f"past {_describe_bounds(binding, both=first == 'unplaced')}",
        )

    @staticmethod
    def _bind_on_demand(binding: _lane_dynamic_remote.LaneBinding) -> _lane_dynamic_remote.LaneBinding:
        if binding.definition_fingerprint:
            return binding.bind_attempt(
                cpus=binding.cpus,
                interruptible=False,
                runtime_seconds=binding.runtime_seconds,
                pytest_args=binding.pytest_args,
            )
        return replace(binding, interruptible=False)

    @staticmethod
    def _build_no_capacity(
        binding: _lane_dynamic_remote.LaneBinding, number: int, *, aborted: bool
    ) -> _lane_remote.RetryLater:
        from flyte_agent_factory import _resources

        spec = _resources.for_lane_shard(binding.profile, binding.cpus)
        bounds = _describe_bounds(binding, both=number > 1)
        # An abort cannot be conditioned on the child still being queued, so it may have started in between;
        # a server queue timeout is the server's own word that it never did.
        how = (
            f"queued past {bounds}; terminal abort confirmed; execution history unknown"
            if aborted
            else f"not placed within {bounds}"
        )
        return _lane_remote.RetryLater(
            f"no capacity: CPU {spec.cpu_request or 'none'}, memory {spec.memory_request or 'none'}; {how}",
            cleanup_confirmed=True,
        )

    async def _cancel(
        self,
        backend: _lane_remote.Backend,
        execution: _lane_recovery.RemoteExecution,
        shard: int,
        number: int,
        *,
        journaled: bool = True,
    ) -> _lane_remote.Observation | None:
        """Abort the child and release its permit; return its terminal observation, None if unconfirmed."""
        # A missing run after a claimed create may still appear; it cannot free the permit.
        try:
            await self._prepare(backend, execution.name)
            observation = await asyncio.wait_for(backend.lookup(execution.name), CALL_CAP_S)
            if observation.state == _lane_remote.State.RUNNING:
                await asyncio.wait_for(backend.abort(execution.name), CALL_CAP_S)
                observation = await asyncio.wait_for(backend.lookup(execution.name), CALL_CAP_S)
            if observation.state in (
                _lane_remote.State.SUCCEEDED,
                _lane_remote.State.FAILED,
                _lane_remote.State.ABORTED,
            ):
                terminal = _lane_recovery.TerminalEvidence(execution, observation.state.value)
                if journaled:
                    await asyncio.to_thread(self.journal.finish, shard, number, 1, terminal=terminal)
                await asyncio.to_thread(
                    self.admission.release,
                    self.snapshot.request_id,
                    self.snapshot.head,
                    self.snapshot.lane,
                    shard,
                    number,
                    self.owner,
                    terminal=terminal,
                )
                return observation
        except _lane_dynamic_remote.BindingMismatch:
            raise
        except REMOTE_ERRORS as exc:
            # The caller treats None as unconfirmed and keeps the permit; the log says why. Only the type and
            # message: an exception's other attributes can carry request details or credentials.
            log.warning(
                "could not confirm child %s stopped (%s: %s); its slot stays held",
                execution.name,
                type(exc).__name__,
                exc,
            )
        return None


def _describe_bounds(binding: _lane_dynamic_remote.LaneBinding, *, both: bool) -> str:
    """Name the queue bounds an attempt waited as numbers: "120 s spot + 180 s on-demand" after both."""
    spot = f"{_lane_permit.QUEUE_BOUND.total_seconds():.0f} s spot"
    on_demand = f"{_lane_permit.ON_DEMAND_QUEUE_BOUND.total_seconds():.0f} s on-demand"
    if both:
        return f"{spot} + {on_demand}"
    return spot if binding.interruptible else on_demand
