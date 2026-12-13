# agy headless flags that choose the model and the thinking level

Source: `agy` 1.5.16 (the pinned `_images.ANTIGRAVITY_VERSION`, sha256 verified), `agy --help`, and
<https://antigravity.google/docs/cli/headless/>, read 2026-12-08. No login was used.

From `agy --help`:

```
  --effort   Reasoning effort for the current CLI session (low|medium|high|xhigh|max)
  --model    Model for the current CLI session
  ...
  models     List available models        (subcommand; needs a login: "Please sign in to view available models")
```

From the headless page:

- `--model`: "Model slug for this run (refer to `agy models`)". Headless does not fall back: an unknown model
  "exits non-zero with an `ERROR` status so a pinned pipeline fails loudly instead of running the wrong model".
- `--effort`: `low`, `medium`, `high`, `xhigh` or `max` "(depending on the model)".
- **There is no separate thinking-level flag.** `--effort` is the only control; thinking shows up only as
  `usage.thinking_tokens` in the result. `<ROLE>_GEMINI_THINKING` therefore maps to `--effort`.
- **"Extra High".** Google names four Gemini 4 thinking levels: Low, Medium, High (the default) and Extra
  High. They are set with `--effort low`, `medium`, `high` and `xhigh`. That `xhigh` carries "Extra High" is
  expected from the spelling but NOT VERIFIED live; `max` is a fifth agy spelling that a model may refuse.
  The live smoke script's default sweep runs every level against every model and settles it.
- stream-json `init` event: `{"event": "init", "conversation_id": ..., "init": {cwd, tools, permission_mode,
  model, agent}}`; `init.model` is present "only when set with `--model`". So agy reports a model only when one
  was requested, and nothing else in the stream names the model that ran; a turn with no `--model` is recorded as
  "model not reported by agy".
- `result` event: `{conversation_id, status, response, duration_seconds, num_turns, usage: {input_tokens,
  output_tokens, thinking_tokens, cache_read_tokens, total_tokens}}`.

The slugs of the Gemini 4 models (Hydrogen, Neon, Carbon) are not in the docs or `--help`; they come from
`agy models` after login. `scripts/gemini_live_smoke.py --models` prints that listing.
