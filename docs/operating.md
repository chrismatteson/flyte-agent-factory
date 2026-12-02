# Operating a project

Launching, watching, steering and stopping projects, and how a session spins off work. Day to day you ask the chat
operator, which runs the tasks below for you ([chat-operator.md](chat-operator.md)); the commands here are what it
calls, and what a script or a terminal uses. How the parts relate is in [architecture.md](architecture.md).

## Running a project

```bash
PYTHONPATH=src flyte run --root-dir src src/flyte_agent_factory/agent.py project \
  --name oauth-device-flow \
  --repo git@github.com:me/myproject.git \
  --brief "Add OAuth device-flow login to the CLI. Done when ..."
```

A direct `flyte run` like this always starts fresh. Launching the same name again through the queue
(`factory.launch` or `ops/operate.py launch`, below) resumes that project's workspace (and its git state)
from its newest successful run, with the new brief appended as further direction. The conversation does not
come back: the coordinator starts a fresh session over that workspace.

## The launch queue

Projects started through the factory (`factory.launch` from chat, or `ops/operate.py launch`) never fail for
capacity. A launch is validated (name slug, brief size, repo allowlist, model), written to
`queue/<name>/` in the factory's state ([state-store.md](state-store.md): a dedicated bucket is the recommended production default, git the zero-setup trial, a volume for open-source single-node use; measurements and when to outgrow the bucket in [state-escalation.md](state-escalation.md)), and started at once if a slot is free; otherwise it waits and the
`factory.sweep` task (every 5 minutes, [webhook setup](deploy-webhook.md)) starts it when
a slot frees. The queue is first in, first out. Launching a
name that is already waiting replaces its brief and keeps its place; launching the name of a finished project
resumes it from its last published workspace with the new brief appended as direction. `factory.queue_list` and
`factory.queue_cancel` (and `ops/operate.py queue` / `cancel NAME`) show and edit the queue; `operate.py overview`
shows it too. Every identity that launches needs write access to the workspace repository, since, on the git backend, the state store (the state branch) lives there.
A project that has passed review releases 30 minutes after its session goes quiet (no direction, open question,
child action or delegation, and not on a usage limit), typically about 60 minutes after the pass because the
post-pass ask runs 30 minutes first. It snapshots, ends and frees its slot; launching the same name resumes it. Every
normal ending (release, `end-project`, `/stop`, a clean exit, but not a crash) publishes the workspace and then
dispatches the next queued project onto the slot it is freeing, so the queue does not wait for the sweep. The
dashboard shows the `released` state and who is waiting.
Concurrency is bounded by `cap` or `[concurrency] max_projects`; a launch over it waits.

### Why a launch waits

A waiting launch has one of these reasons. Every row of `factory.queue_list` carries the reason of the last
admission pass (the dispatcher's sweep, or the planner's run), so it can be one pass old: `wait_reason` is the
text and `wait` the detail, a `code` plus the keys below. A code both admission paths write has the same keys from
either.

| `code` | Meaning | Detail keys | Written by |
|---|---|---|---|
| `project_running` | its project's previous run is still live | `holders`: that run (absent before the first pass judges it) | both |
| `engine_limit` | its engine is at `[concurrency] per_engine` | | dispatcher |
| `no_token` | it pins an engine whose login is not deployed | | dispatcher |
| `no_codex_slot` | it pins Codex and no free slot holds a Codex login | | dispatcher |
| `loop_budget` | a loop launch whose slot budget says wait | | dispatcher |
| `no_capacity` | no slot it may use has headroom (a usage reserve or meter) | | both |
| `slot_contention` | another launch took its slot first; it retries | | dispatcher |
| `launch_retry` | its launch failed and is retried first next sweep | | dispatcher |
| `behind_retry` | it was not reached because a launch ahead is retried first | `holders`: that launch | dispatcher |
| `no_free_slot` | every slot is busy | | dispatcher |
| `priority_behind` | `low`, behind higher-priority launches that could start | `behind`: how many | dispatcher |
| `low_priority_waits` | the planner's word for `priority_behind` | `behind` | planner only |
| `file_conflict`, `pr_open` and the planner's other codes | the planner's own holds | `detail`: what holds it | planner only |
| `awaiting_admission` | queued since the last pass; not yet judged | | the listing |
| `unreadable_request` | the stored request cannot be read; the row has an `error` | | the listing |

The table below says where each hold also shows outside `wait`.

A `low` launch yields only to a higher-priority launch that could start now. One held by a reason of its own
(its engine, account, project or files) does not make `low` work wait, so a free slot is not left idle behind
it; when its hold clears it goes before any `low` launch. Expedite goes before normal, and a normal resume ranks
as a normal launch. When a resume's own run ends and hands over its slot, another project may take that slot but
`low` work may not: it is kept for the resume, and `low` work may take any other free slot. Projects on every
repository, the engine's included, share the same slots; no repository has a lane of its own. A launch that fails
for good, or is cancelled, holds nothing.

| Reason | Where it shows |
|---|---|
| a launch ahead of it in order, or a higher priority that could start (`low` starts only when no other launch that could start waits) | its position in the `queue` rows, and `priority_behind` with a count in `wait`. A gardening launch that was raised to a higher priority says why in a `gardening` line |
| the cap: `cap` live projects, or `max_projects` on the shared environment | `no_free_slot` in `wait`; the live projects are the `slots` rows |
| the engine's cap, `[concurrency] per_engine`; only that launch waits, a later one on the other engine may go | `engine_limit` in `wait` |
| a usage reserve: the launch's account has less than `k` times the hours to reset left | a `reserve` line in `queue_list` and `overview`, such as `claude reserve: weekly 22% left < 0.5%/h x 61h = 30.5% held back`, and `no_capacity` in `wait` on a launch it holds |
| its own project still has a live run: a resume waits until that run has ended and published its workspace, so two pods never work on one project; a hand-over frees its slot for other projects only, and not for `low` work | a `waiting_for` line in `queue_list`, `factory.status` and `overview`, and the log line `[queue] <name> waits: project_running: <run>` |
| the launch pins an engine whose login is not deployed | `no_token` in `wait` |
| every engine of a slot refused a call (a usage limit), so the slot cannot take a project | `no_capacity` in `wait` |
| a loop launch whose slot budget says wait (the `[loop]` caps are unset, or the daily or weekly cap is spent) | `loop_budget` in `wait` |

There is no command that sets the reserve from a terminal: use `factory.set_reserve` from chat. `ops/operate.py`
only shows the holds.

## Rotating the token

A secret mounted into a running pod does not change while the pod runs, so a replaced token reaches a project only
through a new pod. To rotate: update the Flyte secret named by `[secrets] claude_token` (or `codex_token`), then call
`factory.rotate_token` from chat (`run_task`, then `get_run_io`). It sends `/stop` to every live project, which
saves a checkpoint, publishes the workspace and ends, and queues exactly one resume of each, in the same lineage and
not as a new project. A resume waits for its old run to end (see "Why a launch waits") and starts on the next
dispatch, the end of another project or the `factory.sweep` tick, so a project is back within about five minutes of
stopping. Calling it again while the resumes wait queues nothing more; it repeats the stop for a run that has not
stopped. A live run that the queue did not start is reported as `skipped` and left running: stop it and launch it
again by name. `factory.queue_list`, `factory.status` and `ops/operate.py overview` show each waiting resume with the
reason `token rotated`. With no live project the answer is `nothing to rotate`.

## Steering it

| What | How |
| --- | --- |
| Send it work | signal the open `direct-` condition with your message |
| Answer a question | signal the `ask-` condition it opened |
| Watch the browser | open the browser app's URL |
| Stop it cleanly | signal a `direct-` condition with `/stop` |

```bash
flyte get condition <run-name>
flyte signal condition <run-name> <action-name> 'Also handle refresh-token rotation.'
```

Direction reaches the coordinator in its running conversation, so the session keeps its context. The
conditions are named `direct-a<attempt>-NNN` and `ask-a<attempt>-NNN`; `flyte get condition` lists the open ones.
`stop` and `/exit` stop a project like `/stop`.

### While it waits on a usage limit

A project whose coordinator engine is out of quota pauses until the earliest reset of an engine it may use,
then resumes on its own. The phase reads like `limited until 14:50 UTC, waiting for claude` (with the day,
`limited until Mon 16 Nov 00:40 UTC, waiting for claude`, when the reset is not today). `factory.status`
returns the same facts as a `paused` field (`null` when the project is not paused):

```json
{"engine": "claude", "until": 1794789600.0,
 "others": {"codex": "pinned to claude (ENGINE_FALLBACK unset)"}, "needs_human": ""}
```

`engine` is the engine waited for, `until` the reset in Unix seconds, `others` why each other engine is not
used, and `needs_human` what someone must do when no engine can run without help (a missing credential or a
broken login), otherwise empty. A pin's reason names what holds it: `ENGINE_FALLBACK unset` or its value,
`operator direction`, or `benchmark hard_pin`. When the pin is all that keeps a usable engine idle,
`needs_human` names that engine and how to lift the pin.

The router is asked again at every resume attempt, and each attempt writes a `router: author -> ...` row (a
repeat of the previous decision in the short form `(unchanged; retry at 22:40 UTC)`). A project that had
declared DONE is resumed twice; if neither takes, the router is asked again and the project waits for the
next reset it names. Each such round doubles the wait before the next (30 minutes, 1 h, 2 h, then every
4 h), until a resume takes, the engine switches, or a refusal states its reset. A reset a meter learns
during the wait, for an engine the coordinator may use, ends it a minute after that reset. A human is asked
only when no engine can run without one, or once per limit episode when three rounds in a row found no known reset on an
engine the coordinator may use (the engine keeps refusing with no reset time; under a hard pin, or once the
run has used its engine switches, the other engine's reset does not count, and the question says how to
lift that and when the other engine is itself limited until); the backed-off retries go on after that. After a pod restart the
saved reset still holds, so a restart does not bring back half-hourly retries of a pinned engine's weekly limit.

The review can wait on a limit too. When a reviewer is deferred by a usage limit after DONE, the phase
reads `limited until 06:02 UTC` (the router's retry time, the same time its `router:` row shows; with no
router time, the account's reset plus two minutes, at least ten from now), the
activity line reads `review waiting on the usage limit -- re-runs automatically at 06:02 UTC`, and a
`review waiting: ...` row names the limit. Nothing needs doing: at that time the review runs again by
itself, for the judges still missing, and the phase returns to `review round N`. It does not use a review
round and the session is not told. A review that is incomplete for another reason (a judge gave no verdict
or could not run) waits in phase `review`, not `limited`, and re-runs after three minutes, at most twice
per DONE; after that the session is told the work was not reviewed. A pod restart resumes either wait.

What you can send to the `direct-` condition while it waits:

| Send | Effect |
| --- | --- |
| `/stop` | ends the project at once, as when it is running; it does not wait for the reset |
| `/engine claude`, `/resume [on] claude`, `resume [now] on claude`, `switch to claude` (or `codex`) | the project switches to that engine now, through the handoff, if it can run; otherwise the timeline says when that engine resets and the project waits for it. The engine becomes a hard pin for the rest of the run |
| `/clear-limit`, `/clear-limit codex` | forgets the remembered usage limit of that engine (Claude by default) in this project and, through the state store, for every other project's pod (only this pod when the branch cannot be written), then the waiting review, the paused session and a waiting delegation try again at once ([remembered limits](#remembered-usage-limits)) |
| anything else | kept, and delivered once to the session when it resumes |

An engine direction counts only as the whole message, in any case and with an optional final `.` or `!`:
`please resume on claude when you can` is ordinary direction, delivered on resume. `/clear-limit` is matched
the same way: `please /clear-limit` or `/clear-limit foo` is delivered as ordinary direction.

### Usage meters

A Claude setup-token has no usage endpoint: Anthropic's `/api/oauth/usage` needs the `user:profile` scope, which
`claude setup-token` does not grant. So the factory meters a token by what its own sessions see and spend, never
by an extra call to Anthropic. A reading's `source` says where it came from:

- `cli-event`: a `rate_limit_event` (top-level `rateLimitType`/`utilization`/`resetsAt`, or
  `rate_limit_info.unifiedWindows`) in stream-json output: the structured author session's, which reports one
  with every turn and is the main source (`StreamClaudeProcess` hands each to `_usage.ingest_author_rate_limit`),
  and a delegated sub-agent's (`--output-format stream-json --verbose`; a benchmark's plain run is not
  metered). A `rejected` status is a refusal until its reset. `resetsAt` is read once, by
  `_meter.parse_event_reset` (seconds, milliseconds or ISO), for the meter and the author's own refusal alike. An event that names one window leaves the other window's last percentage in place
  while that window's reset is ahead, as does any reading without a percentage (a refusal). The window kept
  keeps the time and source it was measured at (`five_hour_observed_at`/`_source`, `weekly_observed_at`/`_source`
  on the meter, written only for a window carried this way), so a refusal does not make an old share look new.
- `statusline`: a coordinator on the TUI fallback (a `-p` session runs no status line) runs a status-line command
  (written into its `settings.json` beside the context guard's and the seal's hooks) that Claude Code passes the
  token's `rate_limits` after each message. The command keeps only the five-hour and weekly `used_percentage`
  and `resets_at` (`statusline-meter.json` in the session's config directory, numbers only, rewritten at most
  every 30 seconds unless they change), and the supervisor records it as a reading of the token.
- `cli-headers`: the `anthropic-ratelimit-unified-*` response headers, where a CLI surfaces them.
- `limit-text`: a refusal's own text ("You've hit your limit · resets ..."), which gives a reset but no percentage.

Readings reach the run report, so `factory.status` shows each project's meters. For the whole factory, run
`factory.usage` from chat (no inputs). For each Claude credential the factory holds (the work token and the
benchmark's, when that is another secret) it returns:

- `account`: the secret's name and the token's fingerprint, never the token;
- `observed`: the readings across the slot and benchmark runs of the last eight days. Each window comes from
  the newest reading that has it, preferring one whose reset is still ahead, so a newer five-hour-only event
  does not hide the week: `five_hour_pct` and `weekly_pct` (the share **used**), `five_hour_left_pct` and
  `weekly_left_pct` (what remains), their reset times (epoch seconds and ISO), and each window's own
  `*_observed_at` and `*_source`; `observed_at`, `age_s` and `source` are the newest of those. A window whose
  reset has passed is `expired` with no percentage. `limited_until` is set while a refusal is in force (the
  credential is out until then, whatever the percentages say) and `login_rejected` when the newest attempt was
  refused as a login (a token to replace). `null` when no session has seen any of these;
- `kind` and `measured`: `measured` (`true`) when a current reading from a measuring source exists, i.e. a
  window whose reset is still ahead (or, when the reading carried no reset, one younger than the window: five
  hours or seven days) with a percentage (`limit-text` is not one, and neither is a stale reading whose windows
  have reset); `estimate` when not measured but the factory recorded tokens or dollars for the credential;
  `unknown` otherwise;
- `provider_usage: "unsupported-for-setup-token"` with a sentence saying why (the plain note when not measured);
- `estimate`, labelled `"estimate"`: the input, output and cache tokens and the USD the factory's own sessions
  spent on that credential since the current weekly window began (the observed weekly reset less seven days,
  else the last seven days; a passed reset is not rolled forward), and in the last five hours (`five_hour`,
  from the same hourly records), with the window, its `basis`, and how many runs were counted. Sub-agent dollars are
  as the CLI reported them (`usd_subagents_cli_reported`); the coordinator's session reports none, so its
  replies are priced at list price (`usd_author_list_price`). Each run's report carries its usage by UTC hour
  for this (`cost.claude_usage`), and an hour is counted whole when any of it is in the window. A report written
  before these records existed counts nothing and is counted in `runs_without_hourly_records`. The estimate
  misses anything spent on the credential outside the factory. When a run listing was cut short at its bound
  or failed, or a report could not be read, `lower_bound` is `true` and the `basis` says the sums are a lower
  bound.

A listing or report that could not be read is named, by error class only, in `errors`. `factory.read_login_meter`
still answers for one token: for a setup-token it returns the newest measured reading of that credential from
the meter store and run reports when one exists (unchanged, with its own `observed_at`), else
`unsupported-for-setup-token` rather than `refresh-failed`. It makes no network call while Anthropic has no
usage endpoint for setup-tokens.

### Remembered usage limits

A refusal's reset time is remembered so that later calls route around the limit, but it is only a hint: the
account may have been reset by hand, or another pod may have found it open. Three things keep a hint from
outliving the limit:

- **Probe.** `LIMIT_PROBE_S` (thirty minutes) after a limit was last noted, one call is let through to find
  out. The router ranks that engine after the ones that are available (unless it is the preferred one) and
  the row says `remembered limit re-checked`. A refusal notes the limit again, which starts the thirty minutes
  over. The remembered reset is never replaced by that time: a deferral's row keeps `retry at <reset>` and
  adds `; re-check at <time>` when the probe comes first, and so do the waiting rows, the status phase and
  the dashboard. Every waiter (the review, the paused session, a pinned delegation) wakes at the earlier of
  the two, or when the limit is cleared, and asks the router again; the router then lets one call through.
  A QA cross-check takes the other engine's re-check when it is due: a refused probe falls back to the
  builder's engine through the retry.
  A rejected login is not probed: it waits for a replaced token. A limit saved before probing existed counts as
  noted when it was last read. The call the router lets through is the call that is made: a delegation chosen as
  the probe runs on that engine and is not deferred by its own claim, and an author handed over to an engine as
  its probe clears that engine's limit once the new session has answered: output grown after a submission to
  it, a minute on with no notice (startup output or a resumed transcript does not count).
- **Clear on success.** Any call that is answered on an account (a judge, a delegate, the session itself once
  it runs again after a limit) drops a limit noted before the call began, whatever reset time was remembered;
  a refusal noted after it stands. A reading older than the clear does not bring it back.
- **Shared.** A pod writes the limit it noted for an account to `limits/` in the state store (`docs/state-store.md`)
  (a hash of the account, the engine and times; never a token or a secret name; a Codex limit is kept per
  login, so one slot's success never clears another's), and writes `cleared_at` there when a call on that
  account succeeds while a limit is on record (no write per call). A pod that still remembers a limit reads
  those files every `LIMIT_SHARE_POLL_S` (one minute) and drops a limit noted before `cleared_at`; a pod with
  no limit reads nothing. The waiting review, the paused session (including the 30-minute wait after a reset
  nobody could read, and with either engine configured) and a delegation waiting for an engine resume at the
  next tick after a limit is cleared. A read or write the store refuses, or a record whose times are not
  numbers (read as absent; a `null` is absent without a log line), is logged at most once a minute (a record
  not written yet is no failure) and never fails or defers a call; a pod that cannot write to the state store (no deploy key, no
  network) keeps its limits to itself, and without a selected profile limits stay in their pod.

To clear by hand, for example after resetting the weekly limit yourself, send `/clear-limit [engine]` to one
project's `direct-` condition (it clears that pod at once and writes the engine-wide
record; the timeline row says when that write failed and the other pods were not told), or run
`factory.clear_limit` from chat (`engine` defaults to `claude`, any case): every pod, and the dashboard's
meters, drop what they remember about that engine within a minute. An engine-wide clear affects only limits
noted before it. `factory.clear_limit` answers `{"engine": ..., "status": "cleared"}`; when the state store
cannot be written no pod was told, and it answers `"status": "not cleared"` with an `error` saying the state
branch could not be written: retry once it is reachable. An engine other than `claude` or `codex` fails the task with an error.

## How it asks you things

Every project runs unattended: there is no attended mode and no `unattended`
option. The session never blocks on a permission prompt, and each question it
asks carries a timeout and a stated default that it takes if nobody answers.
A caller that still passes `unattended=` to `launch_project` or `run_project`
gets a `TypeError`, and `ops/operate.py launch --unattended` is rejected by
argparse. The slot task itself (started through Flyte directly; the MCP server can run it but that is unsupported)
silently drops an input it does not declare, so `unattended=False` there gets an
unattended run.

If a permission prompt does appear anyway (Claude Code still asks about some commands,
such as an `rm -rf` on a glob it cannot resolve), the supervisor presses Esc to decline it and
tells the session the prompt was declined. Nothing is typed into the session while a menu is
open, because text or Enter landing on it could approve the command. Review results,
direction, delegation notices and reminders are held until the menu closes, then delivered
in order. The decline message is the exception: if the menu is still open after two minutes,
it is dropped, since a later decline sends a fresh one. A session that keeps retrying the same prompt gets a different reply
from the third decline on. "The same prompt" means the same command, or the same rejection
reason. Claude Code's reworded description line is ignored, and so are redraws with letters or
spaces lost. The declines must be within 30 minutes of each other. The reply names the command
and the reason, and tells the session not to retry it or a variant. It also lists safer
alternatives. For a dangerous `rm`, those are a `mktemp -d` directory per run, explicit
absolute paths, or `shutil.rmtree` on a resolved path. Later repeats get a one-line reminder.
Six declines of any prompts within 30 minutes get a general "change approach" reply as well,
so alternating between two prompts is caught too. The timeline gets one row for each streak,
not one for each repeat, and nobody is asked. A human is told once, either after three
change-approach replies to one prompt or at the six-decline mark. Even then the supervisor
keeps declining, so the session is never left blocked on a menu.

A question is judged first: an engineering judgement call the factory settles itself, and only an
owner-reserved question opens a condition; see [judgement.md](judgement.md).

The session has commands on its PATH:

- `ask-human "<question>"` / `ask-human --approve "<question>"` — opens a Flyte
  condition and waits (up to its timeout). The run suspends durably, survives a restart, and can be
  answered from the Union UI, `flyte signal`, or `Condition.signal` — so the
  chat agent that started the project can answer too.
- `flyte-note "<progress>"` — writes a line into the run report.

Claude's own push notifications reach your phone when it needs a decision, if
your Claude Code is set up for them. Conditions are the channel for anything an
agent should be able to answer.

## Spinning off work

The coordinator (the policy role is still called `author`, so its keys are `AUTHOR_MODEL` and `AUTHOR_EFFORT`)
coordinates implementation through `delegate "<standalone brief>"`
(or `delegate --file brief.md`; use `delegate submit "status"` for a reserved word). Submission prints a job id immediately;
`delegate status` lists jobs and `delegate wait <id> --timeout 3600` prints the
worker summary and patch path, or exits nonzero on failure. A job waiting on an engine's usage limit shows in
`delegate status` as `<id> waiting for <engine> until HH:MM UTC` (with the date when it is not today), and
`delegate wait` prints that line to stderr when it times out. The coordinator reviews
the patch, commits any pending local work (three-way apply requires the index to match the
worktree for files touched by the patch), and applies the patch with `git apply --3way <patch-path>`, runs checks, and commits.
Workers receive a snapshot including uncommitted changes; they never edit the
session's workspace directly. Results stay in ignored `.claude-flyte/delegations/`.
For read-only exploration or research, use `delegate --answer "<question>"`;
`delegate wait <id>` prints the answer, saved as `summary.md`, without a patch.

`AGENT_FACTORY_DELEGATE_ENGINE=claude|codex` overrides the default (Claude: delegates stay on the
builder side, and judges go to Codex when it is deployed and `QA_DIFFERENT_ENGINE` is on). `AGENT_FACTORY_DELEGATE_MAX`
sets concurrency, default 3. Submitted workers are reattached after a supervisor
restart; jobs not yet submitted become failures. Set `AGENT_FACTORY_AUTHOR_MODEL` and
`AGENT_FACTORY_AUTHOR_EFFORT` at deploy time to change the coordinator's defaults;
explicit `project(model=..., effort=...)` arguments take precedence.
Codex roles use `AGENT_FACTORY_<ROLE>_CODEX_MODEL` and
`AGENT_FACTORY_<ROLE>_CODEX_EFFORT` (uppercase role, punctuation replaced by
underscores). Models default to Codex's own default; delegate/author effort is
`medium`, review/planning effort `high`. Effort accepts
`minimal|low|medium|high|xhigh`; invalid settings warn and use defaults.
Usage-limit fallback maps the Claude effort to Codex (`max` becomes `xhigh`),
unless a Codex effort override is set.


## Coordinator context guard

The [context guard](context-guard.md) is on by default. Set `AGENT_FACTORY_CONTEXT_GUARD=0` to turn it off.
It redirects large whole-file reads to exact source ranges and trims the coordinator's starting instructions.
Compare per-run `tokens.coordinator` before and after rollout and monitor review passes that fail hidden checks;
switch it off if either worsens. The benchmark was confounded and did not establish a measured improvement.

## What a project cost

The run report's *Cost & limits* section splits spend into four groups, each shown with its tokens (cache
reads included, since they are most of the coordinator's) and its dollars, and adds a **total**:

- **coordinator**: the long-lived main conversation, priced at list price (the interactive session reports no
  dollars);
- **in-pod helpers**: the coordinator's Agent-tool sub-agents, which share its pod, priced the same way;
- **sub-agents**: the review roles and other child-action sub-agents;
- **workers**: `delegate` runs.

The total adds all four. A Codex-authored run has no transcript to read, so the coordinator group is marked
`measured: false`, shows "not measured", and the total reads "without the coordinator (not measured)"; a project
that handed off from Claude to Codex keeps the Claude part as measured but partial. A coordinator model with no
list price shows tokens only, and the total reads "without the coordinator (no list price)". A group with no
usage otherwise shows zeros. The older `coordinator` row still shows the main
conversation and the helpers together, so figures from earlier runs stay comparable. In the JSON snapshot these
are `cost.breakdown` and `cost.total_usd`; the metrics block has `usage.coordinator` and `usage.helpers` next to
`usage.author`. The benchmark's case records carry `tokens.coordinator` and its report a `coord_cache_read` guard
(coordinator cache-read tokens per accepted case); the guard is shown beside the verdict and does not change it.

## Three tiers of help

Three tiers, cheapest first.

**In-process subagents** — the session roles in `.claude/agents/`
(`scope`, `discover`, `prototype`, `shape`, `build`, `verify`; see [architecture.md](architecture.md#the-roles)). Threads of the one process, sharing the container and
workspace: right for reading, reviewing and parallel edits, and free. Several
`verify` at once is the intended use.

**Child actions** — for anything needing its own hardware. The session attaches
to its own run and then writes ordinary Flyte:

```python
import asyncio, flyte
from flyte_agent_factory.child import attach

attach()

env = flyte.TaskEnvironment(
    name="train", image=os.environ["FLYTE_INTERNAL_IMAGE"], resources=flyte.Resources(cpu=2, memory="8Gi")
)


@env.task
async def train(lr: float) -> float: ...


print(asyncio.run(train(0.01)))
```

Own container, own hardware, own logs, own row in the run — and never a new
run, so the project stays one thing to watch, abort and bill. This replaced a
CLI with six verbs and a JSON file protocol: about 450 lines of worse.

Two rules, both learned by breaking them on a real cluster. The session is told the facts of *this* cluster
from the profile's `[compute]` table ([compute.md](compute.md)), so this page states the rules, not the facts:

- **The image must already exist.** Submission works regardless, but a bare
  `flyte.Image` name has no registry inside a pod and the child cannot pull it.
  Reuse `$FLYTE_INTERNAL_IMAGE` or a public image. Where the backend has an
  image builder (Union always; OSS when `[backend] image_builder = "remote"`),
  `flyte.sandbox.create(packages=[...])` builds a new one from inside a run;
  where it has none, the session installs packages when the task starts or
  asks the owner to publish an image.
- **Bound the queue, then fall back.** `max_runtime` only counts once a pod is
  placed, so without `max_queued_time` an unplaceable job waits forever in
  `WAITING_FOR_RESOURCES`, which is neither failure nor progress. Catch
  `MaxQueuedTimeExceededError`: the declared pools say whether spot, on-demand
  or both can place the work (a GPU is requested only where a declared pool
  offers it, with a queue bound at least that pool's declared start time), and
  a cluster without a declaration is probed first.

**Sub-agents** — `subagent(brief=..., role="<role>")`, a nested headless
`claude -p` in its own container, on a warm `ReusePolicy` pool. For work
deserving its own context window and a separate transcript. Nothing it produces
is merged automatically.

## Benchmarking an engine candidate

Production always deploys `[deploy] repo` main (the public engine). A modified copy of the engine, imported
into `projects/<name>/` of the workspace repo (`[direction] repo`), is benchmarked without ever becoming that
deploy source. Launch the `benchmark` task with the candidate's commit and where its copy lives:

```python
run = flyte.with_runcontext(mode="remote").run(
    bench,
    candidate_sha="<40-hex commit of the workspace repo>",
    source_repo="<owner>/<workspace repo>",
    source_path="projects/<name>",
    max_usd=0,  # an estimate; raise it to spend
)
```

`source_repo` must be `[repo] factory`, `[deploy] repo` or the `[direction]` repo; `source_path` is the
directory holding the copy's `src/` (default: the repo root). The bench fetches that commit, anonymously when
the GitHub App is not installed on a public repo, and deploys `<source_path>/src`. A path that is absolute,
contains `..`, or reaches outside the checkout through a symlink is refused. The baseline is a commit of the same repo (`baseline_sha`, a SHA or a ref of it), built from the same
`<source_path>/src` and deployed to bench environments the same way; the two arms then differ only by the change.
With no `source_repo` the baseline is `[repo] factory`'s root, as before. A profile with no `[repo] factory` takes
`[loop] repo` and `path` as the default source.

The candidate lands in `bench-c<12 hex>-<n>` (and `-sub`) environments, the digest being of (repo, path, commit):
never a production environment, never shared with another candidate, and apart from the `bench-<sha7>-<n>`
environments of an ordinary benchmark. The result summary records `source`. Nothing here writes `[deploy]` or
the deployer's state; promoting a candidate means merging it to the public engine's main like any other change.
