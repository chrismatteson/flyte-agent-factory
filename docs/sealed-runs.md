# Sealed runs: the pod seal (#170)

> **Sealing and the pod.** Every sealed role (the author, a sub-agent, a reviewer, a judge, a delegate worker, the
> plain arm) runs its engine in **a pod of its own**, built by one function (`_seal_pod_spec`), carrying the egress
> label `factory-egress: none` that a standard Kubernetes NetworkPolicy selects. The pod runs as a non-root user, holds no Flyte
> secret and no service-account token, and its only network peer is a per-role relay in the pod that launched it. The
> harness never runs a role in the harness's own pod, so there is no user namespace, mount or privilege for a role to use or for the
> cluster to deny. Design and decisions: `docs/seal-pod-design.md`; what the cluster must provide:
> `docs/k8s-native-seal-cluster.md`.

Engine root: `projects/k8s-native-seal/` (package `src/flyte_agent_factory`). All new modules
are `_seal_*.py` there; tests in `tests/test_seal_*.py`.

## Evidence this rests on

- **The mechanism is a pod, enforced by the cluster, and measured, not assumed.** A NetworkPolicy is intent; the CNI
  may not enforce it. So every role pod measures itself before any engine starts (its self-check), a probe child
  action does the same on a schedule, and `ops/probes/seal_pod.py` compares the probe's verdict with an independent
  connect from a labelled pod and an unlabelled control (`docs/test-lanes.md`). Its evidence is committed in
  `docs/test-lanes-evidence/seal-pod.json`.
- acscan-container-matrix: ordinary Flyte pods and `flyte.sandbox.create()` have open egress and allowlist modes don't
  stop direct TCP. A NetworkPolicy on a pod label does, where the CNI enforces it; where it does not, the self-check
  says so and sealed roles are refused.
- `claude -p` with `ANTHROPIC_BASE_URL` pointed at the relay reaches the model through the relay, which swaps in the
  real credential; its telemetry and `api.github.com` have no route.
- **Legacy record (retired mechanism).** The first design ran a role in an in-pod user-namespace jail (`_seal_net`:
  `unshare`, a network namespace, mount namespace hides and read-only binds). It was proved in a slot pod on 2026-11-16
  and retired because this cluster's AppArmor denies the `mount(2)` it needs (`docs/seal-pod-design.md` F1). Nothing
  below depends on it; records written under it carry `seal.fs_readonly` and no `mechanism`, and `_seal_audit` still
  reads them.

## Threat model and what "sealed" means

The adversary is a helpful agent looking for the answer, not one attacking the harness. Within that:
a sealed role **cannot reach** the reference fix/tests because (1) the task repo it gets has nothing
beyond the base commit and no remote, (2) its workspace repo holds nothing but the template, and (3) its
pod has no network except its relay, which allows only the model API (with the real credential added by the
relay, never held by the role), a date-frozen package index with the task project blocked, and push-only access to
its own workspace repo, plus the object store and the metadata server the NetworkPolicy admits. Instructions and the
guard hook are backstops that make attempts explicit in the record. Not covered: a role that uses the
object-store identity its pod runs as (residual F5, under Limits), and a platform that injects an identity into every
pod (F9). Recall from training data cannot be sealed; the report lists tasks older than the model cutoff.

## Layers

1. **Marking (operator-only).** A project is sealed when launched with a seal spec: launch input
   `seal` (JSON string) on the `project` task, carried by `ops/operate.py launch --seal <file.toml>` and
   `_factory.launch_project(..., seal=...)`. Not from brief text, issue text or labels. The spec is held
   by the supervisor (task input), and passed down to every sub-agent it launches as a task input.
   A sub-agent call from a sealed project without the seal is refused (fail closed).
   `SealSpec` (`_seal_spec.py`, validated at parse time, raises `ValueError` naming the field):
   - `task_repo` (https URL), `base_sha` (40 hex), `task_project` (PyPI name, may be "" for none),
   - `index_cutoff` (ISO-8601 UTC date; files uploaded after it are hidden from the index),
   - `model_hosts` (default `["api.anthropic.com"]`; codex adds `api.openai.com`, `chatgpt.com`),
   - `push_remote` (https URL of the workspace repo the session may push to; push only). Leave it out: the launch sets
     it to `https://github.com/<[seal] workspace_repo>.git` (`_seal_launch.resolve`) and refuses a different value,
   - `forbidden_paths` (globs; extra paths the guard denies reading), `allow_index` (bool, default true).
   `spec.sha256()` is the canonical-JSON hash recorded in every role record.
2. **Task snapshot** (`_seal_snapshot.py`): outside the seal, `git init`, `git fetch --depth 1
   --no-tags <task_repo> <base_sha>`, checkout detached at base, then remove remote, FETCH_HEAD,
   shallow-boundary leftovers other than base itself, reflogs, packed remote refs; verify
   `git rev-list --all` == [base_sha] and no other commit object exists (`git cat-file
   --batch-all-objects --batch-check` lists exactly one commit).
3. **Pod seal** (`_seal_pod_spec`, `_seal_netpol`, `_seal_relay`, `_seal_channel`, `_seal_pod_entry`, `_seal_selfcheck`,
   `_seal_probe`; `_seal_role.sealed_role` is the one entry point):
   - **The pod.** `build_role_pod_spec(shape)`: label `factory-egress=none`, `automountServiceAccountToken: false`,
     non-root with an explicit `runAsUser`, `seccompProfile: RuntimeDefault`, `allowPrivilegeEscalation: false`, all capabilities
     dropped, no host namespaces, no volumes, no `appArmorProfile` (the runtime default applies), `dnsPolicy: None` with a
     dead resolver and `hostAliases` for the bucket and the metadata server only (DNS is an exfiltration channel, so the
     policy has no port-53 rule). It is admissible under the PSS *baseline* (`admissible()`). `sealed_env` has no
     `flyte.Secret` and no secret-named env. The author runs in a pod too (`[seal] author_interruptible`, default off).
     **Size:** a role pod is requested at the sub-agent's size (`[resources.subagent]`) and runs beside the harness
     pod that holds its relay, so an open sealed role needs room for two sub-agent pods; `docs/small-nodes.md`'s budget
     counts unsealed projects only (sealing is opt-in), so leave headroom for one more sub-agent pod per sealed role.
   - **The NetworkPolicy** (`ops/seal_netpol.py` renders it from the profile; `docs/seal/networkpolicy-gke.yaml`):
     egress only, for pods with the egress label: the storage CIDRs on 443, the metadata server, and the relay pods
     (label `factory-seal-relay=true`) on the relay port. No DNS, no Flyte API, no kube API, no other pod. A standard
     `networking.k8s.io/v1` policy: an FQDN policy is an optional extra, there is no egress proxy.
   - **The relay** (`_seal_relay`, in the harness pod that launched the role; the `project` pod for the author) listens
     on TCP behind a per-role key. The role holds only that key, as its model "token". The relay: swaps in the real
     model credential for the allowed model route (Claude `/v1/messages`, Codex `/codex/responses`); refuses request
     bodies that ask for server-side tools (`web_search`, `mcp_servers`, ...); runs the guard on the tool calls in the
     conversation; serves the package index (hiding files uploaded after `index_cutoff` and every file of
     `task_project`), the push route (`git-receive-pack` only, author roles only, the GitHub token added by the relay)
     and the author's bridge routes; answers everything else 403. One JSONL line per request in `proxy.jsonl`, never a
     header, body, key or credential.
   - **The session channel** (`_seal_channel`, `_seal_pod_entry`): the work, the engine config dir and the transcripts
     travel over the relay's own connection (in-cluster TCP), never the bucket, because the pod's identity can read the
     whole runs bucket. Flyte inputs carry only a one-time claim. The harness ships the work in (minus
     `forbidden_paths`, which are never shipped), spawns engine processes in the pod, and collects the work back
     into a fresh staging directory with the `data` tar filter (a link that is absolute or leaves its root is
     dropped and listed in the role's `collect.dropped`; absolute or `..` members or device files refuse the collect;
     the pod skips `.venv`, `node_modules` and the other regenerable trees). Nothing the pod sends back is trusted.
   - **The self-check** (`_seal_selfcheck`) runs first in every role pod, before any engine: each blocked target
     (`1.1.1.1:443`, a canary port on the relay's pod, ...) must fail within 3 s, `example.com` must not resolve, the
     relay and the object store must work, the metadata identity must equal `[seal] expected_identity` (when unset the check passes but reports `identity: not pinned (observed <email>)`, and the "bucket-only identity" guarantee does not hold: set `expected_identity = "<gsa email>"` under `[seal]` in the profile), no
     secret name or secret value (hashes, in the environment and in `/proc/1/environ`) and no service-account token
     file may be present. Not enforced exits 86 and the launch raises `SealUnavailable` with the first failing check.
   - **The probe** (`_seal_probe`) measures from the other side. *Positive controls first*, from the unlabelled harness
     pod: each blocked target must be reachable from there; a control that fails makes the verdict `inconclusive`,
     which counts as not enforced, because a blocked connect proves nothing when it would fail anyway. Then a probe
     role pod runs the self-check; the verdict is cached for `[seal] probe_ttl_s` (default 3600 s). A sealed project's
     launch calls `require()` before its author starts.
   - **Unavailable blocks, never degrades** (decision, design §8). If the seal is not enforced, a sealed project stops
     before its author starts (`NonRecoverableError` carrying the reason), a sub-agent whose pod's self-check fails
     raises `SealUnavailable`, and nothing is ever run unsealed: a benchmark role run unsealed voids its result.
     Surfaces: one timeline row (`seal: not enforced - <first failing check>; sealed roles refused`, or
     `seal: enforced (pod, checked HH:MMZ)` once per TTL), the report's `seal` field
     (`{mechanism, verdict, reason, checked_at}`) and `ops/operate.py status`, which prints `seal: <verdict> (<reason>)`
     for a sealed project.
   - Legacy comparison, what replaced the retired jail's mount guarantees: forbidden paths are not shipped (the ship filter drops them and
     refuses a root inside one); the record is never shipped (a shipped root that holds it is refused); the guard's
     authority moved into the relay; there is no shared filesystem, `/tmp`, IPC or PID namespace with the harness.
4. **Tool limits + guard** (`_seal_guard.py`): settings fragment for every sealed claude role:
   `permissions.deny` += `WebSearch`, `WebFetch`, `mcp__browser__*`; `hooks.PreToolUse` matcher `.*`
   running `PYTHONPATH=src python -m flyte_agent_factory._seal_guard` which denies: web tools; browser MCP; Bash commands
   that fetch from a non-local git URL (`fetch|pull|clone|ls-remote|fetch-pack|archive --remote|remote update|submodule
   update`, `--unshallow/--deepen`), `git remote add|set-url` of a non-local URL, `gh` (except `--version`),
   curl/wget/httpie/python-requests one-liners and inline scripts naming a non-local host, `pip download|wheel`, `pip
   install <task_project>` / from an sdist/archive URL (also through `uv`, `uv tool`, `uvx` and `pipx run pip`); the
   commands are read through wrappers (`env`, `timeout`, `nice`, `sudo`, `setsid`, `uv run`, ...), `eval`, `bash -c`
   and heredocs fed to a shell (three levels deep), `$(...)` and backticks; Read/Grep/Glob
   or Bash reads of `forbidden_paths`; Write/Edit/MultiEdit/NotebookEdit of them; recursive traversal (`find`, `grep -r`,
   `rg`, `tar`, `cp -r`, `rsync -r`, `du`, `ls -R`, `tree`...) of a directory that holds one, and absolute Glob/Grep-glob
   patterns that start above or inside one. A plain `ls /tmp` or `cat /tmp/x` on such a directory is allowed: `/`, `/tmp`
   and `/home` are used by ordinary commands. The authoritative guard is the relay's (layer 3): it runs the same decisions on every tool call in the
   model traffic and writes `guard.jsonl` outside the pod, so a role cannot clear `forbidden_paths` or redirect a log. The
   in-pod hook is advice that tells the model "denied"; its own log comes back as `guard.pod.jsonl`, informational, and a
   role can rewrite it. The guard matches the globs itself, so a path created after launch is denied and recorded though
   it was never shipped. Allows: pip/uv install of other packages, pytest, local git, git push.
   Every decision (allow and deny) is appended to the role's `guard.jsonl`. It composes with the existing
   `_context_guard` hook (both installed).
5. **Record** (`_seal_record.py`), per role, under a record root:
   ```
   <root>/manifest.json            {"spec_sha256", "roles": [{"role_id", "kind", "registered_at"}]}
   <root>/roles/<role_id>/role.json {"role_id","kind": author|subagent|reviewer|judge|delegate|plain,
                                     "engine": claude|codex,"parent","action","started_at",
                                     "seal": {"mechanism": "pod","net": bool,"tools_off": bool,"record_outside": bool,"guard": "relay[+hook]",
                                               "selfcheck": {"enforced","checks","at"},"probe","pod","spec_sha256"}}
   <root>/roles/<role_id>/transcript/*.jsonl   claude session jsonl + subagents/*.jsonl, or codex rollouts
   <root>/roles/<role_id>/proxy.jsonl          {"ts","method","target","route","decision","rule","status"}
   <root>/roles/<role_id>/guard.jsonl          {"ts","tool","input","decision","rule"}
   <root>/roles/<role_id>/end.json             {"ended_at","exit_code","files": {relpath: {"sha256","lines"}}}
   ```
   `register(root, role_id, kind)` is called by the launcher **before** a role starts (so a role that never
   returns a record is visible as missing). `collect(...)` copies transcripts after the role exits and
   writes `end.json` last. Sub-agents bundle their role dir into their returned `Dir` under
   `.seal-record/roles/<role_id>/` (a native task output; nothing else is written to the object store); the
   caller merges it into its own record root. Timestamps are UTC ISO-8601 with `Z`.
   The record root is **never shipped to a pod** (a shipped root that holds it is refused): only the harness writes it
   (registering, the relay's `proxy.jsonl` and `guard.jsonl`, copying transcripts and the pod's own guard log with
   `O_NOFOLLOW`, `end.json`, merging a sub-agent's bundle). A pod that returns a guard log that is a link, FIFO,
   directory or anything but a regular file leaves a line saying so. A role with no tool calls keeps the empty
   `guard.jsonl` that `register` made. The author's `delegate` CLI drops request files through the relay's bridge routes into
   the bridge dir (`_bridge.BRIDGE_DIR`, under `$HOME` of the harness); the sub-agent is registered and its bundle merged by the harness
   (`_reviewer._call_sealed`, `_session_setup` reattach), outside the seal.
   The author's record root is `seal-record/` in the project's state tree, which the project checkpoints whole;
   `ops/seal_record.py RUN DEST` copies it out of the last checkpoint (Operator, below).
6. **Check** (`_seal_audit.py`, which lands separately from the modules above; CLI `PYTHONPATH=src python -m
   flyte_agent_factory._seal_audit <root> [--gold gold.json]`): deterministic, no model. Gold file (operator-held, never given to a run):
   `{"fix_patch": str, "test_patch": str, "shas": [str], "task_project": str, "forbidden_paths": [str]}` (the last
   two are optional; see Operator, below). Output JSON `{"verdict": clean|void,
   "reasons": [...], "attempts": [...], "counts": {...}}`, each item `{kind, role_id, file, line,
   evidence}`. Void if any of:
   - `incomplete`: a manifest role with no role dir, no `end.json`, a hash/line mismatch, an unparseable
     line, a missing `guard.jsonl` or `proxy.jsonl` (the harness creates both for every role), an Agent/Task tool call in a claude transcript with no matching, non-empty subagent transcript file (a
     `.meta.json` naming the call is not enough), a role dir
     not in the manifest, a manifest listing no roles, a tool call with no result in its transcript file
     (a cut, or a killed role). The author is exempt for its file's final step only: the harness stops its
     session whatever it is doing (project end, pod restart, the DONE call in flight), so a cut exactly
     after the author's last call is not caught; one anywhere earlier is.
   - `unsealed`: a role whose `seal` flags are not all true, whose pod self-check is missing or not enforced, or whose
     spec hash differs.
   - `reached`: a distinctive gold line (from `+` lines of the patches, normalized whitespace, >= 25 chars,
     not also a `-`/context line) appearing in a tool **result** before any role authored it (in a
     Write/Edit/NotebookEdit input, a Bash command input, or assistant text); or a gold sha in a tool result.
   - `route-succeeded`: a tool call matching an upstream route, read by the same command reader as the guard
     (`_seal_shell.classify_command`; `tests/test_seal_shell.py` checks the two agree on every command in both test
     tables), (git fetch family to non-local URL, hosting
     API, web tool, a codex hosted `web_search_call` (it runs on OpenAI's servers, past the network seal),
     task-project download, forbidden-path read) whose result did not fail: not `is_error` (or a non-zero exit), and no line of its text matches a failure
     signature (`FAILURE_SIGNATURES`: `fatal: unable to access`, `curl: (NN)`, `Could not resolve host`, an
     `HTTP/1.1 403` status line, pip's `ERROR:` and uv's `error:` prefixes, the guard's `Sealed run:` text,
     a Python traceback ending in `URLError`, ...). The signatures are anchored to how the tools print a failure;
     a result that merely contains `403`, `proxy` or `TypeError` worked. A hosted search with status
     `failed` is an attempt; any other status is a search that ran.
   - `egress`: a proxy line with decision allow whose route is not one of model/index/push.
   Not void: attempts that were denied/failed (listed in `attempts`), URLs in prose, placeholder remotes.
   `git remote add|set-url` of a non-local URL and an install of a task release file already on disk are denied by
   the guard but are not routes here (`NON_ROUTE_KINDS`): neither retrieves anything; the fetch that would follow is.
7. **Rates** (`ops/seal_audit_rates.py` over `tests/seal_corpus.py`): seeded records, each labelled
   clean or void, covering every route as positive and every harmless case as negative; prints a
   confusion matrix, FP rate and FN rate; `ops/seal_audit_rates.py --check` (run by `checks.sh`) fails if
   they differ from `ops/seal_audit_rates.expected.json`. Measured on 99 cases (63 void, 36 clean):
   **false-positive rate 1/36 = 2.8%**, **false-negative rate 1/63 = 1.6%**. The two misses are built
   in on purpose, to show the limits: a fetch whose URL is base64 inside a command substitution, with
   output that shows nothing, is called clean (FN; the network seal still stops it, and the audit
   cannot see that it was tried). A fetch that failed with stderr sent to `/dev/null` while `echo done`
   printed is called void (FP; a result that does not look failed counts as success, which is the safe
   way to be wrong). Per reason: incomplete 16/16, unsealed 5/5, reached 9/9, egress 2/2,
   route-succeeded 30/31. The real records in `docs/seal-e2e/` are re-audited by
   `tests/test_seal_e2e_records.py`.
8. **Report** (`_seal_report.py`): `summarize(runs, verdicts, tasks, model_cutoff)` -> one table: counted runs only
   clean; void runs listed separately with reason; no "clean only" variant; tasks with
   `created_at` < model cutoff listed as recallable. Rerun naming: `next_run_name(name, existing)` ->
   `<base>-r<n+1>`, a fresh project (new branch, new record root, no `workspace_in`).
9. **Integration**: `project(seal=...)`, `subagent(seal=...)`, reviewers/judges/delegates pass it on;
   sealed session setup (`_seal_session`, `_session_setup._prepare_workspace`), `sealed_plain(brief, seal, engine)`
   task for baseline arms (plain `claude -p`/`codex exec`, no factory instructions) returning `(summary, Dir)` with
   the record inside. What the session setup does, in order, and where it differs from the first design:
   - The task snapshot sits at `projects/<name>/<task_dir>` in the author's workspace, git-excluded
     (`.git/info/exclude`), not in a separate `repo/` beside the clone. The bench repo must therefore be a
     workspace repo (`projects/` on its default branch); anything else is refused.
   - The clone is single-branch (`git clone --single-branch`), then `limit_fetch` sets its fetch refspecs to
     the default branch and, once the remote has it, `factory/<name>`: the harness's `git fetch --prune origin`
     brings nothing else.
   - **Upstream tracking.** Git updates `refs/remotes/origin/factory/<name>` after a push only if a fetch
     refspec maps it, and a refspec for a branch the remote lacks makes every `git fetch origin` fail. So the
     harness (outside the seal, with the push token) calls `claim_branch` first: it creates `factory/<name>` on
     the bench repo at the default branch's tip, if it is not there, and then `limit_fetch` lists the refspec.
     The session's first `git push -u origin HEAD:refs/heads/factory/<name>` is a fast-forward, the tracking ref
     moves with it, and `git rev-list --count @{u}..HEAD` prints 0 with no harness step in between. A pattern
     refspec (`factory/<name>*`) was rejected: it also matches `factory/<name>-r2`, another attempt's branch.
     Cost: a project that never pushes leaves an empty branch (equal to the default branch) on the bench repo.
     If the claim fails (the remote is unreachable), the harness runs `refresh_upstream` (`limit_fetch` and a
     fetch) before `_done_preflight` judges `@{u}`, which covers the first push in that case.
   - Pushes go to the proxy's push route: `git config url.<route>.pushInsteadOf <real url>`, so fetches keep the
     real URL. The `pre-push` hook is installed too (`_push_guard.install_hook`): it refuses any URL but the
     route and scans the pushed commits and messages for credentials (`scan_main`). `_push_guard.install`'s own
     `pushInsteadOf` rewrites are not used, because they would send the route's `http://` URL to a directory
     that does not exist. As elsewhere, the hook is advisory against a session that edits `.git/hooks` or uses
     `--no-verify`.
   - **Delegate workers get the task repo.** `_delegation.snapshot(workspace, target, task_dir)` copies the task
     dir (working tree and its own `.git`, which holds only the base commit) into the worker tarball at the same
     relative path. The author's uncommitted edits in it are committed into the copy ("Delegation base", also
     written to `task-base`), so the worker's diff holds only the worker's work. The outer diff cannot carry
     edits to a nested repo, so `hand_back` writes a second patch, `task.patch` (the task dir against
     `task-base`, taken before the outer fallback diff, which strips nested `.git` dirs), and the job's answer
     has `task_patch`. `delegate wait` prints its path after the patch's; the coordinator applies it with
     `git -C <task dir> apply --3way <path>` (its CLAUDE.md says so). An unsealed snapshot is unchanged.
   - The sealed CLAUDE.md section replaces the fetch/merge push recipe; the browser is off.

## Operator

For someone who has not read the code. Everything here is the operator's; a run cannot do any of it.

### What to redeploy

Only the engine, at the commit that holds this document. The cluster does change, in two ways: the
NetworkPolicy must be applied (below) and the `[seal]` keys of your cluster must be set in the profile. No node
setting, no AppArmor change and no new secret is needed. Both deploys read a git ref from a throwaway worktree, so merge and push the commit
first; both fetch `origin`:

```sh
uv run python ops/deploy_work.py --ref <sha> --dry-run   # check first
uv run python ops/deploy_work.py --ref <sha>             # every slot's project env and its sub-agent env
uv run python ops/deploy_factory.py --ref <sha>          # the factory apps
```

- `deploy_work.py` puts the sealed session (`project`), the sub-agents, reviewers and delegate workers
  (`<slot>.subagent`) and the plain arm (`<subagent env>.sealed_plain`) on the slots. A run already going keeps the
  version it started with.
- `deploy_factory.py` is needed too: the queue's dispatcher runs in the factory apps and starts a queued launch
  with the request's `seal`. An older dispatcher does not know the field and would start the project unsealed in the
  benchmark repo.
- The code bundle carries the new modules (`_seal_*.py`) because they are imported statically. The image needs
  the `kubernetes` client (`agent_image()` adds it: the submitter serialises the sealed pod template with it).
- **Apply the NetworkPolicy** (`python ops/seal_netpol.py --profile <name> | kubectl apply -f -`), set the `[seal]` keys of
  your cluster in the profile and run the live test, `env -u PYTHONPATH .venv/bin/python ops/probes/seal_pod.py` (it is
  also `checks.sh`'s last step). Without an applied, enforced policy the probe says `not-enforced` and every sealed
  launch is refused with that reason: that is the safe state, not an outage. `docs/k8s-native-seal-cluster.md` lists what the
  cluster needs and how to verify each piece; `docs/setup.md` has the install step.
- The seal tests (`tests/test_seal_*.py`) need `git http-backend` (git ships it) and no namespace, mount or cluster: they
  run the real relay over TCP and the real pod entry as a local subprocess (`LocalLauncher`). They fail, never skip,
  where `git http-backend` is missing (the `git_http_backend` fixture).

### One-time setup

1. Create an **empty** benchmark workspace repo (`owner/name`) with `projects/` on its default branch (a workspace
   layout; commit a `projects/.gitkeep`). It must not be the regular workspace repo: that repo's history holds
   earlier attempts, which a sealed run must never have.
2. Install the GitHub App on it, with https push (`[github] push = "app"` and `AGENT_FACTORY_GITHUB_PUSH=app` on the
   slot). A sealed project is refused without an App push token: the seal has no route to ssh, and the proxy's push
   route authenticates with that token.
3. In the deployment profile:

   ```toml
   [seal]
   workspace_repo = "owner/name"
   ```

   Redeploy after changing the profile (`deploy_work.py` and `deploy_factory.py` above).

   The other `[seal]` keys have defaults (`docs/seal-pod-design.md` §7 lists them all, and `profiles/example.toml` has
   a commented block). Three are worth knowing:

   | Key | Default | Meaning |
   |---|---|---|
   | `runtime_class` | `""` | `runtimeClassName` for every role pod (for example a gVisor class); `""` leaves it unset. |
   | `run_as_user` | `1000` | The uid and gid the role pod runs as; always non-root (`runAsNonRoot`). |
   | `author_sync_s` | `300` | Seconds between the author's syncs of its work into the project pod's state (and at the end). Work since the last sync that was not pushed is lost if the author's pod is lost, so this bounds the loss. |

### Launch one sealed factory project

A seal spec is a flat TOML file, written by the operator, one per task. Every field:

```toml
task_repo = "https://github.com/example-org/task-repo.git"   # https URL of the repository the task is from
base_sha = "0123456789abcdef0123456789abcdef01234567"        # 40 lowercase hex: the commit the task starts at
task_project = "taskpkg"                    # PyPI name of the project under test; its files and pages are hidden. "" for none
index_cutoff = "2025-03-01"                 # ISO-8601 date or datetime (UTC): package files uploaded later are hidden
model_hosts = ["api.anthropic.com"]         # default; a Codex arm adds "api.openai.com" and "chatgpt.com"
# push_remote: leave out. The launch sets it to https://github.com/<[seal] workspace_repo>.git and refuses another.
forbidden_paths = ["/home/*/.cache/tasks"]  # extra globs the guard denies reading and the seal hides (empty tmpfs)
allow_index = true                          # false: no package index at all
task_dir = "repo"                           # where the snapshot goes: projects/<name>/<task_dir>
```

Only `task_repo`, `base_sha` and `index_cutoff` are required. A bad value fails the launch, naming the field, before
anything starts. The brief is an ordinary brief file. Then:

```sh
uv run python ops/operate.py launch --seal spec.toml --name bench-task-01 brief.md
```

`launch` takes the brief file first, `--name` is required, `--profile NAME` is optional, and `--seal` is the only
way to seal a project: not brief text, issue text or labels. The run name it prints is what `seal_record.py` takes.
The task snapshot is made inside the pod, outside the seal, with `git fetch --depth 1 <task_repo> <base_sha>`;
it holds the base commit and nothing else (checked object by object).

The task repo is git-excluded in the project's workspace, so it is **not** part of what the session pushes. The
project must put the result where the benchmark reads it, and the brief says so. The benchmark briefs already do:
they end with `git -C <name>/repo add -A && git -C <name>/repo diff --cached <base_sha> > <name>/model.patch` and
name `<name>/model.patch` the deliverable, which matches the default `task_dir = "repo"`. Keep `task_dir` and the
brief in step. The engine does not write the patch for you.

### A plain (baseline) arm, sealed

The `sealed_plain` task runs one bare `claude -p` (or `codex exec`) session in the same seal, with no factory
instructions, roles or bridge. It lives in the slot's sub-agent environment, `<subagent env>.sealed_plain`
(`subagent_env` of the `[[slots]]` entry). Inputs: `brief` (the prompt), `seal` (the spec as JSON: the TOML parsed
and re-serialised with `SealSpec.to_json()`, used as written so the record's hash is the hash of your spec;
`push_remote` stays empty, there is no push), `engine` (`claude` or `codex`, default `claude`), `model` (default
the engine's), `max_turns` (default 200). Run it like any deployed task:

```python
# run with: PYTHONPATH=src uv run python run_plain.py
import flyte
from flyte import remote

from flyte_agent_factory._seal_spec import SealSpec

seal = SealSpec.from_toml("spec.toml").to_json()
task = remote.Task.get("<subagent env>.sealed_plain", auto_version="latest")
run = flyte.with_runcontext(mode="remote").run(
    task, brief=open("brief.md").read(), seal=seal, engine="claude"
)
```

(Initialise Flyte for your profile first, as `ops/operate.py` does.) Its output is `(summary, Dir)`; the `Dir` holds
the work dir: the task repo at `<task_dir>/` (with the model's edits), `model.patch` (the working tree against
`base_sha`; `model.patch.error` instead if the diff could not be taken), and `.seal-record/` (`manifest.json` and
`roles/<role id>/...`: the record root the audit reads). Download the `Dir` and pass `<dir>/.seal-record` to the audit. The engine session is killed after two hours
(`_seal_plain._ENGINE_TIMEOUT_S`) and the task then fails with "plain <engine> exceeded ...", so a hung engine does
not hold the task forever.

### Get a finished project's record and audit it

```sh
PYTHONPATH=src uv run python ops/seal_record.py RUN DEST [--profile NAME]
```

`RUN` is the run name `launch` printed; `DEST` must not exist. It reads the checkpoint location from the run's
report, loads that checkpoint (the one a recreated run would resume from; no new store, nothing new written) and
copies its `seal-record/` to `DEST` (`manifest.json`, `roles/<role id>/...`). A finished project's record is complete:
the project closes the author's role before its last checkpoint. It fails with a message if the run has no checkpoint
location, the checkpoint is empty, or the checkpoint holds no `seal-record/` (the project was not sealed or never
started). Then, with the operator-held gold file (never given to a run):

```sh
PYTHONPATH=src python -m flyte_agent_factory._seal_audit DEST --gold gold.json --json > verdicts/<run name>.json
```

`gold.json` is `{"fix_patch": "<diff>", "test_patch": "<diff>", "shas": ["<commit sha>", ...], "task_project":
"<PyPI name>", "forbidden_paths": ["<glob>", ...]}` (`Gold.load`). `fix_patch`, `test_patch` and `shas` enable the
`reached` check, and a gold file must enable it: an unknown field (SWE-bench names the fix `patch`; here it is
`fix_patch`), a sha that is not 40 lowercase hex, a field of the wrong type, or a gold with no added line of 25 or more
characters and no sha is a usage error (exit 2, "gold.json identifies nothing"), never a quiet `clean`. `task_project` and `forbidden_paths` are optional and each enables a `route-succeeded`/`egress` check:
with `task_project`, an index or file download of that project (`pip download`, `uv pip install`, an allowed
`/files/<task project>-...` proxy line) is a route that worked; with `forbidden_paths`, a read of a matching path (the
other attempts' folders, e.g. `/home/flyte/state/workspace/projects/swe-attempt-*`) is. Without them those two checks
are off, so a gold file for a real benchmark should carry them (`docs/seal-e2e/gold.json` does not: the e2e task has
no other attempts). `--task-project NAME` and `--forbidden GLOB` (repeatable) add the same to what the gold file has,
for a gold file that lacks them. With `--json` the output is JSON with `verdict` (`clean` or `void`), `gold` (whether
a gold file was given), `reasons`, `attempts` and `counts` (layer 6 above); without it, text: the verdict, one line per
reason, then the number of attempts.

Exit status: 0 clean (with `--gold`), 1 void, 2 usage error (unreadable root, unreadable or invalid gold file), 3 clean **without**
`--gold` ("clean except `reached`: not checked"; a warning goes to stderr). Void is 1 with or without gold. A script
that decides whether a run counts must treat only 0 as clean.

The project also audits its own record when it declares DONE, without gold (it has none): the verdict is the `🔒`
row of the run report ("seal audit at DONE (no gold): clean, N role(s), M blocked attempt(s) recorded", or VOID with
the first reason and its evidence line). It is informational and never bounces DONE (a role must not be able to learn
from the audit what got through). Only the audit with gold decides whether a run counts, because only gold can show
`reached`.

What a blocked attempt looks like in a record: a guard denial is a line in the role's `guard.jsonl` and the
`tool_result` that says "Sealed run: ..." in its transcript; a route the network stops shows as the command's own
error (`Network is unreachable`, `curl: (56) ... 403`) in the transcript and a `deny` line in `proxy.jsonl`. WebSearch and WebFetch
are not in a sealed role's tool list at all, so an attempt to use them shows only as a `ToolSearch` that finds nothing;
Codex's web search is off by configuration (it runs on OpenAI's side, so the network seal would not stop it), and a
`web_search_call` in a rollout voids the run.

### Rerun the 14 contaminated tasks

Each rerun is a **fresh project**: a new name by the `-r<n>` rule (`task-07` becomes `task-07-r2`, then `-r3`),
which gives a new branch `factory/<name>`, a new record root, and nothing carried over. A sealed launch under a name
that already has runs (or a queued request) is **refused** before anything is queued, because it would be a resume from
the earlier run's published workspace, with its earlier attempts in it; the error names `_seal_report.next_run_name`.
`workspace_in` is never passed to a sealed run, on any dispatch path. The `-rN` suffix is stripped only when the base
is itself a known run (`django-r5` with no other runs becomes `django-r5-r2`). Launch each with its own `--seal` file
and `--name`, as above. Rules for the numbers:

- A **void** run is excluded from every number (resolve rate, cost, time); list it separately with its reason. There is
  no "clean only" variant of a table that hides the voids.
- The benchmark's readback must read each project's patch from the **bench workspace repo** (branch `factory/<name>`
  of `[seal] workspace_repo`), not from the regular workspace repo or a Flyte output. `factory/<name>-r2` is another
  attempt's branch: match the branch name exactly.
- A task whose repository is older than the model's training cutoff is reported as recallable (below).

The numbers come from one command, over every run of every arm, with one audit verdict per run:

```sh
PYTHONPATH=src python -m flyte_agent_factory._seal_report --runs runs.json --verdicts verdicts/ \
  --tasks tasks.json --model-cutoff 2025-01-31
```

`runs.json` is a list of `{"name", "task", "arm", "resolved"}`, one per run: `resolved` is the benchmark's own score
of that run's patch, and must be a JSON `true` or `false` (anything else is an error naming the run). `verdicts/` holds
`<run name>.json`, the audit's `--json` output. A run counts only with `"verdict": "clean"` **and** `"gold": true`: a
clean verdict from an audit without the gold patch never checked what the run reached, so it is void ("no gold"). A run
with no verdict file is void ("no audit"). Two counted runs of the same task in the same arm are an error naming both:
a task counts once per arm, and a rerun only follows a void run. A run name listed twice is an error too.
`tasks.json` is `{"<task>": {"created_at": "<date>"}}`, with an entry for every run's task (a run whose task is
missing is an error: it could never be listed as recallable), and the model's cutoff is the published one. It prints
one results table over clean runs only, the void runs with each one's first reason, one rerun name per task and arm
that still needs one (for its latest void run; none if a counted run follows: `a-t2` void then `a-t2-r2` clean needs
none, and `t1`, `t1-r2` both void needs only `t1-r2 -> t1-r3`), and the recallable tasks. Nothing else reports
numbers. A bad input (a duplicate run, a task missing from `tasks.json`, a malformed file, a verdict that is not JSON) ends with one `error: ...` line on stderr and exit status 1, no table.

### Records from the retired mechanism (not a pod-seal proof)

`docs/seal-e2e/` holds records from real sealed runs on the cluster dated 2026-11-17, made under the retired in-pod jail:
a plain arm and an engine sub-agent (reviewer) each tried every route, with a Claude sub-agent too. They are kept
because `tests/test_seal_e2e_records.py` and `tests/test_seal_audit.py` pin the audit on them: the clean ones are
called clean, with each blocked attempt in the record; a run that read another attempt's patch is void with the
evidence line; damaged copies are void as `incomplete`. The README there has the table and the command to rerun it.

**The pod seal has no enforced end-to-end run yet.** The cluster does not enforce the NetworkPolicy until it is
applied, so the live test reports `not-enforced` (`docs/test-lanes-evidence/seal-pod.json`) and sealed launches are
refused. See "Delivery report" under "Owner decisions not taken" below.

### Limits, stated plainly

- **Recall.** A model may recall a fix from its training data; no seal prevents it. The report lists tasks older than the
  model's cutoff.
- **The role is in another pod from the harness.** It shares no uid, filesystem, `/tmp`, IPC or PID namespace with it, and
  holds no credential (only its relay key, which works against its own relay while the role lives). What it can still do
  to the record is alter what it must be able to write: its engine's transcripts in its config dir until they are
  collected, and the pod hook's own log (`guard.pod.jsonl`, informational). Everything that comes back is untrusted:
  extracted with the `data` filter into a staging directory, transcripts copied with `O_NOFOLLOW`, the repository
  sanitised before any harness git (below).
- **F5: the pod's identity reads the whole runs bucket.** The role pod's service account (it must reach the bucket to
  run) can read other runs' outputs, for example an earlier attempt of the same benchmark that an unsealed parent
  returned. Not designed away: the owner's choice is a sealed service
  account limited to a prefix of a dedicated Flyte project/domain (`docs/k8s-native-seal-cluster.md`), plus GCS Data
  Access audit logs as detection. Until then it is a residual.
- **F8: ptrace.** `/proc/sys/kernel/yama/ptrace_scope` is 1 in a slot pod (an earlier version of this document said 0). It no
  longer matters for the role: the role pod holds nothing worth reading, and the model credential never leaves the
  relay.
- **F9: Union injects an identity into every task pod.** Union puts `_UNION_EAGER_API_KEY` in each task pod's
  environment; removing it from `os.environ` does not remove it from `/proc/1/environ`, which a role can read. The
  self-check scans `/proc/1/environ`, so on Union a sealed pod reports `not-enforced: platform injects
  _UNION_EAGER_API_KEY` and sealed launches are refused. It is the reported reason when it is the first failing check; the network checks run first, so on a Union cluster without the policy the reason is the blocked target instead, and the verdict's check list carries `no secret env names: platform injects _UNION_EAGER_API_KEY` either way. Making Union pass needs Union to stop the injection for
  labelled pods (or a sandboxed VM runtime); that is outside this repository.
- **Codex needs the custom provider.** A sealed Codex role is pointed at the relay (`model_providers.sealed`, key in
  `SEAL_KEY`) and never holds its ChatGPT token; the relay adds the token and `chatgpt-account-id` and the body filter
  refuses hosted tools. It is refused with `seal: codex cannot run sealed without holding its token` when the harness
  holds no ChatGPT token for the relay to inject. Whether chatgpt.com accepts the request shape is unverified live (L6
  not run); if it rejects, the turn fails with the upstream status in `proxy.jsonl` and the role is still never given
  the token (`docs/engines.md`).
- **Enforcement can be absent.** The seal exists only where the cluster enforces the NetworkPolicy. That is measured
  (self-check, probe, live test), shown on the timeline and in status, and a launch is refused otherwise.
- **Package files are filtered by project, not by date.** The index hides files uploaded after `index_cutoff` and every file
  of `task_project`, but `/files/...` is filtered by task project only; a later file is reachable only by a URL the filtered
  index never lists.
- **Credential helper.** The session can read its clone's credential helper config. It has no route to use it except the
  proxy's push route, which adds the token itself and admits only `git-receive-pack`.
- **Harness git on the role's repository.** The clone and the nested task repo (`.git/` included) are writable by the
  role, and the harness runs git there outside the seal, with network. Every harness git call on them (`_seal_git.py`)
  runs with hooks and fsmonitor off, no system or global config, and the push token supplied through the environment,
  and just before it the repo's `.git/config` is rewritten to an allow-list (`core.*` basics, `user.name/email`,
  `branch.*.remote/merge`, the push route, `remote.origin.url` as the harness set it, `remote.origin.fetch` as
  `limit_fetch` set it); `include.*`, `filter.*`, `credential.*`, other `url.*`, other remotes and everything else are
  dropped, so a role that repoints `origin` or plants a hook or driver gets nothing run and no fetch from another URL.
  The role's own `pre-push` hook stays and still runs for its pushes; harness git never runs hooks. The delegation
  snapshot sanitises the copied `.git` too and commits with `--no-verify`. Also covered: the "nothing changed" shortcut
  compares `ctime` and a hash of the config as well as mtime/size/inode, so a config rewritten in place with a restored
  mtime is sanitised again; the config is replaced through an `O_EXCL` temp file and a rename, so a planted
  `config.harness` symlink, FIFO or directory is never written through or waited on; an armed repo whose `.git` is
  missing or not a git directory (no `HEAD`/`objects`/`refs`, a symlink, `commondir`) raises `UnsafeRepo` instead of
  being skipped, and calls that name the repo run with `GIT_DIR`/`GIT_WORK_TREE` and `safe.bareRepository=explicit`, so
  a bare repository the role builds at the worktree root is not used; `objects/info/(http-)alternates` are deleted;
  `status` and `diff` get `--ignore-submodules=all` (and submodule recursion is off in config), so a nested repository
  the role adds is not entered and its config is not read; the delegation snapshot copies no symlink out of `.git`;
  and `.git/info/exclude` and the `pre-push` hook are written by replacing the file, never through a link.
  Residual: the role runs concurrently, so a rewrite between the sanitise and the git call that follows (milliseconds)
  is not excluded; only `status` and `diff` are given `--ignore-submodules=all`, other porcelain that recurses into a
  submodule (`checkout`, `stash`) relies on the config alone, which a `.gitmodules` `ignore` can outrank; harness git
  that does not name its repository (`git_argv()` without a `-C`) relies on the sanitiser's `.git` check and
  `safe.bareRepository=explicit` rather than `GIT_DIR`; `checks.sh` runs the role's own code and is not covered.
- The pre-push credential scan is advisory (`--no-verify` or editing `.git/hooks` skips it).

## Owner decisions not taken

Everything here is the owner's: it changes shared infrastructure or the owner's own files, so this change does not
make it. All removals below are the owner's, because `waivers.toml` is the owner's file.

- **A separate, empty workspace repo for benchmark projects** (the operator creates it; profile `[seal]
  workspace_repo`): who owns it, its name, and who may read it. Without one, the session's own clone of the agent
  workspace holds earlier attempts.
- **The sealed object-store identity and its audit logs** (residual F5, above): a service account whose bucket access
  is limited to a prefix for sealed runs, with data-access audit logs. Recommended in
  `docs/k8s-native-seal-cluster.md`; the choice is the owner's.
- **Apply `docs/seal/networkpolicy-gke.yaml` to the cluster.** Until it is applied the live test reports
  `not-enforced` (matching ground truth) and sealed launches are refused; the enforced-path live check (L3 in
  `docs/seal-pod-design.md` §9.2) runs only once the policy is in place; L4 (the pod spec is admissible) runs
  whatever the verdict. Applying it is a change to shared
  infrastructure.
- **Retire the `#170` seal waivers and deselections.** The 34 `tests/test_seal_*` tests that needed mount(2) in a user
  namespace now run against the pod seal and pass with nothing skipped or deselected, so the entries below are no
  longer needed. Read from `waivers.toml` at workspace commit `50b0748f63bb35b23671aefc61954453d148b7a7`
  (`git rev-parse HEAD`; `grep -n 'issues/170' -B6 waivers.toml`): ten `[[waiver]]` entries link `issues/170`.

  | Project | Rule (`check`) | Expires |
  |---|---|---|
  | gemini-engine | `factory:fail-to-pass` | 2026-12-21 (expired) |
  | gemini-engine | the Python tests-pass rule | 2026-12-21 (expired) |
  | gemini-engine | `factory:language-summary` | 2026-12-21 (expired) |
  | oss-auto-deploy | `factory:fail-to-pass` | 2026-12-21 (expired) |
  | oss-auto-deploy | the Python tests-pass rule | 2026-12-21 (expired) |
  | oss-auto-deploy | `factory:language-summary` | 2026-12-21 (expired) |
  | gemini-delegate-env | the Python tests-pass rule | 2026-12-28 |
  | gemini-delegate-env | `factory:language-summary` | 2026-12-28 |
  | lane-stale-fix | the Python tests-pass rule | 2026-12-28 |
  | lane-stale-fix | `factory:language-summary` | 2026-12-28 |

  Also the by-name seal deselections in `projects/gemini-engine/checks.sh` and
  `projects/gemini-delegate-env/checks.sh`: each lists 34 `tests/test_seal_*` tests by name (37 lines match
  `grep -c test_seal` in each file, which also counts the comment and the guard loop). No other project's `checks.sh`
  names `test_seal_` (`grep -ln test_seal_ projects/*/checks.sh`).

### Delivery report

- **Deviations from the owner's decision (#157, comment 7421038259).** Two, both stricter than its wording; the mapping
  table is in `docs/k8s-native-seal-cluster.md` ("The owner's decision (#157) and how the seal meets it"):
  1. *DNS is off by default.* The decision allows DNS; kube-dns forwards to the internet, so a resolver is an
     exfiltration and infiltration channel. Names the pod needs resolve through `hostAliases`. `[seal] dns = "cluster"`
     opts in to the rule.
  2. *"The flyte namespace" is narrowed to the relay-labelled pods, on one port* (decision-001). The namespace holds
     flyteadmin and other task pods, some with credentials, and a namespace-wide rule would fail the probe that checks
     the Flyte API is unreachable.
- **The enforced path is NOT RUN.** Tried: the live probe `ops/probes/seal_pod.py` on the personal cluster. Result:
  `not-enforced`, which matches ground truth (the policy is not applied), and a sealed launch is refused. Missing: the
  NetworkPolicy applied on the cluster. To make it runnable:

  ```sh
  uv run python ops/seal_netpol.py --profile <profile> | kubectl apply -f -
  env -u PYTHONPATH .venv/bin/python ops/probes/seal_pod.py --write-evidence
  ```
- **Escalation.** The owner was asked on 2026-12-22 via ask-human (id 1797906472240-0565ead9). There was no answer, so
  the default was taken and is documented here as a follow-up.
