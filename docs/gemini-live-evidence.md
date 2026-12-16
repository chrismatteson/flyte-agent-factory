# Gemini live smoke test: evidence (2026-12-07)

> **Note, 2026-12-16 (#189).** This is a historical record of the 2026-12-07 run and is kept as written. The credential
> design it describes has since changed: the login is the slot's `gemini_login` Flyte secret, the account lease lives
> in the factory state store, and there is no Kubernetes Secret, pod-liveness check or credential table in the profile.
> Read [engines.md](engines.md#where-the-login-lives) for how it works now.

The live `agy -p` smoke test required by #124 (requirement 7), run once the offline tests passed and the owner
had signed in. It used one personal slot's stored login, the official pinned binary, and this branch's own
staging and stream parsing (`scripts/gemini_live_smoke.py`, which ships `src/flyte_agent_factory` as a tarball
into a child action of the factory run).

## Setup

- Login: the owner signed in on 2026-12-03 through `factory-setup.gemini_bootstrap_login` (Google sign-in link
  sent to the owner, code pasted by the owner, never through chat); the token was stored as the Union secret
  `gemini_login_claude_work_3`. Nothing in this probe reads, prints or writes the token's contents: it reports
  sizes, field names and whether values changed.
- Binary: `agy` 1.5.16 from the image built with `with_antigravity` (`_images.ANTIGRAVITY_VERSION`).
- Run: `gemini-engine-105-0-xy37bc`, child actions of task `gemini-smoke.smoke`.
- Deployment: 2026-12-07, a different factory deployment from the one this branch runs in; that deployment's
  login (`gemini_login_*`) does not exist in this one, so the items marked NOT VERIFIED below, including the
  Gemini 4 model list, wait on the owner signing in here.

## Results

| Action | Started (UTC) | Outcome |
| --- | --- | --- |
| `c726t0a43k2466wdj21zj1owa` | 01:06:33 | FAILED before `agy` ran: `ModuleNotFoundError` (probe setup; the code is now shipped as a tarball input) |
| `9n674r8q0oidwv3yoeoa5g05h` | 01:07:04 | FAILED before `agy` ran: `ProfileError` (probe setup, fixed in the next attempt) |
| `3yv5rhje6uq4b3q1vjvdapbv7` | 01:07:34 | SUCCEEDED |
| `xhvfeni40pe07ckj9c5jjcr8` | 01:08:02 | SUCCEEDED |
| `8wfbamxpzmubylpce2lf7yv54` | 01:22:50 | SUCCEEDED, plus the instruction-file probe |

Redacted summary returned by the last run (the other two match it, less the instruction probe):

```json
{"login_bytes": 584, "version": ["1.5.16"],
 "instruction_probes": {"GEMINI.md": [0, "MANGO\n"], "AGENTS.md": [0, "KIWI\n"], "CLAUDE.md": [0, "NONE\n"]},
 "exit": 0, "stdout_docs": 5, "stray_lines": 0, "event_kinds": ["init", "result", "step_update"],
 "result_keys": ["conversation_id", "duration_seconds", "num_turns", "response", "status", "usage"],
 "status": "SUCCESS", "response": "OK\n", "has_conversation_id": true, "finished_reason": null,
 "kill_switch": false, "bad_credential": false, "rate_limited": false,
 "token_changed": true, "token_fields": ["auth_method", "id_token_email", "token"],
 "inner_fields": ["access_token", "expires_in", "expiry", "refresh_token", "token_type"],
 "changed_inner": ["access_token", "expiry"]}
```

## What this verifies

- The pinned official `agy` 1.5.16 runs headless (`-p … --output-format stream-json`) with the login staged by
  `_gemini_credentials` as a token file under a private home, with no keyring, and answers (`status SUCCESS`,
  `response "OK"`, exit 0).
- The adapter's parser (`_gemini._parse_stdout`, `_result_of`) reads the real stream: five JSON documents, no
  stray lines, event kinds `init`, `step_update`, `result`; and none of the refusal, bad-credential or 429
  classifiers fire on a normal turn.
- The CLI refreshes the token in the file during a turn: the access token and expiry change, the refresh token
  is kept. That is the file the adapter persists back to the credential Secret before cleanup.
- `agy` reads `GEMINI.md` and `AGENTS.md` from the working directory and does not read `CLAUDE.md`. The Gemini
  worker writes its instructions to `AGENTS.md` (`_gemini_worker.py`).

## Not verified live

- A real 403 / suspension or 429 response (not provoked on purpose: a provoked suspension is permanent). These
  shapes are covered by the offline tests only.
- The opt-in API-key and ADC routes (off by default; no key or ADC was used).
- A full factory role turn through the lease on the cluster's credential Secret: Gemini stays disabled for every
  role until the owner enables it.
- **Which Gemini 4 models (Hydrogen, Neon, Carbon) the subscription exposes through `agy -p`: NOT verified.**
  Their slugs are not in agy's docs or `--help`, and `agy models` needs a signed-in account. This factory has no
  Gemini login: the owner has not run `factory-setup.gemini_bootstrap_login` in it, and no Gemini credential
  Secret exists (the 2026-12-03 login above belongs to the earlier deployment). Nothing is assumed in the meantime. The factory has no default or built-in model names and never substitutes
  one; what agy does with a slug it does not know is also unverified. To check, after the owner signs in, run
  `scripts/gemini_live_smoke.py --models <slugs from agy models>`; its default sweep runs every thinking level,
  which is what settles whether `xhigh` is accepted (`--thinking low,high` cannot).
- **That the model which ran is the one requested.** agy echoes `--model` in its `init` event and reports no
  other model name, so the recorded model is agy's own report. If agy substituted a model, nothing in the
  stream would show it (`docs/gemini-cli-flags.md`).
