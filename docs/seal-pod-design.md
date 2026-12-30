# DESIGN-RATIONALE: k8s-native-seal (agent-workspace#170)

Written by `shape`, 2026-12-14. Paths are relative to `projects/k8s-native-seal/src/flyte_agent_factory/` unless
they say otherwise. Inputs: BRIEF, DISCOVERY.md (its § refs below, e.g. §2.6, D3, are to `docs/seal-pod-discovery.md`
as it stood at commit `01fe40e1d`), ACCEPTANCE.md draft, docs/sealed-runs.md, the
coordinator's decisions 1-8 and decision-003 (the author also moves to a pod). No prototype stage: nothing here is a
UI; the only human-facing surface is one status line and one timeline row (§8).

## 0. The design in one paragraph

Every sealed role (author, subagent, reviewer, judge, delegate, plain) runs its engine in its **own pod** built by
one pure pod-spec function: deny-egress label, no Flyte secret, no service-account token, non-root, baseline-PSS,
default AppArmor, no DNS. The pod's **only network peer** is a per-role **relay** that runs in the unsealed pod that
launched it (the `subagent`/`sealed_plain` harness, or the `project` pod for the author). The relay is today's
`_seal_proxy` grown three ways: it listens on TCP behind a per-role key, it **injects the model credential** (the pod
holds only the key, as a placeholder token), and it carries a **session channel** over which the harness ships the
work in, spawns engine processes, pumps their stdio and collects the work back. A standard NetworkPolicy enforces
"only the relay, the bucket and the metadata server". Enforcement is detected by behaviour: a self-check at the start
of every role pod (before any engine runs) and a probe child action whose verdict is shown on the timeline and in
status. Not enforced => the launch is refused, never run unsealed. The in-pod mount jail (`_seal_net`) is
**retired**, with each of its test guarantees re-proved against the pod mechanism (§10).

## 1. Findings that change or sharpen the coordinator's decisions

Each is stated with evidence; the design below already follows the proposed alternative.

| # | Decision | Finding | What this design does |
|---|---|---|---|
| F1 | 6 (keep the legacy jail behind a mode key) | With decision-003 no role on our clusters uses the jail. Its 19 `test_seal_net` tests (and the jail halves of 15 others) need mount(2) in a user namespace, which no pod on this cluster allows (§2.1, §2.6). The only candidate host is gVisor, and runtime-probe evidence covers `unshare -Ur true` only, not the mount sequence `_seal_net` runs (`projects/runtime-probe/REPORT.md:18-21`); `gvisor-pool` is spot, 0->1, ~3.5 min cold, and its continued existence is not in any repo. Keeping the jail means keeping tests that can only pass on an unverified, owner-provisioned pool. | Retire `_seal_net.py` and the CONNECT/unix-socket half of `_seal_proxy`. No `mechanism` key. Each retired test is mapped to a replacement proving the same guarantee (§10). Nearest alternative if the coordinator overrules: keep the jail behind `[seal] mechanism = "jail"` and run its tests in a `runtimeClassName: gvisor` child-action lane, gated on first proving the exact `_seal_net` launch under runsc in one child action. |
| F2 | 5 (policy allows kube-dns 53) | `test_seal_net.py::test_direct_connect_and_dns_fail` asserts that DNS **fails** inside today's seal. kube-dns forwards to the internet, so DNS is an exfiltration and **infiltration** channel (TXT answers from any public zone). Allowing it would weaken a tested guarantee. A role pod needs names only for the bucket and the metadata server, which are fixed. | Pod spec uses `dnsPolicy: None` with a dead resolver (`127.0.0.1`) and `hostAliases` pinning `storage.googleapis.com`, `www.googleapis.com`, `oauth2.googleapis.com` -> `199.36.153.8` and `metadata.google.internal` -> `169.254.169.254` (profile-driven). The NetworkPolicy has **no** port-53 rule unless `[seal] dns = "cluster"`. Side benefit: the private `googleapis.com` DNS zone stops being a prerequisite for sealed pods. **Unverified**: that the Flyte runtime in a leaf pod resolves nothing else (live test L3 decides; fallback is `dns = "cluster"` with the residual documented). |
| F3 | 1 (role pod receives/returns work as Flyte `Dir`s) | The role pod's identity can read the **whole** runs bucket (`objects.get/list` on `flyte-agent-factory-flyte-runs`, §2.6). Anything shipped as a Flyte input/output (the work tree, a judge's inputs, another attempt's result, the role key) is readable by every other sealed pod. | The work, config dir and transcripts travel over the relay's session channel (in-cluster TCP), never the bucket. Flyte inputs carry only a one-time **claim** (useless once claimed) and the relay address. The relay key is handed out over the channel. |
| F4 | 1 (mount-based fs lock/readonly not needed) | True for the record, the transcripts' collection and anything the harness runs afterwards, because no harness code runs in the role pod after the role starts and everything returned is untrusted (§5). **Not** true for the guard: its config and the hook's code (the code bundle) sit in the pod and are writable by the role's uid, so a pod-sealed role could disable the guard, which the jail's read-only mount prevented (`test_seal_role.py::test_a_sealed_role_cannot_rewrite_its_guard_config...`). | The authoritative guard moves **into the relay**: every model request carries the conversation, so the relay runs `_seal_guard.decide()` on each new `tool_use` (Claude) / `function_call` (Codex) and writes `guard.jsonl` itself, outside the pod. The in-pod hook stays as a courtesy that tells the model "denied"; its log is kept as `guard.pod.jsonl`, informational. Strictly stronger than today: the record's guard log is no longer role-writable (a documented residual today), and Codex roles get a guard for the first time. |
| F5 | (new) residual | The bucket-wide identity also lets a sealed role read **other runs' outputs**, e.g. an earlier attempt of the same benchmark returned by an unsealed parent. Today's jail had no route to the bucket at all. The owner's decision accepted "bucket-only", maybe without this case in view. | Owner-reserved, not designed away here. Recommended: terraform provides a sealed GSA whose `objectUser` is IAM-conditioned to a dedicated Flyte project/domain prefix for sealed runs, plus GCS Data Access audit logs as detection. Listed in the cluster doc (§11) and in docs/sealed-runs.md residuals. The coordinator should put this to the owner. |
| F6 | 2 (Codex: investigate) | Measured here with codex-cli 0.163.0 against a local listener: `-c model_provider="sealed" -c 'model_providers.sealed={name="sealed",base_url="http://127.0.0.1:18556/v1",env_key="SEAL_KEY",wire_api="responses"}'` sends `POST /v1/responses` with `Authorization: Bearer <value of SEAL_KEY>` and no other credential. So the key-as-placeholder scheme works for Codex too. **Unverified**: that `https://chatgpt.com/backend-api/codex/responses` accepts the request once the relay swaps in the ChatGPT access token and adds `chatgpt-account-id` from `auth.json`. | Build it; live test L6 runs one real Codex turn. Sealed Codex is refused with `seal: codex cannot run sealed without holding its token` when the harness holds no ChatGPT token for the relay to inject. If chatgpt.com rejects the request (L6 not run), the turn fails with the upstream status in `proxy.jsonl`; the role is still never given the token. |
| F7 | 4 (probe cached per harness) | The per-pod self-check runs the same checks at every launch, so a per-harness probe adds a child action per sub-agent call for no extra assurance. | The probe runs in the `project` pod (sealed launch, then on TTL expiry) and in the live test; sub-agent harnesses rely on the self-check. Both write the same verdict shape. |
| F8 | (new) | `/proc/sys/kernel/yama/ptrace_scope` is **1** in this pod (docs/sealed-runs.md:477 says 0). Irrelevant to the pod design (the role pod holds nothing worth reading), but the doc line is stale. | Fix the doc line. |
| F9 | Union | Union injects `_UNION_EAGER_API_KEY` into every task pod (`_union_identity.py:54`). Popping it from `os.environ` does not remove it from `/proc/1/environ`, which the role can read. | The self-check scans `/proc/1/environ`; on Union a sealed pod therefore reports `not-enforced: platform injects _UNION_EAGER_API_KEY` and sealed launches are refused. It is the reported reason when it is the first failing check; the network checks run first, so on a Union cluster without the policy the reason is the blocked target instead, and the verdict's check list carries `no secret env names: platform injects _UNION_EAGER_API_KEY` either way. That is the detection the brief asks for; making Union pass needs Union to stop the injection for labelled pods (or Sandbox VM), which is out of our reach. |

## 2. Module boundaries

Rule of thumb for "where does a change go": pod **shape** -> `_seal_pod_spec`; cluster **policy** ->
`_seal_netpol`; anything a role pod can **send** us -> `_seal_relay`/`_seal_model`; harness<->pod **plumbing** ->
`_seal_channel`; code that runs **inside** the role pod -> `_seal_pod_entry` + `_seal_selfcheck`; **is it enforced**
-> `_seal_probe`; **one role's lifecycle and record** -> `_seal_role` (unchanged responsibility).

### New modules

| Module | Responsibility | Exists for | Key signatures |
|---|---|---|---|
| `_seal_pod_spec.py` | Pure: profile -> pod shape; lazy conversion to `flyte.PodTemplate` (as `_state_pod.StateVolumeTemplate` does). | M2, req 1 | `@dataclass(frozen) PodShape` (fields = §7 keys); `build_shape_from_profile(p: Profile) -> PodShape`; `build_role_pod_spec(shape) -> dict` (k8s JSON); `build_role_template(shape) -> flyte.PodTemplate`; `build_relay_template(shape) -> flyte.PodTemplate` (labels only); `admissible(spec: dict, shape: PodShape) -> list[str]` (PSS-baseline violations, used by tests; `build_role_template` raises `NotAdmissibleError` on any) |
| `_seal_netpol.py` | Pure renderer of the NetworkPolicy. | G5, decision 5 | `render(shape, namespace: str) -> dict`; `to_yaml(d) -> str` |
| `_seal_model.py` | Pure model-route policy: upstream per engine, auth injection, body filter, tool-call extraction for the guard. | G2, F4, F6 | `UPSTREAMS: dict[str, Upstream]`; `rewrite_headers(engine, headers, credential) -> list[tuple]`; `find_body_refusal(engine, body: bytes) -> str \| None` (reason); `extract_tool_calls(engine, body) -> list[tuple[id, name, input]]` |
| `_seal_relay.py` | The TCP relay: one per harness process, many keyed roles. Claim, key check, route dispatch, model forwarding (TLS upstream, streamed response), bridge routes, guard-from-traffic, `proxy.jsonl`/`guard.jsonl`. Reuses `SealProxy`'s index/files/push handlers by composition. | decision-001, G2-G4 | `class Relay: async start(host, port); register(role: RelayRole) -> Claim; unregister(role_id); async stop()`; `RelayRole(role_id, spec, kind, engine, log_dir, credential: Callable[[], Credential], push_auth, bridge_dir: Path \| None, on_session: Callable)`; `get_relay() -> Relay` (process singleton, started on first use, port from profile) |
| `_seal_channel.py` | The session channel: frame codec; harness side `PodHost` (ship, spawn, collect, heartbeat); `PodProcess`, an adapter with the subset of `asyncio.subprocess.Process` the engine drivers use. | decision-003, F3 | `encode(kind, sid, payload) -> bytes`; `async read_frame(r) -> Frame`; `class PodHost: async ship(roots: list[Path], skip, forbidden: list[str]); async spawn(argv, *, env, cwd, files: dict[str, bytes]) -> PodProcess; async collect(roots) -> Path (staging dir); async close()`; `class PodProcess: stdin, stdout, stderr, returncode, pid=None, async wait(), send_signal(sig), signal_group(sig)` |
| `_seal_pod_entry.py` | Runs inside the role pod (the role task's body): dial the relay, claim, self-check, receive the ship, serve spawns, heartbeats, serve collects, exit. Stdlib only. | decision 1, 4(b) | `async main(relay: str, claim: str) -> int`; exit codes `0`, `SEAL_NOT_ENFORCED = 86`, `RELAY_LOST = 87`, `CLAIM_REFUSED = 88` |
| `_seal_selfcheck.py` | Pure-ish checks shared by entry and probe. | decision 4 | `@dataclass Plan(blocked: list[HostPort], canary_port, dns_must_fail: str, expected_identity: str, secret_names: list[str], secret_sha256: list[str], storage: HostPort)`; `run(plan) -> Verdict`; `Verdict(enforced: bool, reason: str, checks: list[Check])` (JSON-able) |
| `_seal_probe.py` | Harness side of detection: positive controls, launching the probe child action, caching with TTL, timeline + report surfacing. | req 3, P1-P4 | `async get_verdict(*, timeline, force=False) -> Verdict`; `async require(timeline) -> Verdict` (raises `SealUnavailable` with the reason); `read_last_report() -> dict` (for the report) |
| `ops/probes/seal_pod.py` | The live test (§9.2). | T3, decision 8 | CLI; exits non-zero on any mismatch or if it cannot attach |
| `ops/seal_netpol.py` | Prints the rendered policy for a profile. | X2, C1 | `python ops/seal_netpol.py --profile P [--namespace flyte]` |

### Changed modules

| Module | Change |
|---|---|
| `_seal_role.py` | `sealed_role()` registers the role with the relay and launches the role pod (via an injected `Launcher`, §3) instead of building `argv_prefix`. `SealedRole` loses `argv_prefix`/`wrap`, gains `async spawn(what, argv, **kw) -> PodProcess`, `host: PodHost`. Availability = self-check verdict (+ the cached probe verdict when called from the project). `seal_flags()` returns the pod block (§6). `_collect`/`sync_guard_log`/`_finish` keep their role, reading from the collected staging dir. |
| `_seal_proxy.py` | Remove the CONNECT route and the unix-socket `start`; handlers become callable by `Relay` with a path prefix (`/k/<key>`), and file URLs are generated against the relay's base. Index/files/push policy unchanged. |
| `_seal_subagent.py`, `_seal_plain.py` | Attempts open pod roles; `result_dir` bundles from the collected tree. Signatures unchanged. |
| `_claude_worker.py`, `_subagent_run.py` (3 spawn sites: worker, plan follow-up, Codex), `_seal_plain.py` (2) | `_unprivileged.spawn(what, *jail.wrap(argv), ...)` -> `await jail.spawn(what, argv, ...)` when sealed. No token fd is passed to a sealed spawn. |
| `_stream_process.py`, `_codex_process.py` | Constructor gains `spawner: Callable[..., Awaitable[Process-like]] = _unprivileged.spawn`; `stop()` signals via `getattr(proc, "signal_group", None)` before falling back to `os.killpg`. Nothing else. |
| `_author.py` (2 sites), `_seal_session.py` | Sealed author = pod role with a long-lived `PodHost` (§4.2). |
| `_bridge.py` | CLIs get a transport seam: `_put_request(name, obj)`, `_read_answer_bytes(sub, name)`; file transport by default, relay transport when `AGENT_FACTORY_BRIDGE_RELAY` is set. Supervisor side untouched. |
| `_workspace_archive.py` | `extract(..., untrusted=True)` uses `filter="data"` (rejects links out of the tree, absolute and `..` members, device files); today's `filter="tar"` stays for trusted archives. |
| `agent.py` (`_seal_task.py`, re-exported by `agent`) | New `sealed_env` (`secrets=[]`, minimal `env_vars`, `pod_template=build_role_template(shape)`) and task `run_sealed_role_pod(relay: str, claim: str) -> int`; sealed calls of `subagent`/`sealed_plain`, and the sealed `project` launch, add `build_relay_template(shape)` via `.override(pod_template=...)`; `agent_image()` always adds `kubernetes>=31.0.0`. |
| `_profile_policy.py` | `[seal]` accepts the keys in §7. |
| `_timeline.py`, `_factory_status.py`, `_factory.py`, `ops/operate.py` | Report field `seal`; `report_seal_fields(data)`; one status line (§8). |
| `_seal_audit.py` | `SEAL_FLAGS` for `mechanism == "pod"`: `net`, `tools_off`, `record_outside`, `selfcheck_enforced`; `fs_readonly` only for legacy records. A pod role whose `selfcheck` is missing or not enforced is `unsealed` (void). |
| `pyproject.toml` | `kubernetes>=31.0.0` dependency (the operator submits the sealed `project` with a pod template). |

### Removed

`_seal_net.py` (whole), `_seal_proxy` CONNECT + unix socket, `_seal_role.PRIVATE_TMP`/`_expand_forbidden`'s
`--hide` use (the expansion moves to the ship filter), `tests/conftest.py::seal_namespaces`. Each removed test is
listed with its replacement in §10; the builder copies that table into the commit message.

## 3. Data flow: one sealed sub-agent call

1. Sealed project P calls `subagent(seal=spec, seal_role=id)` with `.override(pod_template=build_relay_template(shape))`; the
   harness pod H gets label `factory-seal-relay: "true"` and the Claude/Codex secrets, as today.
2. H: `check_call`, workspace prepared outside the seal (clone, `_seal_snapshot`, brief, settings), as today.
3. H: `SubagentSeal.open(engine, config_dir)` -> `sealed_role(...)`:
   a. `_seal_record.register` writes `role.json` (seal block filled at step 6).
   b. `get_relay().register(RelayRole(...))` returns `Claim(claim_token, relay_url="http://<H pod IP>:<port>")`.
      The relay opens `proxy.jsonl` and `guard.jsonl` in the record (H only; never shipped).
   c. `Launcher.launch(claim)` submits `run_sealed_role_pod(relay_url, claim_token)` on `sealed_env`
      (`interruptible` as the caller's, queue-bounded; production launcher = Flyte child action; test launcher =
      local subprocess with a scrubbed env, §9).
4. Role pod R starts; `_seal_pod_entry.main` (no engine yet, nothing of the role exists yet):
   a. dials `relay_url`, `POST /session` with the claim -> relay burns the claim, replies `200` and switches the
      connection to frames. A second claim of the same token gets `403` and the relay marks the role
      `claim-reused` (fail closed: the harness aborts the attempt).
   b. relay -> `HELLO{key, plan}`; R runs `_seal_selfcheck.run(plan)` -> `CHECK{verdict}`. Not enforced -> R exits
      86 and H raises `SealUnavailable(reason)`; the attempt is recorded as not run.
5. H: `PodHost.ship([work, config_dir], skip=REGENERABLE, forbidden=expanded forbidden_paths)` -> `SHIP` frames
   (tar). R extracts at the **same absolute paths** (they are under `$HOME`/`/tmp`, same uid, same image), so argv,
   env and cwd need no rewriting. The ship filter refuses to start if a shipped root lies inside a forbidden path,
   and drops every member under one.
6. H fills `role.json`'s seal block from the verdict.
7. Engine driver (unchanged logic) calls `role.spawn("a Claude Code sub-agent", argv, cwd=work, env=env)`:
   - `env` is filtered to `ENV_ALLOW` (§4.3) and gets `ANTHROPIC_BASE_URL=<relay_url>`,
     `CLAUDE_CODE_OAUTH_TOKEN=<key>`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, `DISABLE_AUTOUPDATER=1`,
     index/proxy URLs carrying `/k/<key>/`. Before sending, H refuses the spawn if any value contains a registered
     secret value (`_bridge` redaction sources) - belt and braces.
   - `SPAWN` frame -> R execs it in a new session; `STDOUT/STDERR/EXIT` frames back; `PodProcess` feeds them into
     `asyncio.StreamReader`s so `proc.communicate()` works unchanged. Follow-ups (`--resume` plan turn, verdict
     follow-up) are further `SPAWN`s on the same pod.
   - Model traffic: claude -> `POST <relay>/v1/messages` with `Bearer <key>` -> relay (§4).
8. Engine exits -> `close()`: H sends `COLLECT[work, config_dir]`; R streams a tar; H extracts it with the `data`
   filter into a fresh staging dir, replaces `work` and `config_dir` with it, then `BYE`; R exits 0. H
   `unregister`s the role (key dead, logs closed).
9. H (outside the seal, as today): `_seal_git` disarm before any git, `work_diff`, `_collect` transcripts with
   `copy_regular` (O_NOFOLLOW), `guard.pod.jsonl` copied the same way, `end.json`, `bundle` into
   `.seal-record/`, upload the result `Dir` to P. P merges as today.

Pod lost mid-attempt (spot preemption, OOM): heartbeats stop -> after 30 s H treats it as a failed attempt and
the existing attempt mechanism (`-a1`) opens a new pod role from H's last copy of the work. The role task has
`retries=0`: a platform retry would only meet a burnt claim.

## 4. The relay

### 4.1 Routes

Listens on `0.0.0.0:<relay_port>` in the harness pod; the NetworkPolicy lets labelled pods reach only that port on
relay-labelled pods. Every request is one line in the role's `proxy.jsonl`
(`{at, route, method, path_without_key, status, bytes_up, bytes_down, ms, model?, refused?}`); never headers,
bodies, the key or the credential.

| Route | Who | Key check | Action |
|---|---|---|---|
| `POST /session` | role entry, once | the one-time claim in the body | frames (§4.3) |
| `POST /v1/messages`, `POST /v1/messages/count_tokens` | Claude | `Authorization: Bearer <key>` (constant-time compare, `hmac.compare_digest`) | body filter -> replace `Authorization` with the real OAuth bearer, keep `anthropic-beta` -> `https://api.anthropic.com` (fixed, TLS verified). Response streamed back byte for byte (SSE), `Connection: close`. |
| `POST /codex/responses` | Codex (`base_url = <relay>/codex`) | same | body filter -> `Authorization: Bearer <access_token>` and `chatgpt-account-id` from the harness's `auth.json` (re-read per request so a refresh is seen) -> `https://chatgpt.com/backend-api/codex/responses` |
| `GET /k/<key>/index/...`, `/k/<key>/files/...` | pip/uv | key in path | today's `SealProxy` index/files handlers, URLs re-based |
| `* /k/<key>/push/...` | git | key in path | today's push route; only `git-receive-pack`; GitHub token injected; author roles only |
| `POST /k/<key>/bridge/requests/<name>`, `GET /k/<key>/bridge/<sub>/<name>` | author's bridge CLIs | key in path | write through the existing mkstemp + `os.replace` path into `_bridge.BRIDGE_DIR/requests`; read regular files (O_NOFOLLOW) from the subdirs the CLIs read (`answers` and whatever `delegate`/`ci-status` read - the builder enumerates them from `_bridge.py`); `<name>` must match `[A-Za-z0-9._-]{1,128}`; author roles only |
| anything else, any CONNECT, any absolute-form target | - | - | 403, logged |

Body filter (`_seal_model.find_body_refusal`): JSON body required, `Content-Encoding` on a request refused, 32 MiB cap.
Anthropic: refuse if `mcp_servers` or `container` is present, or any `tools[]` entry has a `type` other than absent
or `"custom"` (server tools such as `web_search_*`, `web_fetch_*`, `code_execution_*` run at Anthropic and would
give the role the web). Codex: allow tool `type` in `{function, custom, local_shell}` anywhere in `tools` or inside
`input[]` items of type `additional_tools`; refuse the rest (`web_search*`, `file_search`, `code_interpreter`,
`mcp`, `image_generation`). This closes the documented residual "a script could call the model API itself with a
hosted web-search tool". **Unverified**: that Claude Code 2.1.x with WebSearch/WebFetch denied sends no typed tool,
and that Codex's normal tool set is inside the allowlist; refusals are logged with the type, and live tests L5/L6
run real turns.

Relay guard (`F4`): for each model request, `extract_tool_calls(engine, body)` yields the calls in the conversation; new
call ids go through `_seal_guard.decide(name, input, guard_config, cwd=work)` and the decision is appended to the
record's `guard.jsonl`. Log-only (the call already ran; in a pod nothing forbidden is reachable to run it against).
The hook's per-call deny stays in the pod as advice.

### 4.2 The author's relay (decision-003)

The `project` pod runs the relay for its author (it already holds the push token and runs the supervisor).
Differences from a sub-agent role:

- **Long-lived pod**, `interruptible=False` by default (`[seal] author_interruptible`), launched by
  `_seal_session.begin` before `_start_session`.
- **Workspace in**: prepared outside the seal exactly as today (`claim_branch`, `limit_fetch`, `route_pushes`,
  `place_task_repo`, `arm_workspace`), then shipped: `WORKSPACE`, `CONFIG_DIR` or `CODEX_HOME_DIR`. The clone's
  push URL is the relay's `/k/<key>/push/...`. The bridge dir is **not** shipped; `AGENT_FACTORY_BRIDGE_RELAY` is set.
- **Session**: `StreamClaudeProcess(..., spawner=role.spawn)` - the pty `ClaudeProcess` is not offered sealed
  (stream-json only; `_start_session` refuses a sealed pty candidate with a clear error). `CodexAuthor` likewise
  (`spawner=role.spawn`); its per-turn processes are `SPAWN`s on the same pod. `--permission-prompt-tool stdio`
  control requests ride the same stdio frames.
- **Work out**: only by push through the relay. In addition the relay runs a `COLLECT` of `WORKSPACE` + config dir
  into the project pod (data filter, staging dir, atomic swap, `_seal_git` disarm) **before** it writes a `DONE`
  bridge request, every `[seal] author_sync_s` (default 300) and at end. So the supervisor's DONE preflight,
  `close_author_record` and checkpointing read a fresh local copy, unchanged.
- **Record**: `proxy.jsonl`/`guard.jsonl` written by the relay; transcripts and `guard.pod.jsonl` from the collected
  copy via `copy_regular`; `.seal-record/` bundled at each DONE and at end as today.
- **Restarts**: (a) author pod lost -> heartbeat timeout -> `PodProcess.returncode` becomes 87; the supervisor's
  existing restart path calls `_start_session` again with its `--continue`/`--resume` candidates -> a new pod role
  (new claim, new key; `author` role id kept, as a restarted author is today), shipped from the last collected copy.
  Work since the last sync that was not pushed is lost; that bound is `author_sync_s`. (b) project pod lost -> the
  relay is gone -> the author pod sees no heartbeat for 30 s, kills its process groups and exits 87; the project
  task's retry restores its checkpoint and launches a new author pod as in (a). No orphan can act: its only peer
  died with its key.

### 4.3 Session frames

Length-prefixed binary frames over the upgraded `/session` connection: `type:u8 | stream:u32 | len:u32 | payload`.
Types: `HELLO` (key, self-check plan), `CHECK` (verdict JSON), `SHIP`/`SHIP_END` (tar chunks), `SPAWN` (id, argv,
env, cwd, files to write first), `STDIN`/`STDIN_EOF`, `STDOUT`, `STDERR`, `EXIT` (id, code), `SIGNAL` (id, signo;
delivered to the process group), `COLLECT` (roots) -> `TAR`/`TAR_END`, `PING`/`PONG` (10 s; 3 missed = lost), `BYE`.
`ENV_ALLOW` (in `_seal_channel`): `PATH HOME LANG LC_ALL TERM TZ USER PYTHONUNBUFFERED CLAUDE_CONFIG_DIR CODEX_HOME
AGENT_FACTORY_WORKSPACE AGENT_FACTORY_BRIDGE_RELAY UV_INDEX_URL PIP_INDEX_URL UV_EXCLUDE_NEWER ANTHROPIC_BASE_URL
CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC DISABLE_AUTOUPDATER` plus names the caller adds
explicitly; anything else is dropped and logged by name.

Rejected alternatives: WebSocket (no library in the image; adds a dependency for a 60-line framing); one Flyte child
action per engine invocation with `Dir` round trips (a pod per Codex turn, state through the bucket - F3); a shared
volume (the factory cannot create PVCs/ConfigMaps: 403 on the API, §2.6).

## 5. Why the mount-based lock, hide, readonly and private tmp are not needed

Threat model (docs/sealed-runs.md:30-37): the role is the adversary; the assets are the reference answer (reached
via network, files or other attempts), the credentials, and the integrity of the record and of the harness.

- **Harness integrity (fs lock, private tmp, IPC ns)** protected against the role planting code or reading temp
  files that harness code at the same uid would later run or read. In pod mode the harness is a different pod; the
  only harness-side code in R is `_seal_pod_entry`, which does nothing security-relevant after the first `SPAWN`
  (it is a stdio pump, and a compromised pump can only lie about data the harness already treats as untrusted).
  What crosses back is (a) frames, parsed with fixed bounds; (b) a tar extracted with `filter="data"` into a fresh
  staging dir; (c) a git repo, disarmed by `_seal_git` before any harness git; (d) transcripts, copied with
  `copy_regular`. No file from R is executed by the harness except through (c), which is today's rule.
- **Record integrity (`--readonly` record root)**: the record root is never shipped. `proxy.jsonl` and the
  authoritative `guard.jsonl` are written by the relay. The role can still alter its own transcripts before
  collection - exactly today's residual.
- **Guard config read-only**: replaced by the relay guard (F4), whose config never enters R.
- **`--hide forbidden_paths`**: R contains only the image, the code bundle and what is shipped. The ship filter
  (§3 step 5) is the replacement and is unit-tested; the image and the code bundle hold no task data.
- **Same-uid memory (`ptrace`)**: R holds no credential (only the key, which only works against its own relay while
  it lives). The model and push tokens never leave the harness.
- **What R can still do with its identity**: read/write the runs bucket (F5) and reach the metadata server for its
  own SA's token. Both are the owner's accepted "identity does the rest", with F5 flagged.

## 6. The role pod spec and the `seal` record block

`build_role_pod_spec(shape)` (JSON, converted lazily to `V1PodSpec`):

```yaml
metadata: {labels: {<egress_label_key>: <egress_label_value>}}       # default factory-egress: none
spec:
  automountServiceAccountToken: false
  serviceAccountName: <service_account>          # omitted when "" (namespace default)
  runtimeClassName: <runtime_class>              # omitted when ""
  enableServiceLinks: false
  hostNetwork: false
  hostPID: false
  hostIPC: false
  dnsPolicy: None                                # "ClusterFirst" when dns = "cluster"
  dnsConfig: {nameservers: ["127.0.0.1"]}        # dead resolver
  hostAliases: <from host_aliases>
  securityContext: {runAsNonRoot: true, runAsUser: <run_as_user>, runAsGroup: <run_as_user>,
                    seccompProfile: {type: RuntimeDefault}}
  containers:
  - name: primary
    securityContext: {allowPrivilegeEscalation: false, privileged: false, capabilities: {drop: [ALL]}}
```

No volumes, no `appArmorProfile` (runtime default applies). `runAsUser` is explicit because `runAsNonRoot` cannot be
verified against the image's named `USER flyte` (uid 1000 here, `id`). `sealed_env` has `secrets=[]` and
`env_vars` limited to `PYTHONUNBUFFERED` and the OSS endpoint/kind (`_profile_oss.endpoint_env_and_kind()`, no
credential); a unit test asserts no `flyte.Secret` and no secret-named env on the env and on the override.

`role.json` seal block:
`{"mechanism":"pod","net":true,"tools_off":true,"record_outside":true,"guard":"relay"+("+hook" if claude),
"selfcheck":{"enforced":true,"checks":[...],"at":...},"probe":{"verdict":...,"at":...}|null,"pod":{"label":...,
"service_account":...,"runtime_class":...},"spec_sha256":...}`.

## 7. Profile keys (`[seal]`) and defaults

| Key | Default | Personal OSS GKE | Work Union |
|---|---|---|---|
| `workspace_repo` | "" (existing) | as today | as today |
| `egress_label` | `"factory-egress=none"` | default | default |
| `relay_label` | `"factory-seal-relay=true"` | default | default |
| `relay_port` | `18555` | default | default |
| `namespace` | `"flyte"` (renderer only) | `flyte` | the Union data-plane namespace |
| `service_account` | `""` (namespace default) | `""` -> `flyte-task` (the VAP admits only it, §2.6) | `""` |
| `expected_identity` | `""` (record only) | `flyte-task@flyte-agent-factory.iam.gserviceaccount.com` | `""` |
| `runtime_class` | `""` | `""` (gvisor optional) | `""` |
| `run_as_user` | `1000` | default | default |
| `dns` | `"none"` | default | default |
| `host_aliases` | GCP set (F2) | default | per cloud |
| `storage_cidrs` | `["199.36.153.8/30"]` | default | AWS: the S3 endpoint prefix list CIDRs |
| `storage_port` | `443` | default | default |
| `metadata_egress` | `["169.254.169.254/32:80", "169.254.169.252/32:988"]` | default (988 kept only if L3 shows it is needed) | AWS: `169.254.169.254/32:80` (+ `169.254.170.23/32:80` for EKS Pod Identity) |
| `probe_ttl_s` | `3600` | default | default |
| `author_sync_s` | `300` | default | default |
| `author_interruptible` | `false` | default | default |

`parse_seal` validates types, label syntax (`key=value`, DNS-1123), CIDRs (`ipaddress`), `host:port`. Unknown keys
stay an error.

## 8. Surfacing: timeline and status

- `_seal_probe.require(timeline)` and every refused launch emit one timeline row with the existing "blocked" icon:
  `seal: not enforced - blocked 1.1.1.1:443: reachable from a pod that must have no route; sealed roles refused` (the reason is the
  first failing check). A pass emits `seal: enforced (pod, checked 14:02Z)` once per TTL, not per call.
- The report JSON gains `seal: {mechanism, verdict, reason, checked_at}` (`_timeline.py` next to `checkpoints`);
  `_factory_status.report_seal_fields(data)` mirrors `report_checkpoint_fields`; `_factory.py:957` adds it;
  `ops/operate.py status` prints `seal: <verdict> (<reason>)` for sealed projects.
- Decision (P3, recorded): **unavailable blocks**. A sealed project whose probe is not `enforced` stops before the
  author starts (`NonRecoverableError` with the reason; timeline + status say so). A sub-agent whose self-check
  fails raises `SealUnavailable`; the caller sees the reason. Never degrades: running a benchmark role unsealed
  voids its result (DISCOVERY D3).

## 9. Detection and tests

### 9.1 Probe (`_seal_probe`)

1. **Positive controls first**, from the unlabelled harness pod: TCP to each `blocked` target must **succeed**
   (1.1.1.1:443, api.anthropic.com's current IPs resolved by the harness, `flyte-http.flyte.svc`'s IP:8090, the kube
   API service IP:443, and a canary listener the harness opens on `relay_port+1`). A control that fails makes the
   verdict `inconclusive` (treated as not enforced): a blocked connect is meaningless if it would fail anyway.
   **This is the measurement that catches the probe measuring an artifact** (dead NAT, wrong IP, too-short
   timeout) instead of the NetworkPolicy.
2. Launch `run_sealed_role_pod` with a probe claim; the entry runs the same `_seal_selfcheck.Plan`: every `blocked`
   target fails within 3 s; resolving `example.com` fails (dns none); the relay session works; metadata `email`
   equals `expected_identity` (scopes recorded; the token endpoint is never read); TLS handshake to
   `storage.googleapis.com` via its host alias succeeds; no env name in the factory's secret-name list, no env or
   `/proc/1/environ` value whose sha256 is in `secret_sha256` (the harness's secret values, hashed), no SA token
   file, no `/etc/flyte/secrets`. The probe task also returns a small `File`, read back by the harness: bucket
   write+read proven.
3. Verdict cached in-process for `probe_ttl_s`; re-probe on expiry or after any self-check failure.

### 9.2 Live test (`ops/probes/seal_pod.py`, run by `projects/k8s-native-seal/checks.sh`)

Attaches (failure to attach is a failure, never a skip), then:

- L1 ground truth, **independent code**: a `ContainerTask` with the same `build_role_template` running
  `bash -c 'timeout 3 bash -c "</dev/tcp/1.1.1.1/443"'` plus the same command in an unlabelled pod (control).
- L2 the probe's verdict; **assert verdict == ground truth** (labelled connect blocked <=> `enforced`).
- Not enforced (today: no NetworkPolicy, §2.6): assert a sealed `subagent` launch is refused with the reason, the
  timeline row exists and `report_seal_fields` carries it; assert the pod's own facts that do not depend on the
  policy: no secret env/values (canary planted in the launcher's secret set), no SA token, the identity.
- Enforced: L3 every guarantee check passes (egress table as DISCOVERY §2.6, DNS fails, metadata identity, bucket
  write/read, no Flyte API); L5 a real sealed Claude
  sub-agent completes one model turn through the relay and returns a record that `_seal_audit` calls clean; L6 the
  same for Codex (or asserts the refusal of F6).
- Whatever the verdict: L4 PSS: the pod spec passes `admissible()` with no `Unconfined`; it does not depend on the
  policy being enforced, so the probe checks it on every path.
- Evidence JSON via `ops/lane_evidence.py` into `docs/test-lanes-evidence/seal-pod.json`, committed.

Submit-side `kubernetes`: added to `agent_image()` unconditionally and to `pyproject.toml`; no
`SubmitOnlyPodTemplate` trick (it only helps the unpickling side, and every submitter here - operator, project pod,
harness pod - needs the client to serialize the template anyway, §2.4).

### 9.3 Unit tests per module (all run in this pod, no mounts, no cluster)

| Module | Tests |
|---|---|
| `_seal_pod_spec` | spec has label, no token automount, SA/runtimeClass when set and absent when "", non-root, `drop: [ALL]`, no privileged/host*/hostPath/Unconfined, dns none + aliases; `admissible()` flags each violation in a mutated spec; `sealed_env` and the override carry no secret |
| `_seal_netpol` | Egress-only, podSelector = label, rule set exactly {storage CIDRs:port, metadata entries, relay podSelector:port} (+DNS only when `dns="cluster"`), no namespaceSelector for `flyte`; the committed `docs/seal/networkpolicy-gke.yaml` equals `render(default GKE profile)`; schema check with `kubernetes` client model deserialisation |
| `_profile_policy` | each new key parsed, bad values rejected, unknown key rejected |
| `_seal_model` | header rewrite drops the role's bearer and adds the credential; server tools / `mcp_servers` / unknown Codex tool types refused; `extract_tool_calls` extraction on Claude and Codex bodies |
| `_seal_relay` | bad/missing key 403 and logged; key of another role refused; claim single-use; model route forwards to a fake TLS-less upstream (test-only flag the spec cannot set) with the credential and never the key; streaming preserved; nothing but listed routes; key dead after `unregister`; bridge writes land via `os.replace`, name regex enforced, symlinked answer not followed; relay guard writes `guard.jsonl` for a forbidden `Bash` call; credential and key never in `proxy.jsonl` |
| `_seal_channel` / `_seal_pod_entry` (local launcher) | stdout/stderr/exit propagate; stdin and EOF; `SIGNAL` reaches the group; heartbeat loss -> 87 within bound; ship filter drops forbidden members and refuses a root inside a forbidden path; collect of a tree with planted symlinks, hardlinks, absolute and `..` members, device files, and files outside the roots -> none land; spawn refused when an env value contains a registered secret; env outside `ENV_ALLOW` dropped |
| `_seal_selfcheck` | fake connectors: a reachable `blocked` target -> not enforced with that reason; secret name, `/proc/1/environ` value hash, SA token each -> not enforced; identity mismatch -> not enforced |
| `_seal_probe` | failed control -> inconclusive; TTL caching; timeline row and report field text; sealed launch refused on not-enforced (P2, P3, X3) |

Test-side only: the local pod runs `tests/_seal_pod_entry_shim.py` (`LocalLauncher(entry=...)`, built by
`tests/_seal_fakes.local_launcher`), which runs the real entry with PID 1 stood in by the pod process's own
environment (`own`) or by the real reader with its `open` refused (`unreadable`). A CI runner may not read the
host's `/proc/1/environ`; production still reads the real one and treats unreadable as not enforced.

## 10. The 34 failing tests (run here: `34 failed, 947 passed`, all `mount /: Permission denied`)

Every one passes after the change because it is rewritten against the pod mechanism (local launcher: the real relay
over TCP, the real entry as a subprocess with a scrubbed env) or retired together with `_seal_net`, with the named
replacement proving the same guarantee. The network-isolation half of any guarantee is proved by L1-L3, the pod shape
by the `_seal_pod_spec` tests. No assertion is dropped without its replacement in the same commit.

| Test | Guarantee | Fate |
|---|---|---|
| net::test_a_non_dumpable_caller_probes_and_launches_sealed | a non-dumpable harness can probe and launch | retired; `_seal_probe`/local-launcher test: a non-dumpable harness (`_auth.set_non_dumpable`) launches a role and gets a verdict |
| net::test_direct_connect_and_dns_fail | no direct egress, no DNS | retired; `_seal_selfcheck` tests + `_seal_pod_spec` (dns none) + L1/L3 |
| net::test_uid_unchanged_and_exit_status_propagates | role runs as the caller's non-root uid; exit code returns | rewritten: channel test (exit code); pod spec test (`runAsNonRoot`, uid) |
| net::test_inherited_fd_survives_exec | the token reaches the engine without env | retired with fd passing; replaced by "no token reaches the pod": spawn env never holds a secret value; relay injects it (relay + channel tests, L3 canary) |
| net::test_controlling_terminal_survives | pty author works sealed | retired: sealed author is stream-json only; test that a sealed pty candidate is refused with a clear message |
| net::test_hide_dir_is_empty_inside_and_intact_outside, net::test_hide_file_reads_as_empty_inside_and_is_intact_outside, net::test_hide_a_file_below_a_hidden_directory_is_skipped | forbidden paths unreadable | retired; ship-filter tests (dir, file, file below dir, root inside forbidden -> refused) |
| net::test_a_readonly_path_cannot_be_made_writable_from_inside, net::test_the_proxy_socket_on_a_readonly_mount_is_still_reachable | record/guard config read-only; proxy reachable | retired; record never shipped (collect test asserts the record root is outside every shipped/collected root) + relay reachable via session (channel test) |
| net::test_environment_is_set_for_the_command | role env carries proxy/index settings | rewritten: spawn env has base URL, key-as-token, keyed index URL, and nothing outside `ENV_ALLOW` |
| net::test_only_the_proxy_is_reachable_through_the_forwarder | only the proxy is reachable | retired; relay route tests (403 for everything else) + L1/L3 |
| net::test_forwarder_dies_with_the_command | no route survives the role | rewritten: key and session dead after `unregister`; entry exits on BYE/heartbeat loss |
| net::test_filesystem_allowlist_and_private_tmp, net::test_private_tmp_does_not_carry_the_harness_tmp_when_allowlisted, net::test_filesystem_lock_cannot_be_undone_or_reached_through_proc, net::test_a_symlinked_allowlist_path_fails_closed, net::test_every_mount_but_the_allowlist_is_readonly_inside | the role cannot plant anything the harness later runs or reads outside its roots | retired; collect tests (only declared roots return; links/abs/`..`/devices refused; a root that is a symlink on the harness side refused before ship) + `_seal_git` disarm test on a collected repo with planted hooks/config |
| net::test_sysv_shared_memory_is_the_seals_own | harness IPC invisible | retired; pod spec test `hostIPC: false` and harness/role are distinct pods (structural; L4) |
| role::test_a_role_has_no_way_out_and_leaves_a_complete_record | no route out; complete record | rewritten on the local launcher: record complete (role.json with pod block, proxy.jsonl, guard.jsonl, transcripts, end.json hashing them); "no way out" -> relay 403 + L3 |
| role::test_a_sealed_role_cannot_rewrite_its_guard_config_or_read_forbidden_files | guard config immutable to the role; forbidden unreadable | rewritten: the role rewrites every file it has (incl. the in-pod hook config); the record's `guard.jsonl` (relay) still records the forbidden call; forbidden files absent from the pod (ship filter) |
| role::test_a_sealed_role_cannot_change_the_record_and_its_guard_log_still_lands_in_it | record immutable; guard log lands | rewritten: record not reachable from the pod; relay `guard.jsonl` lands; a tampered `guard.pod.jsonl` symlink is refused by `copy_regular` |
| role::test_a_codex_role_also_has_a_read_only_record | same for Codex | rewritten for Codex + relay guard now covers Codex `function_call`s |
| role::test_a_role_may_write_only_its_workdir_config_guard_log_tmp_and_caches | only declared roots come back | rewritten as a collect test (writes elsewhere in the pod never reach the harness) |
| subagent::test_a_sealed_subagent_runs_inside_the_seal_and_returns_its_record, subagent::test_a_sealed_subagent_that_fails_raises_and_merges_nothing, subagent::test_a_sealed_claude_subagent_is_spawned_unprivileged_with_the_jails_argv_and_env, subagent::test_the_guard_settings_keep_the_harness_deny_rules | sub-agent path seals, records, fails closed, keeps deny rules | rewritten on the local launcher (`..._with_the_pods_env`: spawned through `role.spawn`, unprivileged, key-as-token, no fd) |
| plain::test_the_plain_arm_runs_sealed_and_returns_the_work_and_the_record | plain arm | rewritten on the local launcher |
| proxy::test_a_sealed_fetch_of_the_task_project_fails_and_another_works, proxy::test_git_push_through_the_stack_works_and_fetch_does_not | index and push policy end to end | rewritten: pip/git in the spawned role against the relay over TCP with the keyed URLs |
| upstream::test_a_claimed_branch_resolves_the_upstream_straight_after_the_first_push, upstream::test_when_the_claim_failed_the_refresh_before_the_preflight_resolves_the_upstream | author branch claim + upstream after push | rewritten: author role on the local launcher pushes via the relay; COLLECT brings the repo back before the preflight |
| session::test_a_push_from_the_sealed_clone_reaches_the_push_route_with_no_credential_in_the_clone | push with no credential in the clone | rewritten: the shipped clone holds only the keyed relay URL |

Currently passing tests of removed code (CONNECT route, `launcher_argv`, unix-socket start) were not deleted:
each was rewritten in place against its replacement (the relay's route tests, which refuse `CONNECT`; the pod
launcher's argv in `test_seal_net.py::test_launcher_argv_shape`), so no test name was lost. `conftest.seal_namespaces` is
replaced by a `seal_relay` fixture (the process relay on an ephemeral port).

## 11. NetworkPolicy and cluster pieces

Rendered for the default GKE profile (`docs/seal/networkpolicy-gke.yaml`, generated by `ops/seal_netpol.py`):

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: factory-sealed-egress, namespace: flyte}
spec:
  podSelector: {matchLabels: {factory-egress: none}}
  policyTypes: [Egress]
  egress:
  - to: [{ipBlock: {cidr: 199.36.153.8/30}}]                 # storage (private.googleapis.com)
    ports: [{protocol: TCP, port: 443}]
  - to: [{ipBlock: {cidr: 169.254.169.254/32}}]              # metadata (Workload Identity)
    ports: [{protocol: TCP, port: 80}]
  - to: [{ipBlock: {cidr: 169.254.169.252/32}}]              # GKE metadata server; drop if L3 shows unused
    ports: [{protocol: TCP, port: 988}]
  - to: [{podSelector: {matchLabels: {factory-seal-relay: "true"}}}]   # the role's relay (decision-001)
    ports: [{protocol: TCP, port: 18555}]
```

No DNS rule (F2), no `flyte` namespaceSelector, no Flyte API, no kube API (decision-002). New
`docs/k8s-native-seal-cluster.md` lists exactly what terraform-flyte (tf-gke-refresh, PR #244) provides, each with a
copy-pasteable verification command: Dataplane V2; the policy above (applied by Terraform `helm/` or by hand); Private
Google Access routing to 199.36.153.8/30 (already true, §2.6); the identity: either "`flyte-task` is it" with its
full IAM listed, or the recommended sealed GSA/KSA with the prefix IAM condition (F5) and the
`flyte-backend-pods` VAP widened to admit it; optional GCS Data Access audit logs; optional gVisor pool. The private
`googleapis.com` DNS zone becomes optional (needed only with `dns = "cluster"`). AWS equivalents: S3 VPC endpoint +
its CIDRs, IRSA/Pod Identity, a policy-enforcing CNI. FQDNNetworkPolicy: optional extra only. No egress proxy.

## 12. Docs to change

- `docs/sealed-runs.md`: mechanism section rewritten (pod, relay, NetworkPolicy, self-check, probe); threat-model
  table updated per §5; residuals: bucket-wide read (F5), transcripts role-writable until collected, `checks.sh`
  runs role code unsealed in the project pod (unchanged), the stale `ptrace_scope` line (F8), Union (F9); remove
  every statement that sealing needs user namespaces or mounts; the "owner decisions not taken" list loses the
  NetworkPolicy line.
- `docs/k8s-native-seal-cluster.md` (new, §11); `docs/seal/networkpolicy-gke.yaml` (generated).
- `docs/test-lanes.md`: the live seal test and where it runs; `docs/setup.md`/`docs/quickstart.md`: the install
  step (apply the policy, set `[seal]` keys, run `ops/probes/seal_pod.py`).
- `docs/engines.md`: Codex sealed via the custom provider (refused when the harness holds no ChatGPT token; the L6 outcome is not yet known).

## 13. Build plan

Chunks A, B, C are independent and can run in parallel; D needs A-C; E needs D. Every chunk: `ruff`, its tests,
full `tests/test_seal_*.py` with 0 skipped, no module over 1,500 lines.

**A. Pod shape, policy, profile.** Files: `_seal_pod_spec.py`, `_seal_netpol.py`, `_profile_policy.py`,
`ops/seal_netpol.py`, `docs/seal/networkpolicy-gke.yaml`, `docs/k8s-native-seal-cluster.md`, `pyproject.toml`
(kubernetes), `agent.py` (`agent_image` adds kubernetes; `sealed_env` + `run_sealed_role_pod` task stub calling
`_seal_pod_entry.main`). Tests: `test_seal_pod_spec.py`, `test_seal_netpol.py`, profile tests. Accept: §9.3 rows;
`python ops/seal_netpol.py --profile <personal>` output equals the committed YAML; one live child action with
`build_role_template` schedules and completes on the personal cluster (M3), evidence committed.

**B. Relay and model route.** Files: `_seal_relay.py`, `_seal_model.py`, `_seal_proxy.py` (remove CONNECT/unix,
prefix-aware handlers). Session route calls `on_session(reader, writer, role)` (C supplies it); bridge routes
implemented but enabled only when `RelayRole.bridge_dir` is set. Tests: `test_seal_relay.py`, `test_seal_model.py`,
adapted `test_seal_proxy.py` (the two failing proxy tests rewritten here against the relay, using a stub session
that execs locally). Accept: §9.3 rows; key/credential never in `proxy.jsonl` (grep in test).

**C. Channel, entry, self-check, archive.** Files: `_seal_channel.py`, `_seal_pod_entry.py`,
`_seal_selfcheck.py`, `_workspace_archive.py` (`untrusted` extract), a `LocalLauncher` in `_seal_channel` used by
tests. Tests: `test_seal_channel.py`, `test_seal_selfcheck.py`. Accept: §9.3 rows; the entry imports only stdlib +
this package; exit codes 86/87/88 documented and tested.

**D. Sub-agent integration, probe, surfacing, jail retirement, live test.** Files: `_seal_role.py`,
`_seal_subagent.py`, `_seal_plain.py`, `_claude_worker.py`, `_subagent_run.py`, `agent.py` (relay template
overrides, `Launcher` = child action), `_seal_probe.py`, `_seal_audit.py`, `_timeline.py`, `_factory_status.py`,
`_factory.py`, `ops/operate.py`, delete `_seal_net.py` + `tests/test_seal_net.py`, rewrite role/subagent/plain
tests per §10, `tests/conftest.py`, `ops/probes/seal_pod.py`, `projects/k8s-native-seal/checks.sh`, docs §12
(sealed-runs, test-lanes, setup/quickstart). Accept: every §10 row; full suite 0 skipped; `ops/probes/seal_pod.py`
passes on today's cluster with verdict `not-enforced` == ground truth and a refused sealed launch, evidence
committed; `grep -n "mount\|CLONE_NEWNS\|unshare" src/flyte_agent_factory/_seal_*.py` empty (M1).

**E. Author pod.** Files: `_seal_session.py`, `_author.py`, `_stream_process.py`, `_codex_process.py`
(spawner/signal seams), `_bridge.py` (relay transport), `_seal_relay.py` (DONE-collect hook, author sync timer),
`_seal_upstream`/`_seal_session` tests per §10. Accept: a sealed author on the local launcher completes a
stream-json turn, a `flyte-note`, an `ask-human` with an answer, a `DONE` whose preflight reads the collected
workspace, a push through the relay; author pod loss -> restart with `--continue` from the last sync (test with a
killed local entry); project relay loss -> entry exits 87 within 35 s; live: a sealed project on the personal
cluster refuses to start today with the timeline/status message (and, once the policy exists, runs to DONE).

## 14. Unverified assumptions (each has the test that settles it)

1. A Flyte 2 leaf pod needs no Flyte API (decision-002) - L3 under an applied policy.
2. `dnsPolicy: None` + host aliases suffice for the Flyte runtime and the GCS client - L3; fallback `dns="cluster"`.
3. Whether 169.254.169.252:988 is needed for Workload Identity under Dataplane V2 - L3.
4. Claude Code 2.1.x sends no typed (server) tools with WebSearch/WebFetch denied, and needs no base-URL route
   besides `/v1/messages[/count_tokens]` - L5 (refusals are logged by type/path).
5. ChatGPT's Codex backend accepts the custom-provider request with the swapped token + `chatgpt-account-id` - L6;
   fallback refuse sealed Codex.
6. OSS Flyte honours `automountServiceAccountToken`, `dnsPolicy`, `hostAliases`, `securityContext` from a task pod
   template (labels were shown to work, §2.6) - chunk A's live child action.
7. A preempted role pod is retried by the platform even with `retries=0`; the burnt claim makes such a retry exit
   88, which is the intended fail-closed path - observed in L-runs; harmless either way.
