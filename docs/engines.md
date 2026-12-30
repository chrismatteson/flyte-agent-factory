# Engines: Claude Code, the Codex CLI or Gemini

Each project has one long-lived **coordinator** session: the one that receives the brief, the inbox
direction and the supervisor's nudges, runs `delegate`, `ask-human` and `flyte-note`, and declares DONE. It
is the same session the code calls the *author* (`_author.py`). It runs on Claude Code or the Codex
CLI, or on Gemini (`agy`) when the profile configures `[gemini]` and `COORDINATOR_ENGINE = "gemini"` pins it
(see below); the workers it delegates to, and the reviewers, choose their engines separately (`DELEGATE_ENGINE`,
`JUDGE_ENGINE`, ...).

## Gemini engine


An operator can run `factory-setup.gemini_bootstrap_login` from chat, passing a
`secret_name` beginning with `gemini_login`. With exactly one slot naming a
`gemini_login`, the name may be omitted. Relay the sign-in link to the owner of
the Google AI Pro account. The owner signs in and pastes the code shown on the
callback page back into the `gemini-login` prompt. Name a different secret on
each slot with `gemini_login = "gemini_login_<slot>"` and redeploy. The slot
mounts it as `AGENT_FACTORY_GEMINI_LOGIN` (see [Where the login lives](#where-the-login-lives)).

The single-use authorization code passes through the HITL answer (and chat once).
It expires in minutes and cannot be redeemed without the PKCE verifier held by
the task's `agy` process. The token itself leaves the task only into the Flyte
secret (Union or OSS). The factory's sealed-credential path (`fgc1`, `_grant_seal`) is not used:
it seals to a live project supervisor's key published in its run report, travels
through that project's `direct-` inbox, and accepts only the `aws` kind. A setup
task has none of these; extending that path would add security surface. The
owner-local bootstrap described below remains an alternative.

Gemini is one more adapter on the shared engine interface (`_engine.EngineAdapter`), beside Claude and Codex.
It is **off unless the profile configures it** and is never a default: no role moves to Gemini by itself. It
uses the official, unmodified Antigravity CLI (`agy`) with the account owner's Google AI Pro login.

Every `agy` turn runs under a small containment shim (`_gemini_containment.py`). The shim makes itself a
Linux child subreaper (`PR_SET_CHILD_SUBREAPER`) before it starts `agy`, so any descendant that leaves the
process group (`setsid`, a double fork) is still reparented to the shim. When `agy` exits, or two seconds
after the supervisor asks it to stop, the shim kills every remaining descendant and reaps until it has no
children at all, then writes that turn's proof to a private pipe. The proof is a random per-turn nonce that
the supervisor sends the shim when it releases it; `agy` never inherits it or the pipe. The shim also marks
itself non-dumpable (`PR_SET_DUMPABLE` 0), so a same-user descendant cannot reopen its descriptors through
`/proc/<shim>/fd`, and runs `agy` with umask 077. The supervisor does the same to itself
(`PR_SET_DUMPABLE` 0) when the deployed adapter starts, and refuses to start Gemini turns if that fails.
The shim writes `agy`'s own exit status after the nonce and exits with a dedicated success code
(`CONTAINED_EXIT`, 0); it never forwards `agy`'s status as its own. The registered deployed adapter releases
the account lease and writes the token back only when every turn's shim delivered its nonce and exited
with that code. A shim that was killed, exited with any other code (a timeout, an error), could not become
a subreaper, or ran out of time proves nothing, whatever the pipe holds: the lease stays held until it expires (see [The account lease](#the-account-lease)). Containment has been tested offline against fake CLIs that escape their process
group; it has not yet run against the real `agy` in a pod.

To enable it, set `[gemini]` in the profile (see [profiles/README.md](../profiles/README.md#gemini)), name a Flyte
secret for the login on the slot, deploy, and run `factory-setup.gemini_bootstrap_login`:

```toml
[gemini]
account = "account-a"

[[slots]]
gemini_login = "gemini_login_main"
```

The deploy adds the `agy` CLI to the slot and sub-agent images, sets `AGENT_FACTORY_GEMINI_ACCOUNT` and
`AGENT_FACTORY_GEMINI_SECRET` (the `gemini_login` secret's name) on them, and mounts that secret as
`AGENT_FACTORY_GEMINI_LOGIN` on the slot and its `-sub` env, on both Union and OSS backends. There is no
Kubernetes Secret, Role or service-account grant to set up: only Flyte secrets and the factory state store are
used. A profile that still has the old Kubernetes-Secret credential table under `[gemini]` still loads: the table is ignored, and a
warning at load tells you to delete it. A profile with only `[gemini] account` stays reporting-only, and one without `[gemini]` is unchanged.

Then pick Gemini per role in `[policy]` (or a slot's policy, or the environment), with the model beside it:

```toml
[policy]
JUDGE_ENGINE = "gemini"          # or DELEGATE_ENGINE, COORDINATOR_ENGINE, <ROLE>_ENGINE
DELEGATE_GEMINI_MODEL = "..."    # <ROLE>_GEMINI_MODEL; empty leaves agy's default
DELEGATE_GEMINI_THINKING = "high" # <ROLE>_GEMINI_THINKING; empty leaves agy's default
```

### Choosing a Gemini model

`<ROLE>_GEMINI_MODEL` is passed to `agy --model` and `<ROLE>_GEMINI_THINKING` to `agy --effort`, for the same
roles that take `<ROLE>_GEMINI_MODEL` (`AUTHOR_` for the coordinator, as `AUTHOR_CODEX_MODEL` is for Codex;
the coordinator's keys are `AUTHOR_GEMINI_MODEL` and `AUTHOR_GEMINI_THINKING`, and
`COORDINATOR_GEMINI_MODEL` / `COORDINATOR_GEMINI_THINKING` are refused as unknown keys with a "did you mean
AUTHOR_GEMINI_...?" hint (there is no alias); `DELEGATE_`, `JUDGE_`, the judgement concerns and the
sub-agent roles). `JUDGE_GEMINI_MODEL` and `JUDGE_GEMINI_THINKING` apply to each judge concern
(`CORRECTNESS_`, `COMPLETENESS_`, `CRAFT_`) whose own key is empty, model and thinking separately. Thinking is one of `low`, `medium`, `high`, `xhigh`, `max`
(agy accepts which of them depends on the model); anything else is refused when the profile or policy is read.
Google's four levels Low, Medium, High (the default) and Extra High are `low`, `medium`, `high` and `xhigh`;
that `xhigh` is "Extra High" is expected but NOT VERIFIED live (`docs/gemini-cli-flags.md`).
The model is a slug as `agy models` spells it, with no default in the factory: empty means whatever agy picks.
agy has no other thinking control (`docs/gemini-cli-flags.md`).

Each Gemini turn records, in a coordinator timeline row (`gemini turn: ...`) and in `gemini-turns.jsonl` beside
the process's journal: the requested model, the model agy reported, the thinking level, duration, turns and token
counts (input, output, thinking, cached). agy reports a model only when one was requested (it echoes `--model` in `init`), so an unset
model reads "model not reported by agy" rather than a guess, and a reported model that differs from the request
shows as `MODEL MISMATCH` in the row. A failed turn also records what agy said went wrong (`agy_response`: one line, at most 500 characters, credential-shaped text masked), in the row, the jsonl and the usage record; a failed worker puts the same on the error it raises, with its usage trailer, so the call is still counted. A Gemini worker writes no timeline row itself: it returns the figures in its usage trailer
(`models`, `requested_models`, tokens, `thinking_tokens`, `turns`, `duration_seconds`, `effort`). The parent
writes one timeline row per worker call (`gemini <purpose>: ...`, with `MODEL MISMATCH` when the single requested
model differs from the single reported one) and adds the trailer to the usage ledger. The coordinator's turns go
to the ledger too, under `author@0` (the review round is not known there).

### For the Claude-vs-Gemini evaluation

Already recorded: model, thinking, duration, turns and tokens per Gemini coordinator turn (timeline row,
`gemini-turns.jsonl`, and the usage ledger under `author@0`, since the review round is not known there) and per worker call (timeline row and usage ledger fields `models`, `requested_models`,
`efforts`, `engines`, `thinking_tokens`, `turns`, `duration_seconds`; workers have no `gemini-turns.jsonl` here); review rounds and verdicts
from the existing review records; the coordinator's timeline. Hooks a follow-up needs: a role's engine is a pin
(`<ROLE>_ENGINE`), so the same brief can run once per engine by changing one key; `gemini-turns.jsonl` is the
per-turn source for the coordinator and the usage ledger the source for workers, for cost-like comparisons, and Gemini reports no dollar cost (`cost_usd` is 0), so token
counts are the comparable figure.

### Limits, and what is not built for Gemini

A Gemini pin is hard like any other (see "Pins and usage limits"). Gemini has no official headless quota window,
so the router shows no percentage for it: only a 429 from `agy` is a limit, noted like Codex's usage limit, and the
engine waits or the work moves on as for any limited engine. Four things are not built for Gemini:

- **Sealed Codex.** A sealed Codex role runs in its own pod pointed at the relay as a custom model provider
  (`-c model_provider="sealed"`, `base_url` the relay's `/codex`, key in `SEAL_KEY`); it never holds its ChatGPT token: the relay adds the
  access token and `chatgpt-account-id` and refuses hosted tools. Whether chatgpt.com accepts that request shape is
  unverified live (L6 not run). Sealed Codex is refused with `seal: codex cannot run sealed without holding its token`
  when the harness holds no ChatGPT token for the relay to inject; if chatgpt.com rejects the request, the turn fails
  with the upstream status in `proxy.jsonl` and the role is still never given the token (`docs/seal-pod-design.md` F6,
  `docs/sealed-runs.md`).
- **Sealed runs.** A sealed run refuses a Gemini coordinator ("a sealed run cannot use the Gemini coordinator
  engine", `_seal_session.begin`), and a Gemini worker refuses a seal (`_gemini_worker.py`). The seal modules'
  engine lists (`_seal_record`, `_seal_audit`) and `_bootstrap --engine` leave Gemini out.
- **The browser MCP for a Gemini coordinator.** No MCP config is written for `agy`, so a Gemini coordinator runs
  without the browser and a timeline row says so (`_gemini_coordinator.turn_browser_off`).
- **Turn limits and partial hand-back for workers.** A Gemini worker has no turn cap, and the adapter drops
  `max_turns` and `partial_base` (`_gemini_worker.py`), so a Gemini worker never ends at a turn limit with a
  partial patch and `plan.md` handed back, as a Claude worker does.
- **Codex's per-slot meter.** The one Google account serves the whole factory, so there is no per-slot Gemini
  meter and `RESERVE_ACCOUNTS` (`_queue.py`) is `claude` and `codex` only; Gemini's only limit is a recorded 429.

### Planner and admission

`[concurrency] per_engine` accepts `gemini` beside `claude` and `codex`
(`_profile_policy.ENGINES`). A pin to Gemini, on any role (`DELEGATE_ENGINE`, `JUDGE_ENGINE`, `PLANNER_ENGINE` and so on), is refused or
held early when the profile lacks `[gemini] account`, at three gates: the profile
does not parse (`_profile_policy.find_gemini_pins`, naming the key); a launch fails with "this profile has no
gemini configured" (`_factory._check_author_pin`, whose message begins with the pin's key, as
`AGENT_FACTORY_COORDINATOR_ENGINE pins gemini, but ...` for the coordinator); and a queued request whose pin
outlived the profile's `[gemini]` waits with the reason "no gemini is configured (add [gemini] account
to the profile)" (`word_no_token_message`, `_factory_policy.has_gemini`).
Gemini is never a default and never a fallback when Claude is exhausted: the planner offers
Gemini capacity only to work pinned to it (the request's pin, else the profile's `COORDINATOR_ENGINE`), and
unpinned work waits for its own engine (`_planner.plan`). The same holds in the pod: the router drops Gemini from
the engines a call may use unless that call is pinned to it (`_router.route`), so a judge on "a different engine
from the builder" (`QA_DIFFERENT_ENGINE`), a sub-agent or delegate whose Claude is exhausted, and the coordinator
choice never land on Gemini; a pinned role still does. Work pinned to Gemini (the request's pin or the profile's
`COORDINATOR_ENGINE`) is never moved to another engine by the planner: while a live run holds
the account it waits with the reason `account_busy` (`pin_unconfigured` when no account is configured). The queue
path (`_factory._dispatch_pending`) holds a second Gemini request the same way. The planner offers exactly one Gemini Capacity per
configured account, on the first free slot, however many slots there are, and none at all while a live run is on
Gemini (a launch on Gemini carries the `factory-engine` label that `_planner_facts.free_capacity` reads), because
the account lease allows one process at a time factory-wide: one live Gemini run at a time. A coordinator start
that still finds the account leased because another run holds it ("Account is not free") is a temporary condition
(`GeminiAccountBusy`): the pod names the busy account on the timeline and checks again every two minutes instead of
failing (outcome `account_busy`), and the work never moves to another engine, whatever `ENGINE_FALLBACK`
says. A rate limit, a disabled account or a bad login move the work to another engine when fallback is allowed;
any other lease refusal (outcome `lease_lost`) does the same, with a timeline row, and does not crash.
It has no quota window and a reserve of 0; a recorded 429 makes it unavailable until that limit expires.
`[concurrency] per_engine = { gemini = 1 }` is refused on a profile without `[gemini]`. Judge inputs map Gemini to the provider `google` (`_judge_inputs._PROVIDERS`).

The headless queue invokes `agy -p` once per turn with the prompt as an argument. The
[headless documentation](https://antigravity.google/docs/cli/headless/) documents stdin
streaming separately, and says streaming input ignores `-p`. Prompts in arguments may be visible
to other processes via process inspection and are subject to operating-system argument size limits;
avoid putting secrets in prompts and restrict process visibility on the host. The pending queue also
stores prompts on disk.

**Account risk.** The current Antigravity terms, owner-provided, 2026-12-02 (not a link: the owner supplied
this text; it is the wording this factory follows), prohibit:

> "(a) using entitlements or credentials (such as OAuth tokens) provided by the Antigravity service directly
> within third-party software, tools, or services outside the official Antigravity runtime; (b) modifying or
> bypassing the Antigravity runtime, or repurposing the Antigravity harness to act as a raw model proxy for an
> external agent loop or inference backend; or (c) sharing, pooling, or reselling individual entitlements
> across multiple users."

and permit:

> "running the unmodified Antigravity harness through its supported interfaces ... calling it as a tool or
> subagent from another harness, using the Antigravity CLI in headless mode, or configuring it through
> supported customization and extension mechanisms (custom agents, MCP servers, skills, rules, hooks,
> plugins ...)"

The stated consequence of a violation is "suspension of your Antigravity access with an appeal path ... no
impact on your broader Google account."

The design fits those terms in three ways, each pinned by a test:

- **Only `agy` uses the token (a).** The factory moves the token file between `agy`'s private `HOME` and the
  `gemini_login_*` Flyte secret, and checks its size, mode and JSON shape locally. No factory
  module that touches it imports a network client or names a Google endpoint; the only client is Flyte's own
  Secrets API, which talks to the Flyte backend. `tests/test_gemini_terms.py` scans those modules and the
  Gemini scripts.
- **`agy` runs unmodified, as a subagent (b).** The image installs the pinned release by SHA-256 and never
  patches it. Every turn is `agy -p` (headless mode) by absolute path with no flag that replaces its system
  prompt, turns off its tools or points it at another model endpoint, and an environment with no base-URL or
  proxy override. `agy` runs its own tool loop in a workspace on a task; the factory reads its final message
  and events. It never sends `agy` raw completion requests and never feeds its output back as a model step of
  another agent loop: see [Roles that may pin Gemini](#roles-that-may-pin-gemini).
- **One owner (c).** The `gemini_login_*` secrets and the `[gemini]` account are the deploying owner's own
  Google AI Pro entitlement. They are used only by that owner's factory projects, and must never serve other
  users, be shared, or be pooled: not across people, not across several accounts behind one deployment, not
  resold. A profile has exactly one `[gemini]` account (a second `[gemini]` table, or `[[gemini]]`, is
  rejected), and one `agy` process holds it at a time.

The API-key route ([Alternate auth routes](#alternate-auth-routes)) bills per token on a Google Cloud project,
not the Google AI Pro subscription, so it is opt-in.

The safeguards are one `agy` process per account across the whole factory, with no token
sharing with another client. A 403, `PERMISSION_DENIED`, or Terms of Service refusal is to trigger
a kill switch and alert the owner rather than retry or switch accounts. They have only been exercised with
fake `agy` processes; ask the owner before any live testing.

A 401 or other bad-credential response blocks the login. If the refusal recorded a fingerprint, a
different credential clears that mark on admission. The runtime records the mark without a fingerprint (`agy` may
have refreshed the login before the refusal), so a changed secret alone does not clear it. The supported recovery is
rerunning `factory-setup.gemini_bootstrap_login`: the owner signs in again, and storing that fresh login clears the
bad-credential mark (`_account_safety.clear_credential`). Do not delete safety records by hand to work around it.
A 403 or Terms of Service stop is separate and is not cleared by replacing the login; investigate the
refusal. There is no supported reset for that stop either.

### Where the login lives

The subscription login is one Flyte secret, the slot's `gemini_login` (`[[slots]] gemini_login = "gemini_login_..."`).
Nothing about it is a Kubernetes object, and the factory needs only `flyte.remote.Secret` (create, update, get,
listall) and Flyte's environment-variable secret mounts, the same on Union and OSS Flyte. Those calls have not been
checked live on every backend: a backend that answers UNIMPLEMENTED to an update shows up as the write-back log row
below, not as a crash.

```mermaid
flowchart LR
    owner[Account owner] -->|"signs in, pastes the code"| boot["factory-setup.gemini_bootstrap_login"]
    boot -->|"Secret.update, create on NOT_FOUND"| secret[("Flyte secret: slot gemini_login")]
    boot -->|"nonsecret record: a login is stored"| state[("State store: gemini-logins/NAME.json")]
    deploy["Deploy: placeholder for a missing login"] -->|"create only, if missing"| secret
    secret -->|"mounted as AGENT_FACTORY_GEMINI_LOGIN"| slot[Slot pod]
    secret -->|"mounted as AGENT_FACTORY_GEMINI_LOGIN"| sub[Slot -sub pod: workers, reviewers]
    slot -->|"staged in a private home"| agy[agy]
    sub -->|"staged in a private home"| agy
    agy -->|"refreshed token file, at session close"| wb{"Lease still held at its generation?"}
    wb -->|yes| secret
    wb -->|"no, or the API call fails"| row["Log line naming the secret (pod stderr)"]
    factory[Factory: Gemini-pinned launch] -.->|"launch check: is a login recorded?"| state
```

- **Storing it.** `factory-setup.gemini_bootstrap_login` runs `agy`'s sign-in in a setup task and stores the result
  with `Secret.update`, falling back to create when the secret is NOT_FOUND, then writes a record that a login is
  stored under `gemini-logins/<secret>.json` in the factory state store (`_gemini_secret.record_key`). The record is
  nonsecret: it holds when and by what it was written, never the login or a digest of it. The `agy` sign-in child
  gets only `HOME`, `PATH`, `TERM` and `AGY_CLI_FORCE_FILE_TOKEN_STORAGE`. factory-setup mounts the state deploy
  key when Gemini is configured, so that it can write the record.
- **Mounting it.** The slot and its `-sub` env mount the secret as `AGENT_FACTORY_GEMINI_LOGIN`. A pod holds the
  value it started with: a refreshed login that is saved is seen by pods started afterwards, not by running ones.
- **Staging it.** A turn writes the value into a private (0700/0600) temporary home outside the workspace and
  runs `agy` there with `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`. The variable is hidden from the session; only `agy`
  reads it.

### The account lease

Google accounts allow one live `agy` process. The factory enforces that with a lease in the factory state store
(`_account_lease.acquire_gemini`, `renew_gemini`, `release_gemini`, `holds_gemini`, `reset_gemini`):

- One key per account, `gemini/account-leases/<sha256 of the account id>.json`, holding the holder token, an expiry
  and a **generation**. Every change is a compare-and-swap on that one key, so it works on the git, bucket and
  volume `[state]` backends alike.
- The expiry is 300 seconds ahead and the holder renews it every 60 seconds (`HEARTBEAT_SECONDS`). A holder that
  cannot confirm a renewal before the last heartbeat interval stops its own turn.
- A start that finds the lease free, or expired, takes it and **bumps the generation**. The old holder's renew,
  release and write-back all compare the generation and no longer match: it is fenced, and cannot overwrite a
  login the new holder has since refreshed.
- A start that finds a live holder gets "Account is not free" and, for a coordinator, waits
  (see [Planner and admission](#planner-and-admission)).

```mermaid
sequenceDiagram
    participant P as Project pod (adapter)
    participant S as State store
    participant G as agy (private home)
    participant F as Flyte Secrets API
    P->>S: admission: planner and queue allow one Gemini run
    P->>S: acquire lease (key gemini/account-leases/...)
    alt free, or expired
        S-->>P: holder + generation N+1
    else live holder
        S-->>P: refused: account busy, retry later
    end
    P->>G: stage AGENT_FACTORY_GEMINI_LOGIN, start turn
    loop every 60 s while the turn runs
        P->>S: renew (CAS on holder + generation), expiry +300 s
    end
    G-->>P: turn result, refreshed token file
    P->>S: holds lease at generation N+1? (fresh read, the fence)
    alt held
        P->>F: Secret.update (create on NOT_FOUND, never delete)
        P->>S: record login stored
    else lost
        P->>P: log row naming the secret, no retry
    end
    P->>S: release lease
    Note over P,S: A holder that stops renewing expires after 300 s, and the next start takes the lease at generation N+2 and the old holder is fenced
```

**Operator reset.** An expired lease frees itself: the next start takes it over. Reset is for freeing it sooner,
for example when a holder is wedged but its heartbeat still renews. A refused start names the holder id, its
generation and expiry; `gemini-lease show` prints the same. Confirm by other means that the holder should stop, then
run, in the session shell of a slot where Gemini is deployed (the command is installed on `PATH` only there):

```sh
gemini-lease show --account NAME
gemini-lease reset --account NAME --confirm-holder HOLDER_ID --reason "why"
```

Reset works on a live or an expired lease. It refuses a lease whose holder is not the one named, or that changed
while the reset ran. A reset bumps the generation and records the operator (`--operator`, default the current
user), the reason and the time in the lease record. That fences the old holder: its next heartbeat finds the lease
lost and stops it, and its write-back is refused. The write-back fence also refuses a lease past its expiry, even
before anyone has taken it over.

*Residual risks.* Containment assumes `agy`'s descendants do not deliberately attack sibling processes. With
`kernel.yama.ptrace_scope` 0, other same-user processes in the container stay ptrace-able; the shim and the
supervisor are non-dumpable, but nothing else is. Set `ptrace_scope` to 1 or higher on nodes. Expiry alone does not
prove that a paused or partitioned holder has stopped; the generation fence stops its write-back, not its use of the
account for the rest of its turn.

### Refresh write-back

`agy` refreshes the access token during a session. At session close, when the staged file changed and the lease is
still held at its generation, the factory saves the new login with `flyte.remote.Secret.update` (create on
NOT_FOUND, never delete, so a pod starting at that moment never finds the secret missing) and refreshes the stored
record.

When it cannot be saved (the lease was lost, the Secrets API failed, or the backend answers UNIMPLEMENTED) the
factory writes a log line naming the secret and the error to the pod's stderr (not a timeline row) and does
**not** retry. Nothing else is needed: the next
process stages the stored login again, and `agy` refreshes it again, because Google's refresh tokens are
long-lived. Only if Google rejects the stored login does the bad-credential state (a 401 above) stop Gemini for the
account; the owner then reruns `factory-setup.gemini_bootstrap_login`, which stores the fresh login and clears
that bad-credential mark (`_account_safety.clear_credential`), so the next Gemini launch is admitted again.

### A login that is not stored

The deploy never waits for a login. The deploy child (`_deploy_child`, before `flyte.deploy`) creates
each `gemini_login` secret holding a placeholder when it does not exist (create only: a stored login is never
overwritten), because mounting a missing secret fails the pod. The missing-secret check skips a `gemini_login` that
exists or was just provisioned, so the slot's start-up and the auto-deployer are never blocked by a missing login.
If the placeholder itself cannot be created (a Secrets API error), that secret is reported missing with the reason
and the deploy waits, rather than deploying a pod that cannot mount it; the hand deploy (`ops/deploy_work.py`) stops
with an error naming the secret.

- A launch pinned to Gemini whose login is not recorded as stored is refused, with a message that names the secret
  and `factory-setup.gemini_bootstrap_login` (`_gemini_secret.launch_refusal`, called from
  `_factory._check_author_pin` and `launch_on_slot`, which the planner calls with the engine it chose). A launch
  that neither pins nor is admitted to Gemini never asks, and `adc` has no login.
- If the placeholder is staged at run time anyway, only that Gemini turn fails, with the same message.

### State backends and the `-sub` env

The lease and the stored-login record need only the state store's single-key compare-and-swap, so Gemini works on a
git, bucket or volume `[state]`; there is no longer a git-only requirement.

Gemini workers and reviewers in the `-sub` env have the profile (`pod_env`) and the mounted login but **no deploy
key**, as before. They therefore need a state backend reachable without it: a bucket or a volume. A git `[state]`
is reached with the deploy key, so do not rely on it for Gemini workers and reviewers.

### Interrupted author turn

A nonempty `gemini-pending.json` in the project state means its first direction may have
run, even if no result was recorded. Later entries may not have run. Restart and takeover
stop rather than replaying these directions. Stop the old author and confirm its processes
are gone before inspecting or changing its restored state; this procedure does not release
an account lease. Reconcile the workspace and any external effects, and decide what work
still needs a new direction. Do not copy the journal into the author's pending inbox.

To acknowledge the whole journal, place `gemini-recovery.json` beside it in the restored
state before restarting. Its JSON object must have `sha256`, the lowercase SHA-256 of the
exact bytes of `gemini-pending.json`, `operator`, the name of the person making the decision,
and `reason`, a nonempty explanation of the review and decision. For example, compute the digest with `sha256sum gemini-pending.json` and write the
object using your normal editor. Treat both files as potentially sensitive. The acknowledgement
is bound to that exact journal; a changed journal needs a new review and digest.

On startup the author archives the directions, digest, and reason under `gemini-recovery/`,
consumes the acknowledgement, and removes the pending journal. It does not submit the archived
directions. If startup is interrupted while resolving, inspect the journal and archive before
creating a fresh acknowledgement. Keep the archive with the project state for audit. Submit
any remaining work as a new direction after restart or takeover.

### Ambiguous author handoff

A handoff in `sending` or `accepted` in `author-conversation.json` may have executed. Stop the old
owner and all its processes before changing restored state. Inspect the recorded `handoff_pending`,
the destination conversation, workspace and external effects. Reconcile the work manually; do not
replay the recorded batch. Review `author-pending.json` and leave only later work that should still
run. Create it as `[]` if no work remains. An identical later message can remain only when the journal
records the batch's completed queue removal (`handoff_queue_removed` matches `handoff_batch_id` and
delivery is `accepted`). Otherwise recovery refuses matching text because its identity is ambiguous;
issue that work as a new direction after restart. Do not add or change the removal evidence manually.
If a Gemini turn journal also remains, use the interrupted author turn procedure above independently.

Place `author-handoff-recovery.json` beside these files with `sha256` and `pending_sha256` set to the
lowercase SHA-256 digests of the exact bytes of `author-conversation.json` and `author-pending.json`,
respectively, plus a nonempty `operator` and `reason` describing the review. Compute the digests with
`sha256sum` and write the object using your normal editor. Keep these files private: the journals and
archive may contain project directions. Any change to either journal requires a new review and decision.

Restart on the recorded destination engine. On restart, the author durably archives the decision and both journals under `author-handoff-recovery/`,
consumes the decision, then clears the handoff marker. It leaves the reviewed pending queue intact and suppresses a fresh project kickoff, including on later restarts.
If interrupted, inspect the journals and archive before making a fresh decision. Keep the archive with
the project state. This procedure does not establish that the old process has stopped or release a lease.

### Owner-local bootstrap (offline check only)

The account owner performs these steps on their own trusted machine, outside any recorded terminal,
chat, shared workspace, or version-controlled directory. Install the official, unmodified CLI using
Google's [getting started instructions](https://antigravity.google/docs/cli-getting-started). Review
the account risk above before signing in. Do not send authentication material, including the token,
through chat, command arguments, logs, or telemetry.

Supported platforms are Linux and macOS with a POSIX shell; Windows is unsupported (the helper exits 2). macOS
is untested. The pinned runtime image is linux/amd64 only.

Create a private home and start the CLI locally with a minimal environment, so unrelated credentials
are not inherited. The block below runs in a subshell (so `umask` does not leak into your shell), refuses an
`agy` that is not an absolute path or is group/world-writable, refuses a `PATH` with empty or relative entries,
fails if `$HOME/.agy-owner-home` already exists (see Recovery), and starts `agy` by absolute path with a fixed
`PATH`. Besides `HOME`, `PATH`, `TERM` and the storage selector it passes through only the variables below, and
only if set, so a browser can open and the login can reach Google: `DISPLAY`, `WAYLAND_DISPLAY`, `XAUTHORITY`,
`XDG_RUNTIME_DIR`, `BROWSER` (Linux desktop only), `LANG`, `LC_ALL`, the proxy
variables (`HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY` and lowercase) and `SSL_CERT_FILE`/`SSL_CERT_DIR`. Which
variables `agy` really needs is unverified. Because `HOME` is redirected, the browser may open a fresh, signed-out
profile; sign in with the intended account there. `DBUS_SESSION_BUS_ADDRESS` is deliberately
not passed: it is how `agy` would reach an OS keyring (Secret Service) instead of the token file. On a headless or SSH host there may be no browser: use a
machine with one (a URL-copy flow, if `agy` offers one, is unverified).

```sh
(
umask 077
AGY=$(command -v agy) || { echo "agy not found" >&2; exit 1; }
case $AGY in /*) ;; *) echo "agy must resolve to an absolute path" >&2; exit 1;; esac
case ":$PATH:" in *::*|*:[!/]*) echo "PATH has an empty or relative entry" >&2; exit 1;; esac
[ -z "$(find -L "$AGY" -prune \( -perm -020 -o -perm -002 \) -print)" ] || { echo "agy is group/world-writable" >&2; exit 1; }
AGY_HOME="$HOME/.agy-owner-home"
mkdir "$AGY_HOME" || exit 1
echo "Private home: $AGY_HOME"
set -- HOME="$AGY_HOME" PATH=/usr/local/bin:/usr/bin:/bin TERM="${TERM:-dumb}" AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1
for v in DISPLAY WAYLAND_DISPLAY XAUTHORITY XDG_RUNTIME_DIR BROWSER LANG LC_ALL \
  HTTPS_PROXY HTTP_PROXY NO_PROXY https_proxy http_proxy no_proxy SSL_CERT_FILE SSL_CERT_DIR; do
  if eval "[ -n \"\${$v+x}\" ]"; then eval "set -- \"\$@\" $v=\"\$$v\""; fi
done
env -i "$@" "$AGY"
)
```

Check the installed binary first: `agy --version` should match `ANTIGRAVITY_VERSION` in
`src/flyte_agent_factory/_images.py` (1.5.16), and for a hand-installed copy `sha256sum "$(command -v agy)"`
should match `ANTIGRAVITY_SHA256` there (the digest covers the release tarball, so compare the tarball you
downloaded).

If prompted, select Google OAuth and complete the browser login with the intended account, following
Google's [authentication guide](https://antigravity.google/docs/cli-install). Exit the CLI before
checking the resulting file. From this checkout, run:

```sh
python3 scripts/check_gemini_token.py "$HOME/.agy-owner-home"
```

This offline helper checks that the home, `.gemini/antigravity-cli` directories and
`antigravity-oauth-token` file are owner-owned and private, and that the file is a nonempty regular
file within the runtime size limit. It does not read, validate, print, modify, or transfer the token.
A failure requires the owner to inspect the local installation and permissions privately; the helper
does not fix them. If the login succeeded but the helper reports the token missing, `agy` may have used a
system keyring: the selector `AGY_CLI_FORCE_FILE_TOKEN_STORAGE` comes from this factory's staging code
(`_gemini_credentials.py`), not from Google documentation, and is unverified for `agy` 1.5.16. Keep this home private and do not use its login from another client.

On a cluster slot, the pinned CLI with this staging (private home, token file, no keyring) was verified live on
2026-12-07: a headless turn answered and the CLI refreshed the access token in the file
([gemini-live-evidence.md](gemini-live-evidence.md)). On an owner's own machine, the selector and private
environment have only been exercised with fake CLI processes.

The check helper itself never transfers the token, and no factory command takes a login from an owner's machine:
the supported way to store one is `factory-setup.gemini_bootstrap_login` in the cluster ([Where the login
lives](#where-the-login-lives)). This local home is only a way to check that a sign-in works, so remove it
when you are done (`rm -rf "$HOME/.agy-owner-home"`): a second copy signed in elsewhere is a second client of the
same login.

#### Local smoke test (owner's machine)

After the helper passes, the owner can check that the stored login really answers a headless prompt. This
runs only on the owner's machine, against the private home the sign-in block created; it does not register
or test the account in the factory. It applies the same checks and the same fixed environment as the sign-in
block (an absolute, not group/world-writable `agy`; a `PATH` without empty or relative entries; `HOME`, a fixed
`PATH`, `TERM` and `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`), passes only the locale, proxy and certificate
variables, and passes no display, browser or session-bus variable, so a missing or unreadable token file
fails instead of starting a new browser login or reaching a keyring. It refuses to run if the home is missing
or is a symlink.

```sh
(
umask 077
AGY=$(command -v agy) || { echo "agy not found" >&2; exit 1; }
case $AGY in /*) ;; *) echo "agy must resolve to an absolute path" >&2; exit 1;; esac
case ":$PATH:" in *::*|*:[!/]*) echo "PATH has an empty or relative entry" >&2; exit 1;; esac
[ -z "$(find -L "$AGY" -prune \( -perm -020 -o -perm -002 \) -print)" ] || { echo "agy is group/world-writable" >&2; exit 1; }
AGY_HOME="$HOME/.agy-owner-home"
if [ ! -d "$AGY_HOME" ] || [ -L "$AGY_HOME" ]; then echo "run the sign-in block first" >&2; exit 1; fi
set -- HOME="$AGY_HOME" PATH=/usr/local/bin:/usr/bin:/bin TERM="${TERM:-dumb}" AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1
for v in LANG LC_ALL HTTPS_PROXY HTTP_PROXY NO_PROXY https_proxy http_proxy no_proxy SSL_CERT_FILE SSL_CERT_DIR; do
  if eval "[ -n \"\${$v+x}\" ]"; then eval "set -- \"\$@\" $v=\"\$$v\""; fi
done
env -i "$@" "$AGY" --version
status=0
env -i "$@" "$AGY" -p "Reply with the single word OK" || status=$?
echo "smoke test exit status: $status"
)
```

Report back only: whether the helper passed, the smoke test's exit status and whether it answered OK, the
`agy --version` line, and whether any keyring or password prompt appeared during sign-in or the smoke test.
Never paste the token, the home's contents, or any other output.

#### Recovery

- The home is always `$HOME/.agy-owner-home`; a rerun refuses to start while it exists. Older attempts may have
  left `agy-home.*` directories: list them with `ls -ld "$HOME"/.agy-owner-home "$HOME"/agy-home.*`.
- After a failed or interrupted login, inspect the directory, then delete it with `rm -rf -- "$HOME/.agy-owner-home"`
  (`shred` is not meaningful on most filesystems) and rerun the bootstrap. The helper exits 1 on an incomplete
  login.
- Deleting the file does not revoke the grant. If the token may have been exposed, or the home is abandoned,
  revoke the app's access on the Google Account's third-party access page (myaccount.google.com, Security).

#### Alternate auth routes

Both alternates are opt-in and off by default: the factory arms one only when the profile names it with
`[gemini] mode` (`subscription` by default, `api_key` or `adc`; `_profile_policy.parse_gemini_mode`), and never
falls back from one route to another. Omit `mode` (or set `mode = "subscription"`) for the subscription login
above. Every route keeps the same single-runner [account lease](#the-account-lease), kill switch and 429 handling.

**API key** ([Antigravity docs](https://antigravity.google/docs/install/)): `agy` uses a Gemini API key only
when `~/.gemini/antigravity-cli/settings.json` has `"modelProvider": "gemini"` *and* `GEMINI_API_KEY` is set.
This is billed per token on the key's Google Cloud project, not on the Google AI Pro subscription.

The key is the slot's `gemini_login` secret, in the place of the subscription login: the same deploy mounts it
as `AGENT_FACTORY_GEMINI_LOGIN`, and it is subject to the same missing-login rules. Create its value from a
file, never by pasting it into chat or a command line (the value is the whole file, nothing else):

```sh
flyte create secret gemini_login_main --from-file /path/to/key-file -p <project> -d <domain>
```

Deploy first if you would rather replace the placeholder: a deploy creates a missing `gemini_login` with the
placeholder, and `flyte create` refuses a name that exists, so then delete the placeholder secret and wait for
the delete before creating it (the same steps as [secrets.md](secrets.md#rotation)). In the profile:

```toml
[gemini]
account = "my-gemini-key"
mode = "api_key"

[[slots]]
gemini_login = "gemini_login_main"
```

Each run stages the key in a private (0700/0600) temporary home outside the workspace, writes the
`settings.json` there, and passes the key to `agy` as `GEMINI_API_KEY`. Ambient `GEMINI_API_KEY`,
`GOOGLE_API_KEY`, ADC variables and gcloud configuration are stripped. A malformed key (not one printable
ASCII token) fails closed with a message that does not quote it. Like the OAuth token in subscription mode, the
key is visible to the `agy` process and the tools it runs. The write-back at session close compares the staged
file with what it started with, so an unchanged key is not written again.

**ADC** (`AGY_ADC_AUTH=true`): `agy` uses Application Default Credentials, which here means the pod's
workload identity; the factory mounts no credential file and strips `GOOGLE_APPLICATION_CREDENTIALS`. There is
no login to store, so `gemini_bootstrap_login` is not run and a Gemini launch is never refused for a missing
login.

```toml
[gemini]
account = "my-gcp-identity"
mode = "adc"
project = "my-quota-project"   # becomes GOOGLE_CLOUD_QUOTA_PROJECT
location = "us-central1"       # becomes GOOGLE_CLOUD_LOCATION
```

ADC still takes the account lease in the state store, as every route does. A slot with `gemini_login` set mounts
whatever the secret holds; with none, the staged value is the placeholder `adc`. The ADC and workload-identity
route has been tested only against fake `agy` processes, never live. Do not put credential values in the
profile; an unknown `[gemini]` key is rejected without echoing it.


### Roles that may pin Gemini

Every `*_ENGINE` pin accepts `gemini` when the profile configures it (`_profile._policy()` checks any key ending `_ENGINE` against `_profile_policy.ENGINES`, which includes `gemini`; `QA_DIFFERENT_ENGINE` and `ADMITTED_ENGINE` are not pins; `_usage._static_engine`
reads `<PURPOSE>_ENGINE`; `COORDINATOR_ENGINE` and `DELEGATE_ENGINE` go through `_pins`). Each one is a subagent
use: the role starts `agy -p` in a workspace (the coordinator's own, or a snapshot for a sub-agent) with the task
as its prompt, `agy` runs its own tool loop there, and the factory reads only its final message and events.
"Answer only" roles still run that tool loop in a snapshot; the flag only says the final message is the
result.

| Pin | Role | Why it is a subagent use |
| --- | --- | --- |
| `COORDINATOR_ENGINE` (`AUTHOR_ENGINE` is its alias) | the long-lived coordinator session | `agy` is the session: it works in the project workspace and runs `delegate`, `ask-human` and `flyte-note` as shell commands. Its instructions are a managed block in the workspace `GEMINI.md` (git-excluded; the project's `AGENTS.md` is untouched). It runs without the browser, puts the delivered line at the top of its `ask-human` message instead of a `PushNotification`, and is never sent `/compact`. Refused in a sealed run |
| `DELEGATE_ENGINE` | workers the coordinator delegates to | `agy -p` does the delegated task in its own workspace and reports back; no turn limit or turn-limit hand-back |
| `PLANNER_ENGINE` | the per-round planner | `agy -p` reads a workspace snapshot with its tools and returns a plan |
| `CONTRACT_ENGINE` | the acceptance contract | the same, over a snapshot, returning the contract text |
| `ARBITER_ENGINE` | the arbiter between judges | the same, returning a ruling |
| `JUDGEMENT_ENGINE` | answers to questions the work raises | the same, over a snapshot |
| `JUDGE_ENGINE` (every QA judge at once), or `CORRECTNESS_ENGINE`, `COMPLETENESS_ENGINE`, `CRAFT_ENGINE` | the QA judges | each judge runs `agy -p` over a snapshot, inspects and runs the work with its tools, and returns a verdict |
| `CORRECTNESS_CHECK_ENGINE`, `COMPLETENESS_CHECK_ENGINE` | the check of a judge's blocking findings | the same, with the findings in the prompt and the snapshot to verify against |

No role calls the engine as a one-shot text completion (a classifier, labeller or judge without a workspace and
tool loop). The coordinator uses `GeminiAdapter` directly in its project workspace. Reviewer roles use
`_reviewer._call_reviewer` to start a sub-agent action running `agy -p` in a workspace. A new role without an
agentic workspace and tool loop would have to refuse `gemini`.

## Choosing the engine

Set the `COORDINATOR_ENGINE` policy key to `claude`, `codex` or (when the profile configures it) `gemini`:

- in the profile, `[policy] COORDINATOR_ENGINE = "codex"`, or per slot under `[slots.policy]`;
- per launch, in the launch's `policy`;
- or, for a run, the environment variable `AGENT_FACTORY_COORDINATOR_ENGINE`.

A value other than `claude`, `codex` or `gemini` is a profile error. Pinning `gemini` (this key or any role's `*_ENGINE`) without `[gemini]` `account` is refused when the profile is parsed (`_profile_policy.find_gemini_pins`) or the project is launched (`_factory._check_author_pin`), or held in the queue (`word_no_token_message`); in a run where Gemini is not deployed the router waits on a hard pin ("pin gemini not configured") and drops a soft one with "pin gemini ignored: not configured" (`_router.py`). Pinning `codex` needs a Codex credential on the slot
(`[secrets] codex_token`, or the slot's `codex_login`); the pin is refused when the slot has neither rather than
run on Claude. The `project` task's `engine`
input beats the policy.

`AUTHOR_ENGINE` is the key's deprecated name and works as an alias, with a warning that names
`COORDINATOR_ENGINE`. Setting both to different engines is an error.

Without a pin, a new project takes the engine the planner admission chose, else the first engine deployed, which is
Claude unless the slot has only Codex; a resumed project stays on the engine whose conversation it holds (see the
`_choose_author_engine` docstring). The usage meters do not choose: they move a call to the other engine only when
the preferred one is exhausted or has refused it.

The same holds for the other roles. With no pin the builders (delegate workers, planner, contract writer) run on
Claude, and the judges run on Codex when the profile has a `codex_token` and `QA_DIFFERENT_ENGINE` is on (the default);
`JUDGE_ENGINE` pins all three judges, and a per-judge key wins over it.

## Pins and usage limits

A pin is **hard** unless `ENGINE_FALLBACK = "allow"`: when the pinned engine hits its usage limit, the role
waits for that limit to reset rather than moving to the other engine. The explicit pins are
`COORDINATOR_ENGINE` (profile, slot, launch or environment), its alias `AUTHOR_ENGINE`, the `project` task's
`engine` input, `DELEGATE_ENGINE`, and an engine direction sent to a paused project (see
[operating.md](operating.md#while-it-waits-on-a-usage-limit)). `ADMITTED_ENGINE` and the built-in role defaults
are not pins: they only say which engine to prefer, and a limited preferred engine is passed over.

- `ENGINE_FALLBACK = "allow"` (`[policy]`, per slot or per launch) makes the explicit pins soft again: a
  limited pinned engine hands over to the other one. Unset or `"wait"` keeps them hard; any other value is a
  profile error. A direction pin and the benchmark's `hard_pin` stay hard either way.
- A hard pin waits only for a usage limit. A pinned engine with no credential, or whose login is broken,
  is not waited for: the run asks a human, naming the fix.
- Delegate workers do **not** inherit the coordinator's pin. Their only pin is `DELEGATE_ENGINE`, and an
  explicit `DELEGATE_ENGINE` is hard like any other. An unpinned delegate never goes to an engine whose
  known limit has not reset, and a limited delegate waits (pinned) or re-routes (unpinned). A worker cut
  off by a usage limit hands back its partial patch and `plan.md`, as at a turn-limit end.
- Judge and reviewer pins (`JUDGE_ENGINE` and the per-judge keys) are unchanged by this: they still fall back.
  Making them hard too is a follow-up.

While the coordinator waits, the timeline row, the dashboard's phase label and `factory.status`'s `paused`
field all say which engine it waits for, until when (UTC), and why each other engine was not used.

**Migration.** Before this change a pinned coordinator moved to the other engine on a usage limit. A profile
or slot that sets `COORDINATOR_ENGINE` (for example `profiles/example-codex-personal.toml`) or
`DELEGATE_ENGINE` now **waits** for that engine's reset instead. To keep the old behaviour, add
`ENGINE_FALLBACK = "allow"` beside the pin.

## What each engine supports as coordinator

| | Claude Code | Codex CLI |
| --- | --- | --- |
| Session interface | `claude -p` with stream-json in and out, one long-lived process on pipes (`_stream_process.py`); the TUI on a pty only with `AGENT_FACTORY_CLAUDE_TUI=1` ([headless-author-session.md](headless-author-session.md)) | `codex exec --json`, one process per turn (`_codex_process.py`) |
| Standing instructions | `CLAUDE.md` managed block in the workspace | `AGENTS.md` managed block in `$CODEX_HOME` (not in the project's diff) |
| MCP servers (the browser) | `.mcp.json`, passed with `--mcp-config` | `$CODEX_HOME/config.toml` |
| Sub-agent roles (`scope`, `discover`, `prototype`, `shape`, `build`, `verify`) | yes, `.claude/agents/`, run in parallel inside the session | **no.** The instructions say to use `delegate` instead (one worker per chunk, `delegate --answer` for read-only review). The role files are still written to the workspace for workers; a timeline row says so |
| Browser MCP | yes | yes, through `config.toml` |
| `delegate`, `ask-human`, `flyte-note` | yes | yes (the same commands on `PATH`) |
| `PushNotification` (phone push on DONE) | yes | **no.** The instructions and the supervisor's nudges say to open the `ask-human` message with the line instead |
| Direction from the inbox | a `user` message, whole (any length, newlines kept), at any time: one sent during a turn is queued by Claude Code and answered next | **partial.** `codex exec` takes one prompt per process: a message sent during a turn is queued, journaled, and delivered as the next turn |
| Interrupt (`/stop`, a new direction) | yes | yes, ends the running turn; no mid-turn steering |
| Permission prompts | bypassed (`bypassPermissions`); a call that still needs approval arrives as a `can_use_tool` control request and `_permission_policy` denies it with guidance, interrupting the turn on a repeat | bypassed (`--dangerously-bypass-approvals-and-sandbox`); there are no dialogs |
| Compaction between rounds (`COMPACT_BETWEEN_ROUNDS`) | yes, `/compact` | **no.** Skipped, with a timeline row; `codex exec` takes no slash commands |
| Resume after a restart | the conversation in the checkpointed config dir (`--resume`) | the thread id saved in the checkpoint, plus queued messages |
| Usage metering | the setup-token's meter feeds routing; the author's turns, tokens and cost estimate come from its `result` events (`state/author-turns.jsonl`), and a conversation without them (a TUI one) from its transcript | **partial.** The meter comes from the usage Codex reports in `exec` events and feeds routing; per-round author token totals are read from Claude transcripts only, so none are reported for Codex |
| Usage limits | a `rate_limit_event` with status `rejected` and `resetsAt` in Unix seconds; the TUI fallback reads the notice's text | the usage-limit error in `exec` events, its reset time parsed from the message text (Codex reports no structured reset) |
| Liveness | a turn is in flight from our message until its `result`, and counts as working (up to an hour of silence); idle is the time of the last event after that | the running `exec` process |
| Claude app (Remote Control, human turns typed into the session) | **not in the stream session**: Remote Control is interactive-only, so direction comes through the inbox, `ask-human` answers and the Union console; the report's `[session]` lines remain the live view. The TUI fallback keeps it | no |
| Handoff on a usage limit | to Codex, when the profile has both a `claude_token` and a `codex_token` and the coordinator is unpinned or `ENGINE_FALLBACK = "allow"`; a pinned coordinator waits for the reset. The checkpoint is taken first, and the new engine is told what happened and to commit and push first | to Claude, likewise, resuming the earlier Claude thread when there is one. An unusable Codex token is handed over or ends the run |

A Codex coordinator is told in its instructions what it lacks.

A Gemini coordinator differs from the Claude one the same way, and is told so in its instructions
(`_instructions._project_memory`). It has no `.claude/agents` roles (use `delegate`; `delegate --answer` for
read-only review), no `PushNotification` (the supervisor's nudges and the instructions say to open the
`ask-human` message with the one-line delivery instead), and no `/compact` (`COMPACT_BETWEEN_ROUNDS` is skipped
with a timeline row). Its standing instructions are the managed block in the workspace `GEMINI.md`, which
`_gates.HARNESS_PATHS` keeps out of the project's diff; the project's own `AGENTS.md` is not touched. It runs
without the browser MCP, and a sealed run refuses it.


## Codex credentials

Codex runs on one of two credentials:

- **An access token**, `[secrets] codex_token`, mounted on every slot. It is created on a ChatGPT Business or
  Enterprise workspace's Access tokens page and never refreshes; when it is refused, store a new one.
- **A ChatGPT login**, `[[slots]] codex_login = "<secret>"`, for one slot. This is the way for a personal Plus or
  Pro plan, which cannot create access tokens. It is the `auth.json` of a device-code sign-in. Make one in a
  fresh Codex home, so it is a separate session from the one on your machine, and store it:

  ```sh
  export CODEX_HOME=$(mktemp -d)
  codex login --device-auth
  flyte create secret <secret> --from-file "$CODEX_HOME/auth.json" -p <project> -d <domain>
  rm -rf "$CODEX_HOME"
  ```

  A login rotates its refresh token on every refresh, so it belongs to one slot: the profile refuses one secret
  on two slots, or a login that is also `codex_token`. On that slot it takes the place of `codex_token`. The
  slot's coordinator is the one holder that refreshes; it writes each refreshed copy back to the secret within a
  minute, so the next pod starts on a live chain. Its workers get a copy without the refresh token and go to the
  other engine when that copy's access token is about to expire. Do not use the stored login anywhere else.
  If the login is refused, sign in again as above.
- **A ChatGPT login made in the cluster**, `factory-setup.codex_bootstrap_login`, instead of on your machine. The task
  runs `codex login --device-auth` in a pod, shows the link and one-time code as a HITL prompt (`codex-login-...`)
  and in the run report, and stores the resulting `auth.json` as the Flyte secret `secret_name`. With no argument
  it uses the profile's only slot `codex_login`. The name must start with `codex_login`, because chat may start the
  task (`run_task(name="factory-setup.codex_bootstrap_login", inputs={"secret_name": "codex_login_..."})`) and it
  must not be able to overwrite any other secret. From a shell: `PYTHONPATH=src uv run flyte run --root-dir src
  -p <project> -d <domain> src/flyte_agent_factory/agent.py codex_bootstrap_login --secret_name codex_login_...`
  ([quickstart.md](quickstart.md#codex-sign-in)). All secrets: [secrets.md](secrets.md).
