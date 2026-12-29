# Test lanes on small nodes

Before a finished project goes to review, the pre-review runs the whole test suite twice over: once in the
project's `checks.sh` (900 s by default) and once as the standards gate's shared head run (the pytest rules that judge the head tree, 1200 s by default).
Both send their two pytest lanes (`-m "not slow"` and `-m slow`) to child actions through
the `flyte_agent_factory._slow_lane` module when `AGENT_FACTORY_SLOW_LANE=child`. This page is how that works
on a cluster whose largest placeable node has 2 or 4 CPUs, what the knobs are, and how to read the outcome.

Nothing here skips, samples or waives a test: each lane is split across several
small children instead of one big one, and a lane that cannot be placed is reported as such instead of being
run on the session pod until it times out.

## How a lane runs

1. With `AGENT_FACTORY_SLOW_LANE=child`, the launcher attaches to the run. If it cannot attach, nothing was
   submitted, so it runs the lane on this pod and says so (`slow lane: running locally, cannot attach to a
   Flyte run (<reason>)`). With `--no-local`, as the gate and `checks.sh` pass it, it instead prints
   `slow lane: no attach (<reason>); --no-local, so it was not run here` and exits 75, and the caller decides
   (see `AGENT_FACTORY_LANE_RUN_HERE` below): outside a run, or opted in, the caller runs the lane here; in a
   run it fails the lane with `not run here either`. Without `AGENT_FACTORY_SLOW_LANE=child` the launcher runs
   the lane here, or exits 75 with `--no-local`.
2. It lists the test files under `tests/` and weighs each by its duration in the last run of the same lane
   (cached per repository and per lane under `${XDG_CACHE_HOME:-~/.cache}/factory-lanes/`), else by the
   repository's own record in `tests/lane_durations.json` (`{lane: {file: seconds}}`, so that a pod that has
   never run the lane still knows the Terraform file is long), else by its size.
3. It picks a shard count so that each shard of `AGENT_FACTORY_LANE_CPUS` CPUs is planned to finish within
   `AGENT_FACTORY_LANE_TARGET_S`, at most `AGENT_FACTORY_LANE_MAX_SHARDS`, and spreads the files
   longest-first. A file is kept whole, so the Terraform benchmark file keeps its owner's cap of two
   concurrent Terraform checks, unless it weighs more than 85% of the longest runtime any child could have
   (the whole budget less on-demand's queue bound). Such a file would run out in every child, so it is split
   by test into the fewest equal parts that fit, named `<file>#i/k`: part `i` is the lane's selected tests of the
   file whose position modulo `k` is `i`, so every test of it runs in exactly one shard.

   Before planning, the launcher counts the lane's tests per file in the tree as it is now (`pytest
   --collect-only` with the lane's `-m` and paths; `_lane_shards.count_lane_tests`). A file is never split into
   more parts than it has tests, and each shard is opened by a unit with at least one of the lane's tests, so no
   shard selects nothing (pytest's 5). A recorded duration alone does not count: the cache is shared by every
   checkout with the same remote and never forgets a file, and a split part of a file with fewer tests than parts
   is empty. If the count fails (a collection error, no interpreter, a timeout), the launcher prints `could not
   count the lane's tests` and plans from the recorded durations alone; the shards then report the collection
   error themselves.

   The gate runs the lanes with the supervisor's deployed engine, not the copy under review, so this planning
   reaches the gate's own runs only once this change has been merged upstream and deployed; until then a gate
   log can still show a shard that ended with exit 5.
4. It freezes the tree, history, plan and deadline for a stable request and submits shards subject to the
   configured concurrency cap, on spot first. A shard expected to run longer than on-demand would have left after a full spot wait goes on-demand first instead,
   with the runtime of the whole budget, and to spot only if on-demand has no room; the launcher prints
   `slow lane: shard i/N (<files>): about <s>s, more than the <s>s on-demand would have left after waiting
   for spot; on-demand first`. A shard is expected to take its seconds over its CPUs, but no less than its
   longest file's. Each shard collects the suite
   exactly as the unsharded lane would (so `collect_ignore`d fixture projects stay out) and a small pytest
   plugin keeps only its own files; the first shard keeps every file the others do not, so a test the plan
   missed still runs once.
5. Inside a shard, pytest's `-n auto` is sized to the container's CPU quota (`cpu.max`), not the node's CPU
   count: every pod on this cluster reports 16 CPUs whatever its quota. `checks.sh` and the gate's local runs
   do the same through `PYTEST_XDIST_AUTO_NUM_WORKERS`.
6. The shards' junit reports are merged into the one file the caller asked for, and the lane exits with
   pytest's own code over all of them. The last thing a lane prints is its verdict, `=== lane verdict: exit
   N ===` and one line per shard (its child action, its exit and pytest's summary line, or why it did not
   run) followed by the tests that failed in it. `checks.sh` tees each lane's output and repeats both
   verdicts at its very end, because the supervisor keeps only the last 12000 bytes of the output and the
   lane that finishes last would otherwise push the other's verdict out of it.

A shard asks for three quarters of its CPUs as its request and all of them as its limit, because a node's
allocatable CPU is below its size: a request of exactly 2 CPUs never places on a 2-CPU node.

## Knobs

Read when the lane starts. A value that is not a whole number at or above its minimum is reported on stderr
and the default is used.

| Variable | Default | Meaning |
|---|---|---|
| `AGENT_FACTORY_LANE_CPUS` | 2 | CPUs per shard. Set it to the size of the cluster's typical placeable node. |
| `AGENT_FACTORY_LANE_MAX_SHARDS` | 8 | The most shards a lane is split into; a concurrency cap can further limit simultaneous attempts. |
| `AGENT_FACTORY_LANE_TARGET_S` | 300 | The runtime a shard is planned for. With the lane's estimated seconds it sets the shard count. |
| `AGENT_FACTORY_LANE_BUDGET_S` | 1100 | The lane's wall budget. With default suite limits, `checks.sh` gets 780 s (900 less 120), the gate 1100 s (1200 less 100). With a configured concurrency cap, suite limits can grow and the lane budget grows with them. Attempts must fit their queue bound and at least 60 s of runtime in the remaining budget. |
| `AGENT_FACTORY_LANE_RUN_HERE` | unset | Read by the gate and `checks.sh` in a run. Set to `1`, a lane that provably started no child runs on this pod, labelled `ran here`: the run's image could not be looked up, the launcher process could not start (127), or it exited 75 before uploading or submitting anything. Unset, such a lane fails with `not run here either` and the launcher's code (75 or 127). It never applies to a launcher that ran and left no valid record: its children may still be running, so the lane is uncertain (70) and nothing runs here. |

A shard's resources follow from its CPUs (`_resources.lane_shard`); a deployment profile's `[resources.lanes]` table
replaces any key it sets at every shard size, read from the profile text the pod carries
([small-nodes.md](small-nodes.md#test-lane-shards)).

The deployment profile's `[concurrency] max_projects` limits simultaneous projects when no `[[slots]]`
are configured; `per_engine` can impose lower engine-specific limits. With slots, `cap` limits projects
instead. This is a project admission limit, not a limit on individual lane shards. Use it to match the
number of projects to available capacity; `AGENT_FACTORY_LANE_MAX_SHARDS` bounds each lane's fan-out.
Both fast and slow lanes can run at once for each admitted project. Account for their resource requests when
sizing the cluster and its autoscaler: queued shards need nodes large enough for their requests, and the
queue bounds include the time needed to scale up.

### Lane concurrency cap

- **Setting.** `LANE_CONCURRENCY` under the deployment profile's `[policy]` table, deployed to the session as
  `AGENT_FACTORY_LANE_CONCURRENCY` ([profiles/README.md](../profiles/README.md)).
- **Values.** The most test-lane shards (child actions) that may be submitted and unfinished at once, counted
  across the fast and slow lanes together: a whole number, 1 or more. `"1"` runs the shards one after another.
  Unset keeps the default fan-out, bounded only per lane by `AGENT_FACTORY_LANE_MAX_SHARDS`. The profile
  refuses any other value; a launcher that finds an invalid `AGENT_FACTORY_LANE_CONCURRENCY` submits nothing
  and exits 78 with the record `setup` and the reason `configuration error: AGENT_FACTORY_LANE_CONCURRENCY =
  '<value>' must be a whole number, 1 or more`.
- **When to use it.** On a small or fixed-size cluster, where both lanes' shards at once queue past their
  bounds and end as no capacity. Start at `"1"` and raise it as the cluster has room for more shards.
- **Scope.** The cap is held per checks run, not across the cluster: the gate's shared head run and each
  `checks.sh` hold their own, shared by their fast and slow lanes. Sessions do not share it: with
  `LANE_CONCURRENCY = "1"`, one node serving three sessions sees up to three shards at once.
- **Deadline.** With a cap, the full-suite limit (900 s for `checks.sh`, 1200 s for the gate) is re-estimated
  from both lanes' work divided by the cap plus up to five minutes of queueing per serial round of shards
  (`_capacity.scale_suite_timeout`), and is never below the default. A smaller cap raises it. The lane budget
  is the limit less the same 120 s or 100 s.

Size the cluster, or its autoscaler, for sessions × cap shards, and use the project admission limit above to
bound the number of sessions. On an autoscaled cluster the queue bounds below must cover a node scaling up,
or a shard that waits for a new node ends as no capacity. At cap 1 autoscaling is optional: one node large
enough for a shard per session suffices.

The queue bounds are fixed: two minutes on spot, then three on on-demand (`_lane_permit.QUEUE_BOUND` and
`_lane_permit.ON_DEMAND_QUEUE_BOUND`). They bound each attempt, not the whole lane: admission, waiting for
a slot, several shards, retries and recovery also take time. An unresolved submission or cleanup is an
infrastructure outcome, not confirmed capacity. A submit that raised is not retried (the create may still
land), but if Flyte has not shown the child within a minute (`_lane_controller.SUBMIT_GRACE_S`) the shard
ends then, with `submitting child action <name> failed (<error>)`, rather than at the lane deadline; a child
that has not appeared by then keeps its slot until it is confirmed stopped.

**One shard with no capacity ends the run.** When a shard is confirmed unplaced on its last attempt (spot,
then on-demand, both past their bound, and its abort confirmed), it closes the request for both lanes in the
same transaction that releases its slot. From then on, shards of either lane still waiting for a slot are
refused without being submitted (exit 69, `no capacity: <n> of <m> shards stopped before running: shard <i>
of the '<lane>' lane found no capacity (LANE_CONCURRENCY=<cap>); requests: ...`), and queued ones are aborted
at once. Shards already running finish. A capped run with no capacity therefore ends in about one shard's spot and on-demand
bounds (five minutes plus submission), not one such wait per shard.

**Outcome precedence across the run.** The gate and the supervisor read both lanes together: a failing test
outranks a lane that may still have a child running (uncertain), which outranks no capacity, which outranks
a pass. So a shard that was already running when the request closed decides the run if it fails (exit 1) or
cannot be confirmed stopped (70), and the run is no capacity only when nothing else happened. Within one lane
the launcher puts uncertainty first (see "Outcomes" below), because another shard's failure cannot show that
this shard's child has stopped.

**Capacity retries.** After a no-capacity outcome, the supervisor's next pre-review runs the lanes under a
new lane request, `<request>-capacity-<n>`, so the retry places new shards rather than replaying the closed
request's verdict. Starting afresh is safe because no capacity is reported only once every child of the
request is confirmed terminal: nothing is left to reattach to. A request interrupted with an uncertain or
infrastructure outcome (70 or 76) is recovered under its own identity, which reattaches to its children by
name.

When the launcher exits, fails or receives SIGTERM, it aborts every child shard it started, queued ones
included, so an interrupted gate leaves no orphans to starve the next attempt. A missing or invalid completion
record reopens the same durable request once (it reattaches to or reads its shards by name); if that also fails,
the result is infrastructure (retry later), never a pass and never a local run.

Tests that pin the cap's behaviour:

- `tests/test_lane_concurrency.py::test_separate_launchers_share_the_cap_and_default_remains_parallel`: two
  launchers share one cap; unset leaves every shard parallel.
- `tests/test_lane_concurrency.py::test_invalid_cap_is_rejected`: an invalid value is a configuration error.
- `tests/test_lane_concurrency.py::test_a_killed_launchers_slot_does_not_block_the_next_run`: a dead holder's
  slot is reclaimed.
- `tests/test_lane_admission.py::test_a_closing_release_refuses_every_later_acquire_of_either_lane`: one
  shard's no capacity closes the request for both lanes.
- `tests/test_lane_launcher.py::test_capped_run_of_several_shards_fits_the_scaled_deadline`: a capped run
  finishes inside the scaled suite deadline.
- `tests/test_lane_launcher.py::test_a_permit_wait_that_uses_the_budget_is_no_capacity_and_nothing_is_submitted`:
  a slot wait that outlasts the budget is no capacity, with nothing sent.
- `tests/test_lane_launcher.py::test_a_relaunch_after_no_capacity_places_new_shards_under_the_retry_identity`:
  the capacity retry places new shards under `<request>-capacity-<n>`.

## Outcomes and how to read them

When the shards of one lane end differently, the launcher's exit puts uncertainty that a child may still run
first (76), followed by a failing test, a shard that ran out of its own time or memory, setup (78), then
capacity (69). Unresolved remote recovery is reported as infrastructure (70). Across the two lanes of a run
the gate and the supervisor put a failing test first (see "Outcome precedence across the run" above). A
failing test is never hidden behind another shard that found no room; each shard that did not report gets a
line `slow lane: shard i/N (<files>) did not run: <why>` (`incomplete` instead of `did not run` when its
child may have run).

Beside the junit file the launcher writes `<junit>.result`, its outcome record, atomically:
`{"completed": true, "code": N}` when pytest ran to the end, else `{"completed": false, "outcome": "ran
out" | "out of memory" | "setup" | "upload" | "capacity" | "uncertain" | "infrastructure", "code": ..., "reason": "..."}`. The gate reads it to tell "the change ran
out of time" (a failure, not run again on the session pod) from "the launcher never reported". The
supervisor reads the records in `checks.sh`'s junit directory with the `.capacity` files: a failed
`checks.sh` is capacity only when there is a reason file, every lane that left a file has either a
`.capacity` file or a record of a passing run, and there is no evidence against it (no failing junit case,
no record of a lane that completed with failures, none of a lane that ran out, ran out of memory or could not set up). A lane
with neither, which is what the checks' own time limit leaves, is a failure.

- **The change.** A shard that runs out of its own `max_runtime` in its own child prints
  `slow lane: shard i/N (<files>) ran out of its <s>s in its own <c>-CPU child` and the lane fails with exit
  1. Another child would take as long, so it is not retried. This holds for a shard's first attempt, which had
  the whole budget; its retry has only what the first attempt left, so running out there is capacity
  (`ran out of the <s>s on-demand left after no spot capacity`, or `spot` after `on-demand` for a long shard
  that went on-demand first). When the first attempt was placed but lost (`OutputUploadFailed`, a preempted
  node), the line says that instead: `... left after its spot child failed before reporting`. A failing test fails its shard, the lane, the
  gate and the pre-review, and the merged junit names it.
  A shard whose child is killed for its memory limit (`OOMError`) is the change as well: it prints
  `slow lane: shard i/N (<files>) ran out of its <limit> memory in its own <c>-CPU child` (the limit is
  `2 * CPUs + 1` GiB, the same on-demand, so it is not retried), the lane fails with exit 1, the record says
  `out of memory`, and there is no `.capacity` file. The gate reads any record that is not `capacity` this way.
- **Capacity.** A shard that could not be placed within its spot and on-demand bounds, or whose child twice
  ended without reporting, ends the lane with exit 69 and a one-line reason in `<junit>.capacity`, for
  example `no capacity: 1 of 3 shards (2 CPUs) not placed within 2m spot + 3m on-demand`. Nothing is run on
  the session pod instead. Whichever bound ends a spot attempt's wait (the server's `max_queued_time`, or the
  launcher's own once it has observed the shard queued that long and confirmed the abort), the shard goes
  on-demand before capacity is reported; only a shard never placed on either (exit 69, no child ran) is capacity,
  while a child that was placed and then failed or never reported stays infrastructure. The gate turns that into status `no capacity` on the rules that share the head run (not PASS,
  not a project failure, reason `fast lane: ...` or `slow lane: ...`), `checks.sh` into a capacity outcome
  rather than "checks failed". The supervisor does not count it as a preflight bounce: its timeline row ends
  in `, no capacity`, it runs the pre-review again after 5, 10 and 20 minutes, and after a fourth capacity
  outcome it escalates to the human as a capacity problem. A lane that ran and failed is a failure even if
  another lane had no capacity.
  With `AGENT_FACTORY_LANE_CONCURRENCY`, a shard that waited so long for a concurrency slot that the budget
  cannot hold its queue bound and the minimum runtime is capacity too (exit 69; nothing was submitted):
  `no capacity: 1 of 1 shards waited 1000s for a concurrency slot (LANE_CONCURRENCY=1); 100s left, less than
  the 120s queue bound + 60s minimum runtime; requests: CPU ..., memory ..., disk ...`. A child submitted after such a wait gets a runtime cap that fits
  the time left (the journal records it with the claim), so its own timeout ends it inside the deadline
  (`ran out`); a running child the deadline still reaches is aborted and reported `ran out`, not as an
  unresolved remote result.
- **The environment.** A shard whose child was placed and ran but could not set up the lane (an image
  without git, no network for `uv sync`), on its retry on-demand too, ends the lane with exit 78 and
  `slow lane: setup failed: <n> of <N> shards could not set up the lane ...` with the setup's last line. It
  is neither capacity (waiting for room would not help, so no `.capacity` file) nor the change; the lane is
  not run on the session pod either, and the rules that share the head run fail with that line. `checks.sh` and
  the gate both give their lanes the run's own image (looked up from its root action), because the
  supervisor's `FLYTE_INTERNAL_IMAGE` is the plain Flyte image, which has no git.
- **Command lanes.** Any project's `checks.sh` can send a command to a child with
  `"$AGENT_FACTORY_TEST_LANE" --junit "$AGENT_FACTORY_PYTEST_JUNIT_DIR/<lane>.xml" -- <command>`. The command
  is a lane of one shard in one child of `AGENT_FACTORY_LANE_CPUS` CPUs, with the same ladder (spot, then
  on-demand), the same four outcomes, the same records and the same budget; `--on-demand` is accepted and
  ignored. Nothing of it runs on the session pod when a run is attached. Pass `--junit` into
  `$AGENT_FACTORY_PYTEST_JUNIT_DIR` for the pre-review to read its capacity outcome: without `--junit` the
  launcher still exits 69 but leaves no file, and the pre-review reads that as checks failed. A command that
  writes no junit leaves an empty file, which is "no junit", not a run of no tests.
- **Child died before reporting.** A confirmed terminal child that dies before reporting for a reason other
  than OOM or its runtime can be retried once, then reported as capacity. An unconfirmed child is not treated
  as dead and is not replaced.
- **Launcher failed.** The gate and `checks.sh` retry once a launcher that provably sent nothing: its
  process could not start (127), or it exited 75 before uploading or submitting anything. If it sends nothing
  again, the lane runs on this pod (labelled `ran here`) outside a run or with `AGENT_FACTORY_LANE_RUN_HERE=1`;
  otherwise the note is `child lane not run (<reason>); not run here either`, the lane's code is the
  launcher's (75 or 127), and it is neither capacity nor a pass. A launcher that ran and left no valid
  completion record (a crash, a missing or invalid record, a timeout or a signal) may have children still
  running: the same request is reopened once, and if it again leaves no record the lane is uncertain (70,
  `child lane uncertain; not run here either (<reason>); infrastructure outcome, retry later; child may still
  run`) and nothing runs here. A failed upload exits 74 with the record `{"outcome": "upload"}`, and a lane
  that could not set up exits 78 with one saying `setup`: the supervisor's bounce for either says the lane
  could not set up its environment or upload the tree (infrastructure), not that tests failed, and neither is
  waited for as capacity.
- **Remote recovery.** The launcher freezes the request identity, full HEAD, immutable image digest, inputs,
  shard plan and absolute deadline in durable state. A restart with the same request reattaches to deterministic
  remote run names; it does not reset the budget. Recovery and cleanup calls are bounded. A confirmed terminal
  attempt may be retried once on the other capacity type if budget remains. If a create response is lost, a
  missing run or an abort acknowledgement does not prove that it cannot appear or run later. The launcher
  exits 76 (record `uncertain`) when a child may still run, and 70 (record `infrastructure`) when it could not
  resolve its remote state; the gate reports both as one uncertain result (`child lane uncertain (infrastructure; retry later, child may still run)`), never a pass,
  a failure of the change or capacity. Recover the same request rather than starting a replacement or running
  locally.
- **Load.** Without `AGENT_FACTORY_SLOW_LANE=child`, or when the launcher cannot attach to its run (nothing
  was submitted), it runs the lane here unless `--no-local` is set, which makes it print why and exit 75 (see
  "How a lane runs", step 1). The gate also runs locally when it does not select child lanes, such as outside
  a run or for a project without a slow marker, `uv.lock` or `tests/`. In a run whose image cannot be looked
  up, or whose launcher sends nothing (see "Launcher failed"), no lane runs here unless
  `AGENT_FACTORY_LANE_RUN_HERE=1`: no child was launched, so a local run cannot race one. Once a launcher may
  have submitted, nothing runs here.

Every shard's tail ends with `test-lane: wall <s>s, peak memory <MiB>, <n> workers`, and the launcher prints
one line per shard with its child action's name, whether it ran on spot or on-demand, its seconds and its
code. That is where to look when tuning `AGENT_FACTORY_LANE_CPUS` or the memory request.

## OSS Flyte

The launcher uses a raw-container task,
`flyte.Resources` with a request and a limit, `flyte.Timeout` (`max_queued_time`, `max_runtime`) and the
`MaxQueuedTimeExceededError`, `MaxRuntimeExceededError` and `OOMError` it raises, and `remote.upload_file`. See
[oss-flyte-compat.md](oss-flyte-compat.md).

## How to verify each criterion

Each row names the tests that pin the criterion (their bodies were read, not guessed from their names) and, where the criterion is a source fact, a command. Test ids are relative to this folder. Criteria 18-22 are live runs: no unit test can stand in for them.

| # | Criterion (short) | Evidence |
|---|---|---|
| 1 | No `cpu=8` child; shards of `AGENT_FACTORY_LANE_CPUS` (default 2), request 3/4, limit all | `grep -n 'cpu=8' src/flyte_agent_factory/_slow_lane.py` finds nothing (exit 1)<br>`tests/test_slow_lane.py::test_a_shards_cpu_request_is_three_quarters_of_its_limit`<br>`tests/test_slow_lane.py::test_the_lane_task_is_built_per_size_and_runtime_and_registered_in_its_own_environment`<br>`tests/test_slow_lane.py::test_the_knobs_default_and_are_read_at_call_time`<br>`tests/test_slow_lane.py::test_the_cpus_knob_sizes_the_shards` |
| 2 | Every file in exactly one shard; split by test only past the longest child | `tests/test_lane_shards.py::test_a_plan_runs_every_file_exactly_once_and_never_splits_one`<br>`tests/test_lane_shards.py::test_the_shards_select_exactly_the_tests_the_unsharded_lane_selects`<br>`tests/test_lane_shards.py::test_the_parts_of_a_split_file_select_each_of_its_tests_once`<br>`tests/test_slow_lane.py::test_a_file_longer_than_any_child_could_run_is_split_by_test_across_shards` |
| 3 | Shard count from last durations, else seed, else size; target and cap | `tests/test_lane_shards.py::test_the_shard_count_covers_the_estimate_within_the_target_and_the_cap`<br>`tests/test_lane_shards.py::test_a_file_without_a_recorded_duration_is_weighed_by_its_size`<br>`tests/test_slow_lane.py::test_the_shards_reports_are_merged_and_their_durations_remembered`<br>`tests/test_slow_lane.py::test_the_repositorys_seed_tells_a_cold_cache_which_file_is_long` |
| 4 | Shard junits merge into the caller's path; exit code is pytest's over all shards | `tests/test_lane_shards.py::test_merged_junit_holds_every_case_of_every_shard_for_the_gates_parser`<br>`tests/test_slow_lane.py::test_the_lanes_code_is_pytests_over_the_shards_and_completion_is_recorded`<br>`tests/test_slow_lane.py::test_a_shard_that_failed_beside_an_unplaced_shard_fails_the_lane_and_names_the_test` |
| 5 | `-n auto` follows the cgroup `cpu.max` quota | `tests/test_lane_shards.py::test_cpu_allowance_is_the_affinity_cut_by_the_cgroup_quota`<br>`tests/test_slow_lane.py::test_the_lane_script_starts_one_xdist_worker_per_cpu_of_the_cgroup_quota`<br>`tests/test_slow_lane.py::test_checks_sh_starts_one_xdist_worker_per_cpu_of_the_quota_not_per_cpu_of_the_node`<br>`tests/test_gate_speed.py::test_local_pytest_is_limited_to_the_cpu_allowance` |
| 6 | At most 2 min spot, then 3 min on-demand; no lane on the session pod while a run is attached | `tests/test_slow_lane.py::test_the_spot_wait_is_bounded_short_and_the_request_fits_a_spot_node`<br>`tests/test_gate_speed.py::test_a_lane_without_capacity_is_not_run_here`<br>`tests/test_gate_speed.py::test_a_lane_the_launcher_did_not_run_fails_without_running_here_and_says_why`<br>`tests/test_test_lane_any_project.py::test_opted_in_a_launcher_in_a_run_runs_here_what_it_cannot_send_away` |
| 7 | A shard never placed: exit 69 and a one-line `<junit>.capacity` | `tests/test_slow_lane.py::test_a_shard_with_no_capacity_ends_the_lane_with_69_and_a_reason_and_no_completion`<br>`tests/test_slow_lane.py::test_without_a_junit_path_a_lane_with_no_capacity_still_exits_69_and_says_why`<br>`tests/test_slow_lane.py::test_a_capacity_file_of_an_earlier_run_is_removed_at_the_start` |
| 8 | The gate shows `no capacity`: neither PASS nor a project failure | `tests/test_gate_speed.py::test_pr_005_and_eng_004_report_no_capacity_and_it_blocks`<br>`tests/test_gate_speed.py::test_a_lane_without_capacity_is_not_run_here`<br>`tests/test_gate_speed.py::test_a_real_failure_in_the_other_lane_is_still_a_failure` |
| 9 | Capacity is not a preflight bounce; retries after 5/10/20 min; escalates after the 4th | `tests/test_capacity_wait.py::test_a_capacity_only_pre_review_retries_by_itself_and_then_reviews`<br>`tests/test_capacity_wait.py::test_three_capacity_retries_escalate_to_a_human_with_capacity_wording`<br>`tests/test_capacity_wait.py::test_a_capacity_outcome_in_a_mixed_pre_review_bounces_as_today`<br>`tests/test_capacity_wait.py::test_the_gate_reporting_no_capacity_waits_too` |
| 10 | Attempt runtimes come from the lane budget; the 900 s and 1200 s defaults scale with a concurrency cap | source check 10 below<br>`tests/test_slow_lane.py::test_a_shards_runtime_is_what_the_budget_has_left_after_its_queue_bound`<br>`tests/test_slow_lane.py::test_a_late_on_demand_retry_gets_only_what_the_budget_has_left`<br>`tests/test_gate_speed.py::test_the_launcher_gets_a_wall_budget_below_the_test_timeout`<br>`tests/test_gate_speed.py::test_checks_sh_gets_the_lane_budget_and_the_xdist_worker_count` |
| 11 | A failing test fails the shard, lane, gate and pre-review, is named in the junit, and beats a capacity outcome | `tests/test_slow_lane.py::test_the_lanes_verdict_is_the_last_thing_it_prints_and_names_the_failed_test`<br>`tests/test_slow_lane.py::test_a_shard_that_failed_beside_an_unplaced_shard_fails_the_lane_and_names_the_test`<br>`tests/test_gate_speed.py::test_a_real_failure_in_the_other_lane_is_still_a_failure`<br>`tests/test_gate_speed.py::test_a_lane_that_ran_and_failed_beside_a_capacity_file_is_an_ordinary_failure` |
| 12 | Out of runtime on spot, or OOM, is the change; out on-demand after a spot wait is capacity; setup is exit 78 | `tests/test_slow_lane.py::test_a_shard_that_runs_out_of_its_own_time_is_a_failure_of_the_change_not_of_capacity`<br>`tests/test_slow_lane.py::test_a_shard_killed_for_memory_is_a_failure_of_the_change_not_of_capacity`<br>`tests/test_slow_lane.py::test_a_shard_that_ran_out_of_a_runtime_its_spot_wait_shortened_is_capacity_not_the_change`<br>`tests/test_slow_lane.py::test_a_setup_failure_is_retried_once_on_demand_then_is_a_setup_failure_not_capacity` |
| 13 | `<junit>.result` tells change, capacity, setup and "never reported" apart; no record and no reason file is a failure | `tests/test_slow_lane.py::test_the_lanes_code_is_pytests_over_the_shards_and_completion_is_recorded`<br>`tests/test_slow_lane.py::test_a_shard_that_ran_out_leaves_an_outcome_record_and_the_junit_of_what_ran`<br>`tests/test_gate_speed.py::test_a_lane_whose_change_ran_out_is_a_failure_and_is_not_run_here`<br>`tests/test_gate_speed.py::test_a_failing_checks_script_without_a_capacity_file_is_an_ordinary_failure` |
| 14 | A lane run on the session pod without an attached run is labelled `ran here` | `tests/test_gate_speed.py::test_outside_a_run_both_lanes_run_here_and_say_why` |
| 15 | Any project's checks.sh can send a command lane through `$AGENT_FACTORY_TEST_LANE` | `tests/test_test_lane_any_project.py::test_a_root_layout_repo_and_a_workspace_project_get_the_same_lane`<br>`tests/test_test_lane_any_project.py::test_the_launcher_sends_a_command_to_the_child_when_a_run_is_attached`<br>`tests/test_test_lane_any_project.py::test_a_command_the_child_could_not_place_is_capacity_and_never_runs_here`<br>`tests/test_test_lane_any_project.py::test_every_ending_of_a_command_is_the_one_a_shard_has` |
| 16 | Only OSS-compatible SDK surface; `docs/oss-flyte-compat.md` updated | source checks 16 below<br>`tests/test_slow_lane.py::test_the_lane_task_is_a_raw_container_registered_in_its_own_environment`<br>No test pins that the launcher stays inside the documented surface; the commands show it, the test pins the raw-container task. |
| 17 | No base test deleted, none skipped, no waiver added | source checks 17 below<br>`tests/test_lane_shards.py::test_the_shards_select_exactly_the_tests_the_unsharded_lane_selects`<br>Not a test: whether an assertion was weakened can only be read from the baseline diff in source check 17. |
| 18 | Gate head run, 2-CPU shards, passes within 1200 s | Live: `docs/test-lanes-evidence/gate-2cpu.txt`, written by `python3 ops/lane_evidence.py <scenario>` (see "Measured on this cluster") |
| 19 | Gate head run, 4-CPU shards, passes within 1200 s | Live: `docs/test-lanes-evidence/gate-4cpu.txt`, written by `python3 ops/lane_evidence.py <scenario>` (see "Measured on this cluster") |
| 20 | One failing test: the 2-CPU gate run fails, names the test, no capacity outcome | Live: `docs/test-lanes-evidence/gate-2cpu-failing.txt`, written by `python3 ops/lane_evidence.py <scenario>` (see "Measured on this cluster") |
| 21 | Supervisor's `checks.sh` step passes within 900 s at 2 and 4 CPUs | Live: `docs/test-lanes-evidence/checks-2cpu.txt` and `docs/test-lanes-evidence/checks-4cpu.txt`, written by `python3 ops/lane_evidence.py <scenario>` (see "Measured on this cluster") |
| 22 | 64-CPU shards: `no capacity`, 0 tests run on the session pod | Live: `docs/test-lanes-evidence/gate-64cpu.txt`, written by `python3 ops/lane_evidence.py <scenario>` (see "Measured on this cluster") |
| 23 | Each of 18-22 has a committed evidence file from a committed script | `docs/test-lanes-evidence/*.txt`; the script `ops/lane_evidence.py` is pinned by `tests/test_lane_evidence.py` (what each scenario runs, at which size, in a scratch clone, and what its file records) |

Source checks, run from this folder in Bash. The base is the upstream commit used for this refresh;
in a workspace checkout the project is a subtree, while the upstream commit has `tests/` at its root.
Fetch that commit if it is not already in the local object database. This only fetches Git objects.

```sh
set -euo pipefail
base=f17d93cd372269959a2c250b84b197e9c67f134e
root=$(git rev-parse --show-toplevel)
if ! git -C "$root" cat-file -e "$base^{commit}" 2>/dev/null; then
  git -C "$root" fetch https://github.com/unionai-oss/flyte-agent-factory.git "$base"
fi
baseline=$(mktemp -d)
trap 'rm -rf "$baseline"' EXIT
git -C "$root" archive "$base" tests docs/oss-flyte-compat.md | tar -x -C "$baseline"

# 10: the default limits; capped runs scale them as described above
grep -nE '^TEST_TIMEOUT = |^_CHECKS_TIMEOUT_S = ' src/flyte_agent_factory/_gate_base.py src/flyte_agent_factory/_supervise_support.py

# 16: the SDK surface the launcher imports, the doc rows that classify it, and the doc changes
grep -nE '^(import|from) (flyte|httpx|obstore|connectrpc)' src/flyte_agent_factory/_slow_lane.py
grep -n '_slow_lane' docs/oss-flyte-compat.md
git diff --no-index --stat "$baseline/docs/oss-flyte-compat.md" docs/oss-flyte-compat.md || status=$?
if [[ ${status:-0} -gt 1 ]]; then exit "$status"; fi

# 17: report missing baseline tests, including tests in deleted files; fail on an empty baseline
python3 - "$baseline/tests" tests <<'PYTESTS'
import ast
import collections
import pathlib
import sys

base, current = map(pathlib.Path, sys.argv[1:])
files = sorted(base.rglob("*.py"))
count = 0
missing = False
for path in files:
    def names(file):
        if not file.is_file():
            return collections.Counter()
        tree = ast.parse(file.read_bytes(), filename=str(file))
        return collections.Counter(node.name for node in ast.walk(tree)
                                   if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                                   and node.name.startswith("test_"))

    expected = names(path)
    count += sum(expected.values())
    relative = path.relative_to(base)
    for name, number in (expected - names(current / relative)).items():
        print(f"{relative}: {name} missing ({number})")
        missing = True
if not count:
    sys.exit("Empty baseline: no test functions found")
print(f"Compared {count} baseline test functions")
if missing:
    sys.exit(1)
PYTESTS

# Review all test changes for weakened assertions; diff status 1 means differences were found.
status=0
git diff --no-index -- "$baseline/tests" tests > "$baseline/tests.diff" || status=$?
if [[ $status -gt 1 ]]; then exit "$status"; fi
cat "$baseline/tests.diff"
# Added skip/xfail markers need review (no output means none were found).
if grep -E '^\+[^+].*(mark\.skip|mark\.xfail|pytest\.skip|skipif)' "$baseline/tests.diff"; then
  echo 'Review added skip/xfail markers' >&2
  exit 1
fi
```

The missing-test check compares test names and counts within each file; it does not prove that assertions
were preserved. Review the diff as well. In `tests/test_gate_speed.py`, the infrastructure-failure and
failed-upload cases now expect code 70 and `uncertain` instead of preserving the launcher's exit code.
That classification is necessary to distinguish an unreported result, where a child may still be running,
from a confirmed test failure; a nonzero result alone would still fail closed. The tests retain the no-local-run,
no-capacity and diagnostic checks, and the infrastructure case also checks that the gate fails. The upload
case keeps the original exit 74 in the diagnostic. These changes do not justify weakening those assertions.

Every test cited above, in one command (about 20 s):

```sh
PYTHONPATH=src uv run python -m pytest -q -p no:randomly -n 0 \
  tests/test_slow_lane.py::test_a_shards_cpu_request_is_three_quarters_of_its_limit \
  tests/test_slow_lane.py::test_the_lane_task_is_built_per_size_and_runtime_and_registered_in_its_own_environment \
  tests/test_slow_lane.py::test_the_knobs_default_and_are_read_at_call_time \
  tests/test_slow_lane.py::test_the_cpus_knob_sizes_the_shards \
  tests/test_lane_shards.py::test_a_plan_runs_every_file_exactly_once_and_never_splits_one \
  tests/test_lane_shards.py::test_the_shards_select_exactly_the_tests_the_unsharded_lane_selects \
  tests/test_lane_shards.py::test_the_parts_of_a_split_file_select_each_of_its_tests_once \
  tests/test_slow_lane.py::test_a_file_longer_than_any_child_could_run_is_split_by_test_across_shards \
  tests/test_lane_shards.py::test_the_shard_count_covers_the_estimate_within_the_target_and_the_cap \
  tests/test_lane_shards.py::test_a_file_without_a_recorded_duration_is_weighed_by_its_size \
  tests/test_slow_lane.py::test_the_shards_reports_are_merged_and_their_durations_remembered \
  tests/test_slow_lane.py::test_the_repositorys_seed_tells_a_cold_cache_which_file_is_long \
  tests/test_lane_shards.py::test_merged_junit_holds_every_case_of_every_shard_for_the_gates_parser \
  tests/test_slow_lane.py::test_the_lanes_code_is_pytests_over_the_shards_and_completion_is_recorded \
  tests/test_slow_lane.py::test_a_shard_that_failed_beside_an_unplaced_shard_fails_the_lane_and_names_the_test \
  tests/test_lane_shards.py::test_cpu_allowance_is_the_affinity_cut_by_the_cgroup_quota \
  tests/test_slow_lane.py::test_the_lane_script_starts_one_xdist_worker_per_cpu_of_the_cgroup_quota \
  tests/test_slow_lane.py::test_checks_sh_starts_one_xdist_worker_per_cpu_of_the_quota_not_per_cpu_of_the_node \
  tests/test_gate_speed.py::test_local_pytest_is_limited_to_the_cpu_allowance \
  tests/test_slow_lane.py::test_the_spot_wait_is_bounded_short_and_the_request_fits_a_spot_node \
  tests/test_gate_speed.py::test_a_lane_without_capacity_is_not_run_here \
  tests/test_gate_speed.py::test_a_lane_the_launcher_did_not_run_fails_without_running_here_and_says_why \
  tests/test_test_lane_any_project.py::test_opted_in_a_launcher_in_a_run_runs_here_what_it_cannot_send_away \
  tests/test_slow_lane.py::test_a_shard_with_no_capacity_ends_the_lane_with_69_and_a_reason_and_no_completion \
  tests/test_slow_lane.py::test_without_a_junit_path_a_lane_with_no_capacity_still_exits_69_and_says_why \
  tests/test_slow_lane.py::test_a_capacity_file_of_an_earlier_run_is_removed_at_the_start \
  tests/test_gate_speed.py::test_pr_005_and_eng_004_report_no_capacity_and_it_blocks \
  tests/test_gate_speed.py::test_a_real_failure_in_the_other_lane_is_still_a_failure \
  tests/test_capacity_wait.py::test_a_capacity_only_pre_review_retries_by_itself_and_then_reviews \
  tests/test_capacity_wait.py::test_three_capacity_retries_escalate_to_a_human_with_capacity_wording \
  tests/test_capacity_wait.py::test_a_capacity_outcome_in_a_mixed_pre_review_bounces_as_today \
  tests/test_capacity_wait.py::test_the_gate_reporting_no_capacity_waits_too \
  tests/test_slow_lane.py::test_a_shards_runtime_is_what_the_budget_has_left_after_its_queue_bound \
  tests/test_slow_lane.py::test_a_late_on_demand_retry_gets_only_what_the_budget_has_left \
  tests/test_gate_speed.py::test_the_launcher_gets_a_wall_budget_below_the_test_timeout \
  tests/test_gate_speed.py::test_checks_sh_gets_the_lane_budget_and_the_xdist_worker_count \
  tests/test_slow_lane.py::test_the_lanes_verdict_is_the_last_thing_it_prints_and_names_the_failed_test \
  tests/test_gate_speed.py::test_a_lane_that_ran_and_failed_beside_a_capacity_file_is_an_ordinary_failure \
  tests/test_slow_lane.py::test_a_shard_that_runs_out_of_its_own_time_is_a_failure_of_the_change_not_of_capacity \
  tests/test_slow_lane.py::test_a_shard_killed_for_memory_is_a_failure_of_the_change_not_of_capacity \
  tests/test_slow_lane.py::test_a_shard_that_ran_out_of_a_runtime_its_spot_wait_shortened_is_capacity_not_the_change \
  tests/test_slow_lane.py::test_a_setup_failure_is_retried_once_on_demand_then_is_a_setup_failure_not_capacity \
  tests/test_slow_lane.py::test_a_shard_that_ran_out_leaves_an_outcome_record_and_the_junit_of_what_ran \
  tests/test_gate_speed.py::test_a_lane_whose_change_ran_out_is_a_failure_and_is_not_run_here \
  tests/test_gate_speed.py::test_a_failing_checks_script_without_a_capacity_file_is_an_ordinary_failure \
  tests/test_gate_speed.py::test_outside_a_run_both_lanes_run_here_and_say_why \
  tests/test_test_lane_any_project.py::test_a_root_layout_repo_and_a_workspace_project_get_the_same_lane \
  tests/test_test_lane_any_project.py::test_the_launcher_sends_a_command_to_the_child_when_a_run_is_attached \
  tests/test_test_lane_any_project.py::test_a_command_the_child_could_not_place_is_capacity_and_never_runs_here \
  tests/test_test_lane_any_project.py::test_every_ending_of_a_command_is_the_one_a_shard_has \
  tests/test_slow_lane.py::test_the_lane_task_is_a_raw_container_registered_in_its_own_environment
```

## The live seal test

`ops/probes/seal_pod.py` is the only test that can say whether the cluster **enforces** the sealed-role NetworkPolicy
(`docs/k8s-native-seal-cluster.md`); the unit tests (`tests/test_seal_*.py`) run the real relay and pod entry locally and
cannot. `projects/k8s-native-seal/checks.sh` runs it last, as `env -u PYTHONPATH .venv/bin/python ops/probes/seal_pod.py`,
from inside a slot: it attaches to the slot's run and submits child actions (spot with a bounded queue, then on demand).
Failing to attach exits 2, never a skip.

It measures ground truth with code the probe does not share (a raw TCP connect to 1.1.1.1:443, 3 s, from a pod with the egress
label and from an unlabelled control; a control that cannot connect fails the test), asks the probe for its verdict and
asserts they agree. Not enforced (no policy applied): `require()` must raise with the reason, the timeline row and the report's `seal`
field must carry it, and the pod must hold no canary secret, no service-account token, and read its identity from the
metadata server. Enforced: every self-check passes. Whatever the verdict, the pod spec is admissible under PSS baseline. Evidence:
`docs/test-lanes-evidence/seal-pod.json`. Exit 0 only when verdict and ground truth agree and every assertion held.

## Measured on this cluster

Measured on 2026-11-12/13 (the earlier rows; re-measured below) against the engine repository (7590 tests, 8180 after a later merge of main), from a child action of a
factory run on Union, with `AGENT_FACTORY_LANE_CPUS` set to the size under test. Nothing was skipped: the
merged junit holds every test of both lanes.

| Run | Limit | Wall | Outcome |
|---|---|---|---|
| Gate head run, 4-CPU shards | 1200 s | 531 s | PASS, 7586 cases; slow-lane shards 107, 162 and 336 s |
| Gate head run, 2-CPU shards | 1200 s | 683 s | PASS, 7587 cases; fast lane 4 shards of 197-286 s at about 1.5 GiB each, slow lane 6 shards, the longest (the Terraform benchmark file) 544 s on-demand |
| Gate head run, 2-CPU shards, one deliberately failing test added | 1200 s | 660 s | FAIL, and the junit names the failing test |
| Supervisor's `checks.sh` step running `factory-improvement/checks.sh`, 2-CPU shards | 900 s | 537 s | PASS, 7594 cases; lanes on the run's image, longest slow shard 413 s of pytest |
| Supervisor's `checks.sh` step, 4-CPU shards, after the round-1 fixes | 900 s | 498 s | PASS, 8176 cases, no capacity outcome |
| Gate head run, 2-CPU shards, one deliberately failing test, after the round-1 fixes | 1200 s | 581 s | FAIL, 8177 cases; the junit names the one failing test, no capacity outcome |
| Supervisor's `checks.sh` step, 2-CPU shards, after the round-2 fixes | 900 s | 550 s | PASS, 8194 cases, 9 shards all on spot, no capacity outcome |
| Supervisor's `checks.sh` step, 2-CPU shards, spot nearly empty (8 of 10 shards found none), after the round-3 fixes | 900 s | 546 s | PASS, no capacity outcome; the Terraform shard went on-demand first and ran 503 s |
| Supervisor's `checks.sh` step, 2-CPU shards, spot nearly empty (7 of 9 shards found none), Terraform file split by test, after the round-4 fixes | 900 s | 565 s | PASS, no capacity outcome; all 35 Terraform cases ran, longest slow shard 347 s on spot, both verdicts at the end of the output |
| Gate head run, 64-CPU shards (no node that size) | 1200 s | 342 s | `no capacity` for both lanes, 0 tests run on the session pod |

Re-measured on 2026-11-14 at commit `6f68aa4` (the round-1 fixes of agent-workspace#17: no lane runs on the
session pod while a run is attached), all from run `small-node-checks-w-2-0-cers88` on this cluster. Each row
names the child actions of its longest shard in each lane; the junit of every passing row holds all 8228
cases of both lanes (fast 8067, slow 161).

| Run (commit `6f68aa4`) | Limit | Wall | Outcome |
|---|---|---|---|
| Supervisor's `checks.sh` step, 2-CPU shards | 900 s | 682 s | PASS, 8228 cases, no capacity outcome; fast 5 shards (longest 255 s, `2kwxmjmyjm5yii7hfjgsbk088`), slow 6 shards (longest 283 s, `eckj3z34ohgw7mxipt9piqhdb`), most on-demand after spot found none; then ruff, docstring rules and mypy passed |
| Supervisor's `checks.sh` step, 4-CPU shards | 900 s | 312 s | PASS, 8228 cases, all 5 shards on spot (longest 258 s, `6jlqvaiktz1dx1wljnvsvu5gw`) |
| Gate head run, 2-CPU shards | 1200 s | 1009 s | PASS, 8228 cases, 11 shards all on-demand after 2 min on spot; the Terraform file whole in one shard, 702 s of pytest (`37bqzyvlg4480yuyagg4tg2yt`): the gate's 960 s child leaves it under the split threshold |
| Gate head run, 4-CPU shards | 1200 s | 216 s | PASS, 8228 cases, 6 shards all on spot (longest 183 s, `6yf01s843ne11tq3toze7z0fp`) |
| Gate head run, 2-CPU shards, one deliberately failing test added (local commit, not pushed) | 1200 s | 410 s | FAIL, 8229 cases; the junit names `tests.test_zz_demo_failure::test_a_deliberately_failing_test_for_the_demo`, the only failure; no capacity outcome |
| Gate head run, 64-CPU shards (no node that size) | 1200 s | 327 s | `no capacity` for both lanes after 2 min spot + 3 min on-demand each; 0 tests run on the session pod |

Re-measured on 2026-11-14 at commit `80c25bc`: the round-1 fixes, `--no-local` on the deployed launcher, the
wording of a short retry after a lost child, and the `AGENT_FACTORY_LANE_RUN_HERE` opt-in (unset here). All rows
are from run `small-node-checks-w-2-0-cers88`. Each row names the child action of its longest shard. The junit of
every passing row holds all 8261 cases of both lanes.

| Run (commit `80c25bc`) | Limit | Wall | Outcome |
|---|---|---|---|
| Supervisor's `checks.sh` step, 2-CPU shards | 900 s | 425 s | PASS, 8261 cases, no capacity outcome; one lane's 3 shards on spot, the other's 6 on-demand after spot found none (longest 327 s, `aymg6vesga77p7d9rf8fdszpy`); then ruff, docstring rules and mypy passed |
| Supervisor's `checks.sh` step, 4-CPU shards | 900 s | 434 s | PASS, 8261 cases, all 5 shards on spot (longest 383 s, `3dydi7njf3d4rh90gcl0mivq4`) |
| Gate head run, 2-CPU shards | 1200 s | 683 s | PASS, 8261 cases, 9 shards, most on-demand after spot found none (longest 502 s, `339cz4y9dqv2pzpj5fn5qp0su`) |
| Gate head run, 4-CPU shards | 1200 s | 237 s | PASS, 8261 cases, 5 shards all on spot (longest 202 s, `af84m1ld0310tlat1te6i3i4s`) |
| Gate head run, 2-CPU shards, one deliberately failing test added (local commit, not pushed) | 1200 s | 302 s | FAIL, 8262 cases, no capacity outcome. The failing shard's verdict line: `shard 1/3 (spot, child action 9ae4f061ia51enxk3jhkhtopl): exit 1: 1 failed, 2932 passed` / `FAILED tests/test_zz_demo_failure.py::test_a_deliberately_failing_test_for_the_demo`, the only failure in the junit. Longest shard: `shard 2/6 spot child action 2e6k0t5wphj46fkd238hiuqw1 289s code 0`. The failing shard's action shows `SUCCEEDED` on the cluster by design: the shard script hands pytest's code back in its output, not as the task's exit |
| Gate head run, 64-CPU shards (no node that size) | 1200 s | 327 s | `no capacity` for both lanes after 2 min spot + 3 min on-demand each, all four children `TIMED_OUT` (`MaxQueuedTimeExceededError`): first lane spot `29uxltlp41ai3dou71txmzhxv`, on-demand `c1xj4256zyguil5l81cipe6x7`; second lane spot `b2h0n4h8vooafckcmszshlt9a`, on-demand `3z3qktq380n3e7e3vz84xrbgg`; 0 tests run on the session pod |

At `1d528d1` the same six rows passed too: the `checks.sh` step at 2 and 4 CPUs took 310 s and 378 s, the gate
at 2 and 4 CPUs 497 s and 345 s. The failing-test run failed in 410 s, and the 64-CPU run reported `no capacity`
after 329 s.

Three earlier 2-CPU `checks.sh` runs at `b0630eb`, `48c256e` and `1d528d1` ended `no capacity` (exit 69),
and none ran tests on the session pod:

- One on-demand retry was not placed in time.
- One spot child was lost (`OutputUploadFailed`), which led to the `1d528d1` wording fix.
- One on-demand retry was placed in 4 s on a node about twice as slow as its siblings. It ran 393 s of pytest
  against their 201 s, then timed out at the 420 s left after the spot wait (`93wb2sbg8a3waklatw1wbl8ma`).

The `4-CPU` step at `b0630eb` failed only on `ruff format`, fixed in `9c15b08`.

Re-measured on 2026-11-14 at commit `c0926fa` (code unchanged since `80c25bc`) by `ops/lane_evidence.py`, in
run `small-node-checks-w-3-0-2gj89m`. Each row's evidence file, committed under
[test-lanes-evidence/](test-lanes-evidence/), holds the commit, the wall time, the outcome, the junit's case
count and failures, any capacity reason, whether anything ran on the session pod, the child actions launched,
and every lane verdict and shard line. Anyone in a run can redo a row with
`python3 ops/lane_evidence.py <scenario>` from this folder: it clones the commit into a scratch directory and
runs the supervisor's `_run_declared_checks` or the gate's `_run_head_pytest` exactly as the pre-review does.

| Scenario (evidence file) | Limit | Wall | Outcome |
|---|---|---|---|
| `checks-2cpu`: supervisor's `checks.sh` step, 2-CPU shards | 900 s | 391 s | PASS, 8261 cases, all shards on spot, no capacity outcome, nothing run on the session pod; ruff, docstring rules and mypy passed |
| `checks-4cpu`: supervisor's `checks.sh` step, 4-CPU shards | 900 s | 365 s | PASS, 8261 cases, all shards on spot, no capacity outcome |
| `gate-2cpu`: gate head run, 2-CPU shards | 1200 s | 584 s | PASS, 8261 cases, some shards on-demand after spot found none |
| `gate-4cpu`: gate head run, 4-CPU shards | 1200 s | 327 s | PASS, 8261 cases, all shards on spot |
| `gate-2cpu-failing`: gate head run, 2-CPU shards, one failing test committed in the scratch clone | 1200 s | 285 s | FAIL (exit 1), 8262 cases, 1 failure: `tests.test_zz_demo_failure::test_a_deliberately_failing_test_for_the_demo`; no capacity outcome |
| `gate-64cpu`: gate head run, 64-CPU shards (no node that size) | 1200 s | 331 s | `NO_CAPACITY` for both lanes after 2 min spot + 3 min on-demand each, 4 child actions launched and none placed, 0 junit cases, nothing run on the session pod |

After `tests/test_lane_evidence.py` was added, a 2-CPU `checks.sh` step at `b9a2d19` failed: one fast shard
stopped at 98% of its tests until its 600 s ran out (`4143p334x9xa3deyhonzojydb`, reported as the change, not
capacity, and nothing ran on the session pod). The new file was the only change in that shard, and one of its
tests ran a nested pytest under the xdist worker; that test now checks the failing test in-process, and its git
calls get no stdin. At `bd8255d` the `checks.sh` step then passed at 2 CPUs in 412 s and at 4 CPUs in 344 s, 8269
cases each (the 8261 above and the 8 new tests), no capacity outcome.

The long pole at 2 CPUs is `tests/test_bench_task_tf_bucket.py` (about 830 test-seconds, which its own cap of
two concurrent Terraform checks per container keeps from going faster with more workers). Kept whole it was one
shard of 410-540 s in its child: it fit the 600 s spot runtime `checks.sh`'s budget leaves (the budget's clock
starts before the upload, and `runtime_s` rounds down to whole minutes after taking off the 120 s queue bound;
the live task names `test-lane-600s` confirm it) but not reliably the 420 s left on-demand after a spot wait,
nor, once it had grown, the 540 s on-demand first. It now weighs more than 85% of the 600 s any `checks.sh`
child can have, so it runs as two parts of about 415 test-seconds in different shards, each under the 480 s
left after a full spot wait, and each tries spot first.

Pre-review round 4 failed with exit 1 and no visible cause: with spot nearly empty the Terraform shard went
on-demand first in `test-lane-540s-on-demand` and was `TIMED_OUT` at 540 s, its first attempt, so the lane
reported the change (exit 1) correctly, but the slow lane's lines had scrolled out of the supervisor's
12000-byte tail behind the fast lane's output. Its recorded duration had grown to 831 test-seconds. Hence
the two changes above: the verdict comes last, and a file that could outrun the longest child is split
rather than left to time out.
