# Declaring the cluster: `[compute]`

A session decides what hardware to ask for, and a wrong guess costs a run: a GPU requested on spot capacity
that has none is rejected, a pool scaled to zero looks unplaceable for ten minutes, and a pod that no pool can
place waits for ever. The profile's `[compute]` table says what the cluster offers, so every session reads the
same facts. The keys are in [profiles/README.md](../profiles/README.md#schema); the examples are
`profiles/example.toml` (spot CPU pools, an on-demand GPU) and `profiles/oss-example.toml` (a spot GPU pool
that scales from zero).

What a session is told is built in `_compute_note.py` from that table and from the backend (`[backend] kind`,
`image_builder`); the engine names no pool, device or cloud (`tests/test_no_cluster_literals.py` fails if it
does). The table is parsed by `_profile_compute.py`.

- **Declared pools**: each pool by name with spot or on-demand, its GPUs, taints and start-up time; a GPU
  request where the session picks the device (`gpu="T4:1"`; the default device first), each device with its own
  attempts: spot first where a spot pool offers it, then on-demand where an on-demand pool does. Every attempt is
  bounded by `max_queued_time` (at least the `startup_s` of the pools in that attempt plus five minutes) and
  `max_runtime`, falling through on `MaxQueuedTimeExceededError` or on a `RuntimeUserError` whose message
  starts with the scheduler's `infeasible:` verdict (raised at admission, before any pod runs, so nothing is
  repeated: this is how Union's GPU-less spot pools fall through to on-demand). Any other task error propagates. With
  one capacity for every device the text says "a GPU means `interruptible=...`"; otherwise it lists which
  capacity offers each device. Pools and tolerations a device needs travel with it in the snippet.
- **Spot for CPU work**: "spot first" is told only when a CPU spot pool without hard taints is declared (or nothing is
  declared). CPU work falls back to on-demand only when a CPU on-demand pool without hard taints is declared,
  or inventory is undeclared. `NoSchedule` and `NoExecute` block untolerated work; `PreferNoSchedule` is a
  soft preference, so placement remains uncertain. Each attempt has a queue bound of its eligible pools’
  longest startup time plus five minutes. With undeclared inventory, five minutes is a starting point, not
  evidence of capacity. A queue timeout triggers CPU fallback; admission rejections and other errors propagate
  because the recorded scheduler verdict has no confirmed SDK error code and message matching could repeat task
  side effects. Inspect a rejection before submitting again. If no usable CPU pool is declared, the session is
  told to ask the owner about capacity or tolerations.
- **Voice**: the voice environment takes the declared GPU on-demand first, preferring an untainted pool; when
  the pool it must use is tainted it carries the matching tolerations in a `flyte.PodTemplate`.
- **Tokens**: pool names, accelerators and taint keys, values and effects are written into the snippet, so
  `_profile_compute` refuses anything but letters, digits and `. _ / -` (and the three taint effects).
- **No GPU pool**: the session is told there is no GPU, to shrink the work to CPU, or to ask whether a GPU
  pool can be added.
- **Undeclared** (no `[compute]`, or no pools): the session is told nothing is known, to probe with a trivial
  job at the intended shape and a short `max_queued_time`, and to `flyte-note` that a declaration would save the
  probe. It asserts no pool, device or spot fact.
- **No remote image builder** (`[backend] kind = "oss"` without `image_builder = "remote"`): the session is
  not told to use `flyte.sandbox.create(packages=...)`; it installs packages when the task starts, or asks the
  owner to publish an image.

`ops/compute_from_nodes.py` drafts the table from `kubectl get nodes -o json`:

    kubectl get nodes -o json | python ops/compute_from_nodes.py

It reads pool, spot, accelerator, GPU count, CPU, memory and taints from the node labels and allocatable. It
cannot see a pool scaled to zero, nor `scale_from_zero` and `startup_s`, so those are emitted as comments for
the owner to complete. Check the draft before using it.

## Decisions

1. **The profile declares the cluster; it is not discovered or probed.** What a pool tolerates, costs and
   takes minutes to start is not in any API, and a pool at zero nodes is invisible to `kubectl`. On Union a
   factory pod cannot list nodes at all (the API answers 403) and the Flyte SDK has no nodepool or capacity
   call; on OSS the engine has no Kubernetes client and the factory's RBAC is the installer's. A probe from
   every session spends a run to learn what the owner knows. The owner's declaration is therefore the source,
   and its absence is said plainly ("undeclared: probe first") rather than papered over with a default
   inventory. A pool name belongs in the owner's private profile, never in this repository.
2. **A per-project GPU-hour allowance, default 0** (`project_gpu_hours`). One GPU-hour is one GPU held for an
   hour from placement, every attempt. Above 0 the supervisor counts the hours, asks the owner itself when the
   allowance is used, and stops the recorded GPU children if the owner does not answer in time. At 0 no GPU use
   is pre-approved, and that is enforced, not advised:
   - The session runs `PYTHONPATH=src python -m flyte_agent_factory.child gpu-request --hours N --why "<what
     for>"` (N finite and above 0; `--status` prints the allowance, grants, hours used, any pending request and whether GPU
     work is closed). The request is written beside the ledger (`.flyte/gpu-request.json`).
   - The supervisor asks the owner for exactly N hours (`GPU_ASK_TIMEOUT_S`, with the bridge's late-answer
     grace). A yes adds N to the granted hours and tells the session; a no, or silence, tells it the request
     was not approved and is not asked again. Only this request is a grant: an ordinary `ask-human` answer
     never is.
   - `attach()` installs a gate on `generate_task_identity_hash`, which both remote controllers call with the
     full task template before the action is created. A template asking for a GPU (container resources,
     `extended_resources.gpu_accelerator`, or a pod-template container asking for `gpu` or `*/gpu`: with
     a pod template the SDK moves the task's resources there) raises `GpuNotApprovedError` unless the ledger
     exists, is for this run, is not closed, and has approved hours left. The supervisor counts a child's
     GPUs with the same function (`child.count_template_gpus`), so what the gate holds back is what it counts. CPU templates are never affected and never read the ledger. This is in-process enforcement for
     sessions that use `attach()`; it is not a security boundary against a session that bypasses it.
   - So the supervisor also backstops: a recorded GPU child in flight while nothing is approved (or after the
     granted hours are used) is stopped, GPU work is marked closed, and the session is told to file a
     request. The supervisor opens no owner ask of its own for that; the session's request is what asks.
3. **An idle GPU is a session that stopped answering.** GPU children are not work the session is waiting on:
   a session that goes quiet with only GPU children running is nudged, naming them, and its GPU children are
   stopped when the session parks or the project is released after passing review. Nothing is stopped on a
   restart alone, nor while the supervisor cannot read the children, nor on old facts: if the details of a
   recorded child could not be read in the latest look, no GPU child is stopped that pass (one row says so, the
   release stays held) and the stop is retried until a look reads them.
   - **A look is a sweep.** One call reads at most `MAX_DETAILS_PER_LOOK` children's details (and stops at
     `LOOK_BUDGET_S`); the children it did not reach are reported as unreached, not dropped. The watch
     continues on the next pass, not after the poll interval, skipping what the sweep already read, and merges
     the calls. Only a complete sweep becomes the look a stop acts on, so no stop runs on part of the
     children; until then every unreached child counts as unread and the stop waits (the row says "unread, not
     read yet, or not in this run's listing"). The sweep lives in memory only: a restart or a failed listing starts it over.
   - **A recorded name is read, listed or not.** The listing of the run's actions is only a phase hint, and
     `Action.listall` can lag a just-created action, so "not in the listing" says nothing about hardware: the
     name's `ActionDetails` are read and classify it. If the control plane answers `NOT_FOUND`, the run has no
     such action ("absent"): a failed submission leaves such a name (the hook records it before the create
     RPC), and the checkpoint brings the old run's names back in `.flyte/children.json`. An absent name is
     unclear on first sight (the stop waits, one row says why); a second report at least `GPU_RETRY_S` later
     settles it as holding no GPU, and it is re-checked every `GPU_RETRY_S`. One that is later created is a
     new child. Settled names are in the snapshot's `absent`; the state is in memory only, so a restart holds
     the first stop once more.
   - *Rejected:* holding until the name is read (every park or release stop would wait for ever after a failed
     submission or a relaunch, since `.flyte/children.json` comes back with the checkpoint); settling on the
     first `NOT_FOUND` (the hook records the name before the create RPC, so a GPU child could be born inside
     the window and never be counted).
   - *Decision:* chosen over raising the per-call cap (which only moves the cliff and makes one call
     unbounded) and over per-child stop decisions on a partial look (which would stop some children on stale
     facts while others run). Assumptions: (a) an action the listing shows does not disappear from it mid-sweep;
     (b) the look's age (`_last_at`) is the sweep's start, the conservative reading.

## Not verified against a live backend

Every behaviour above is tested on synthetic Union-like and GKE-like declarations, with fake action details.
These are assumptions that no live backend has checked:

- **Where the submission gate sits.** The GPU gate wraps `convert.generate_task_identity_hash`. That call site
  was read from the installed SDK source, not observed on a running cluster: both remote controllers
  (`_controller.py` and the Rust-backed `_r_controller.py`, for tasks and task refs) call it with the full
  task template before the action is created. Union and OSS backends reach it through the same controllers.
  An SDK upgrade that moves the call would silently remove the gate. The supervisor's backstop, which stops
  an unapproved recorded GPU child, still holds if that happens.
- **What a declared pool admits.** Its spot or on-demand capacity, its taints and its startup delay are the
  owner's declaration. The engine does not compare them with the nodes the scheduler can actually place.
- **What the scheduler reports.** GPU-hours come from the attempt phases and timestamps Flyte reports
  (initializing plus running). Spot retries are assumed to appear as separate attempts on both backends.
- **What the control plane says for a name the run lacks.** `ActionDetails.get` for such a name is assumed to
  raise `ConnectError` with `Code.NOT_FOUND`. That is read from the SDK's `Action.abort` handling of that code,
  not observed. Likewise that the listing may lag a just-created action. If the code differs, the name is
  unread, never settled, and a stop waits on it.
