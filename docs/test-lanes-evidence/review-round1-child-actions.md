# Round 1 review: the live seal probe's child actions

Review round 1 judged 3968b057402f8e383340e3076709b00806aed450. The completeness judge failed C19 on the
supervisor fact "No child actions have run in this run". The platform's own record for run
`k8s-native-seal-r2-18-0-xlb2sn` contradicts that fact.

## The seal probe's child actions

All three are children of `a0`, each SUCCEEDED. Task names come from `ActionDetails.get`:

| Action | Task | Started (UTC) |
|---|---|---|
| `4951mnq9xsmjpfprikduar6pz` | `seal-pod-probe-labelled.connect_from_labelled_pod` | 2026-12-29 10:08:26 |
| `evkyz8ud8tkjpl9t6hogi0m13` | `seal-pod-probe-control.connect_from_control_pod` | 2026-12-29 10:08:26 |
| `cswmue33pfm3sefp637sayl6t` | `seal-pod-probe-labelled.run_sealed_role_pod` | 2026-12-29 10:08:30 |

These three are exactly the `a0` entries in `.flyte/children.json`, which `attach()` writes. The gate log
reports `ok   L2 verdict == ground truth` and `seal_pod: passed` at the same time.

## Why the supervisor fact said none

On this backend, `remote.Action.listall(for_run_name=...)` returns `task_name=None` for every action, `a0`
included. That is upstream #160/#178. The fact collector skips actions with an empty task name, so it
reports none whatever ran.

## The test lanes

The test lanes are not child actions. `_lane_dynamic_remote.submit()` starts each shard as its own run,
named `lane-<hash>`. All 16 lane runs named in the gate log exist and SUCCEEDED (tasks `test-lane-*`).
They started between 09:00:21 and 10:03:40 UTC, after this run's `a0` started at 08:55:38 UTC.

## Operator ruling (2026-12-29)

The platform record stands. The operator checked it with `get_action`: `4951mnq9xsmjpfprikduar6pz` is task
`seal-pod-probe-labelled.connect_from_labelled_pod`, SUCCEEDED at 10:08Z after one attempt.
`list_actions` on this run also shows `evkyz8ud8tkjpl9t6hogi0m13` and `cswmue33pfm3sefp637sayl6t`
SUCCEEDED at 10:08Z.

The supervisor fact is false because `Action.listall` returns `task_name=None` on this backend
(upstream #160/#178). The ruling directs: do not re-run the probes, and change no code.
