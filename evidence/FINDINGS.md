# lane-image-digest: live findings on the personal (OSS Flyte) factory, 2026-12-14

Session pod image: `docker.io/chrismatteson/agent-factory-browser:14501fd2d536707a19b30a49ea6a7299` (tag only,
as deployed from 353f161). Lanes were launched from this pod with this project's `src`: a launcher like
`_gate_tests.write_lane_launcher`'s, `AGENT_FACTORY_SLOW_LANE=child`, and the full `checks.sh` (fast and slow lane,
8 shards of 2 CPUs each, budget 1100 s).

Owner direction 001 (16:51Z) replaced the brief's digest resolution. The image is used as Flyte gives it, and a
registry lookup or pin is never added. Operator clarification 002 kept the other fixes below and decision-001 (c).

## Fixed here

1. **Tag-only run image.** `_lane_launcher.run` used to refuse any `FLYTE_INTERNAL_IMAGE` without `@sha256:`. It now
   uses the image as given and refuses only an empty one. Live (run5, HEAD 89ccc4e1b), every admitted attempt's
   binding image is the tag as given:
   `docker.io/chrismatteson/agent-factory-browser:14501fd2d536707a19b30a49ea6a7299`.
   The lane runs it created ran and SUCCEEDED, for example `lane-13e1e75fe0785450eea0bfb9b`
   ("2717 passed, 4 skipped") and `lane-22e00fb7ef5acb3cad61fb5a1`. Their timelines came from
   `remote.Action.get(run_name=..., name="a0").details()`.
   The digest lookup tried earlier on this branch is removed; `_registry.py` is identical to the import base.
   An empty `FLYTE_INTERNAL_IMAGE` is refused before any upload or submission as a configuration outcome: exit 78,
   recorded as `setup`, like `LaneConcurrencyError` (`test_missing_image_is_rejected_before_upload`). It used to be
   70, "infrastructure", which reads as retry-later. A digest-pinned image, as on Union, passes through unchanged
   (`test_digest_pinned_image_passes_through_unchanged`).
2. **Run names longer than 30 characters.** OSS Flyte refused every submission with `invalid run name
   "lane-<64 hex>": must be no more than 30 characters`. New attempts are named `lane-<first 25 hex>` (100 bits).
   An attempt already journalled or admitted under the old 69-character name keeps that name and is still
   recovered (`test_restart_reattaches_running_attempt[legacy_run_name]`).
3. **Organization.** OSS Flyte reports a task's org as `""` while the client initializes as `"local"`, so every run
   was refused as `run task does not match its claim`. An empty org reported by the server now matches. A named org
   must still match (`test_a_server_without_organizations_still_owns_the_run`).
4. **Claim reads (decision-001 (c)).** Each lookup and abort used to read the run's claim fresh, which is a git fetch
   under the state store's lock. The claim is now read from the local snapshot first. It is fetched fresh only when
   it is missing or different, and then still refused with BindingMismatch. A backend remembers the names whose
   claim it has proven, so repeat polls do no state-store fetch (counted in
   `test_polling_an_owned_run_does_not_fetch_the_state_store`). Task id and inputs are still checked on every call;
   they take about 0.1 s and are not a state-store fetch. `CALL_CAP_S` is unchanged. Live, lookup timeouts fell
   from every lookup (run 2b) to 3 cancellations in a whole run (run4).
5. **Report outputs in sorted order.** OSS Flyte returns the lane task's outputs as `o0`, `o1`, `o2` in sorted order
   (code, junit, tail), not the declared order (code, tail, junit). Every shard therefore parsed its junit XML as
   the pytest tail and reported "exit 0: no pytest summary" (run3). The reports are now found by their file name.
   In run4 the same shards reported "1661 passed, 1 skipped" and "2545 passed, 1 skipped".

## Phase 1 left these open (item 6 is fixed in phase 2, below)

6. **The state store serializes every fresh read in the pod, and a full suite polls it far beyond the 10 s cap.**
   `StateStore._locked` holds one lock across threads and an flock across processes of the pod. `Journal.read`
   and `Admission.read_closed` read with `fresh=True`. Each capped controller `_call` and each poll does at least
   one journal read (`_read_seconds_left`). The fast and slow lanes each have 8 shards. Measured from the session
   pod with `store.read(key, fresh=True)` (read-only):

   | concurrent fresh reads | median | max |
   |---|---|---|
   | 1 | 1.0 s | 1.0 s |
   | 16 | 9.7 s | 17.0 s |

   The Flyte calls are not the bottleneck. Measured standalone, with 16 concurrent callers:
   - `Run.get`: max 1.06 s;
   - `details`: max 0.01 s;
   - `inputs`: max 0.95 s;
   - reading a succeeded lane's outputs and both report files: about 0.4 s.

   Live effects:
   - **Outputs of succeeded lanes read as unavailable.** In run5, `lane-458b085e412164f0eae0c2dd9`,
     `lane-726c86752d3a4d2ab26d2a9eb` and `lane-7cde3ddd980ae6b0d960566d2` SUCCEEDED on Flyte. The controller still
     reported `successful attempt outputs unavailable`: its capped `_call(read_outputs)` waits for the state-store
     lock first.
   - **The 2-minute queue bound stretched to about 11 minutes.** Queued time is credited at most 10 s per poll, and
     polls are slowed by the lock. In run3, shards sat QUEUED from 16:21 to 16:32 without the bound firing, so they
     never moved to on-demand. Example: `lane-083f6d8b28c0cb5a2fbe88394`, QUEUED 16:21:35, ABORTED 16:32:24.
   - **Run5 got through less work than run4.** Run5 set `AGENT_FACTORY_LANE_CONCURRENCY=4` to match the cluster.
     Admitted attempts were held for most of the 1100 s, and five admitted attempts were never created on Flyte.
     The other shards ended "waited 833-993s for a concurrency slot".

   The fix belongs in the state store and lock (fewer fresh fetches per poll, or none under the pod-wide lock), or
   in the controller's use of them. Decision-001 put that redesign out of this project's scope. Until it is made, a
   full child-lane suite does not resolve on this deployment.
7. **Cluster capacity.** About four 2-CPU spot lane pods run at once in this namespace. In run4, each queued lane
   started only when another finished (timeline, 16:40-16:55). Even with a perfect queue bound, 16 shards of about
   5 minutes each need roughly 4 waves, which is more than the 1100 s budget. This is a property of the cluster, not
   the engine. `LANE_CONCURRENCY` is the profile knob for it.
8. **The pre-review gate runs the deployed engine**, so a project's own checks keep failing on these problems until a
   fixed engine is deployed. That includes this project.

## Live runs (all from this session pod, `AGENT_FACTORY_SLOW_LANE=child`, full `checks.sh`)

- run3, HEAD 22873155b: (4) is in; (5) was found here.
- run4, HEAD 4955f1b60: (5) is fixed, with real pytest summaries. Unplaced shards, which led to (6) and (7).
- run5, HEAD 89ccc4e1b: tag image as given, (1). `LANE_CONCURRENCY=4`. Succeeded runs' outputs were unavailable and
  admitted attempts waited for slots, which is (6).

## Phase 2 (operator direction 001): item 6 fixed

Operator direction 001 widened the scope to item 6. Commits `6b387746d` and `3038b5f2e` changed three things.

- **Fresh fetches are shared (`_state_store.py`).** A fresh read notes the number of the last fetch begun
  (`cache_dir/fetch-started`) before it waits for the lock. Under the lock, it fetches only if no fetch numbered
  above that has succeeded (`fetch-done`).
  - Both numbers are written under the lock and wiped with the cache. An unreadable number makes the read fetch,
    and a failed fetch records nothing.
  - No clock is compared. An independent check broke a first, time-based version in two ways: a cache wipe by
    another process, and a wall clock stepping back. Both are now regression tests.
  - `_cas` and `transact` are unchanged.
- **The controller (`_lane_controller.py`, `_lane_dynamic_remote.py`) makes fewer fresh reads.**
  - The journal deadline is written once, so it is read once.
  - A poll that sees no change does not rewrite the queued flag.
  - `DynamicLaneBackend.prepare` does the claim's store reads before the capped call, so `CALL_CAP_S` covers only
    the Flyte call (lookup, read_outputs, abort).
- **Queue credit.** The time between two queued lookups counts in full, so a slow poll no longer stretches the
  queue bound. A gap after a failed or unseen lookup is still capped, so unseen time is never credited.

Tests:
- `tests/test_state_store_fresh.py`: 16 concurrent fresh reads do at most 2 fetches (16 before) and see earlier
  writes. Further tests cover a read arriving mid-fetch, a failed fetch, sharing between processes, a wipe, a clock
  step and an unreadable number.
- `tests/test_lane_controller.py`: `test_a_slow_state_store_does_not_time_out_a_fast_backend`,
  `test_slow_polls_still_credit_the_queue_bound_by_elapsed_time` and
  `test_fresh_reads_do_not_grow_with_the_number_of_polls`.

### Live measurements (session pod, OSS cluster)

Concurrent fresh reads at `3038b5f2e`, from `PYTHONPATH=src python3 evidence/measure_fresh_reads.py 1 16`:

| concurrent fresh reads | before (median / max) | after (median / max) |
|---|---|---|
| 1 | 1.04 s / 1.04 s | 1.15 s / 1.15 s |
| 16 | 9.91 s / 18.73 s | 1.08 s / 1.12 s (earlier samples at 6b387746d: 1.18 / 1.22 s and 3.51 / 3.56 s) |

There were three full child-lane suites at `3038b5f2e`. Each used `ops/lane_evidence.py checks-2cpu` through
`evidence/run_lane_evidence.py`. That wrapper supplies the durable request id the engine now requires, sets this
project's name as the supervisor does, and keeps the logs.

- **L2: no concurrency cap, 900 s limit (budget 779 s).** No succeeded shard read as "outputs unavailable". For
  example, `lane-ec68510fd292243a9e5c7cd77` reported "2050 passed".
  - The queue bound fired on time and moved shards to on-demand: `lane-2ca0ed1da3ccc9b0d38f4900b` was ABORTED at
    the bound, then `lane-440123a9768c8a9b4a0a72a7d` ran on-demand.
  - The suite did not resolve, because of cluster capacity (item 7). Shards waited for slots, and three on-demand
    retries started with about 2 minutes of budget left and TIMED_OUT.
- **L3: `AGENT_FACTORY_LANE_CONCURRENCY=4`, before the wrapper set the project name.** The harness resolved the
  "project" to the clone root, so the scaled limit was 1320 s instead of 5389 s. Outputs were read ("2372 passed").
  Shards that could not get a slot within the unscaled budget did not run.
- **L4: `AGENT_FACTORY_LANE_CONCURRENCY=4`, scaled limit 5389 s: PASS.** This is the setup that item 6 broke in
  phase 1 (run5).
  - Wall time 2359 s.
  - Junit: 16407 cases, 0 failed. The fast lane had 16231 (28 skipped) and the slow lane 176.
  - All 16 shard child actions SUCCEEDED, and their outputs and junit were read.
  - `remote.Action.get(run_name=..., name="a0")` timelines are in `evidence/phase2-lane-actions.txt`, and the
    evidence file is in `evidence/phase2-checks-2cpu-cap4.txt`.

### Still true

- **Item 7.** Without `LANE_CONCURRENCY` matching the cluster, the full suite does not fit in the 900 s checks
  limit on this cluster (L2). This is the profile knob, not the engine.
- **Item 8.** The pre-review gate runs the deployed engine, so it keeps failing until these fixes are merged and
  deployed.
