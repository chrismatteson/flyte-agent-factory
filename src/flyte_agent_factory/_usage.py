"""Usage accounting and engine routing for reviewers and delegates, and the limit notices that move work."""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from flyte_agent_factory import (
    _limit_reset,
    _limit_share,
    _meter,
    _names,
    _pins,
    _policy,
    _profile,
    _router,
    _session_config,
    _statusline,
    _timeline,
    _usage_hours,
)
from flyte_agent_factory._errors import REMOTE_ERRORS

#: The supervisor's meter record (None outside `project`), and the guard that keeps two
#: callers from reading at once.
_meters: _meter.MeterStore | None = None
_meter_lock = asyncio.Lock()
#: Read both meters this often; `_meter.MIN_INTERVAL_S` still caps it whoever asks.
_METER_EVERY_S = _meter.MIN_INTERVAL_S  # the router counts two of these as stale
#: What reading, recording and showing a meter raises: the reader's own MeterError, the store's file
#: writes (OSError), a reading that will not format or encode (ValueError, TypeError; OverflowError
#: for a reset time too large to display) and a token gone from the environment between the check
#: and the read (KeyError). Meters must not fail the work; anything else is a bug.
_METER_ERRORS = (*REMOTE_ERRORS, _meter.MeterError, TypeError, OverflowError)


def open_meters(root: Path) -> _meter.MeterStore:
    """Open the supervisor's meter record, sharing limits with the other pods when a profile is selected.

    The store is derived from the profile's `[repo] project` (`_state_store.current`), so without a profile
    there is nowhere to share and limits stay in the pod.
    """
    return _meter.MeterStore(root, share=_limit_share.LimitShare() if _session_config._PROFILE else None)


def _gemini_shared_meter() -> _meter.Meter | None:
    """Read the deployed account's observed refusal, without inventing quota windows."""
    if not _session_config._gemini_deployed():
        return None
    from . import _account_safety, _state_store

    account = _account_safety.account_id(_names.getenv(_session_config.GEMINI_ACCOUNT_ENV).strip())
    now = time.time()
    until = _account_safety.limited_until(_state_store.current(), account, now=now)
    return _meter.Meter("gemini", "account-safety", now, limited_until=until) if until else None


def read_wall_clock() -> float:
    """Return the wall time, read here so a test's fake clock moves a call's start with the meters."""
    return time.time()


def wake_count() -> int:
    """Return how many remembered limits were cleared in this pod: waiting calls resume when it grows."""
    return _meters.wake_count() if _meters else 0


def poll_limit_share() -> None:
    """Apply limit clears published by other pods or a person; cheap enough to call on every tick."""
    if _meters:
        try:
            _meters.poll_shared()
        except _METER_ERRORS as exc:  # meters must not fail the work
            _timeline._log_line(f"[meter] {type(exc).__name__}", err=True)


def read_limit_times(engine: str) -> tuple[float | None, float | None]:
    """Return (reset, re-check) while `engine` is limited: when the router lets a call through, else Nones.

    The reset is the remembered one, as noted; the re-check is `LIMIT_PROBE_S` after it was noted and is
    None when it is not before the reset (a reset nobody could read keeps it).
    """
    candidate = _router._candidate(engine, _child_meter(engine), True, time.time())
    if candidate.state != "exhausted":
        return None, None
    return candidate.usable_at, _router.pick_recheck(candidate.probe_at, candidate.usable_at)


def note_session_refusal(proc: Any, timeline: _timeline._Timeline) -> tuple[float | None, float | None]:
    """Record the refusal `proc` shows as a limit of the session's engine; return its `read_limit_times`."""
    text = getattr(proc, "limit_text", "")
    fresh = session_refusal_until(proc)
    _note_session_limit(fresh, timeline, getattr(proc, "meter", None), text)
    return read_limit_times(_author_engine)


def compose_limit_notice(proc: Any) -> str:
    """Return the notice `proc` shows as `_limit_reset.parse_reset` should read it: its kind, then its reset.

    A TUI session keeps the kind apart from the reset clause (`limit_kind`, `limit_text`); a weekly
    notice's bare clock time is read up to a day ahead only when the text says it is weekly (#59). The
    kind goes back in as text, not as an argument, so every `_reset_at` caller (and its test stubs) reads
    it the same way as a headless refusal that carries the whole sentence.
    """
    text = getattr(proc, "limit_text", "")
    kind = getattr(proc, "limit_kind", "")
    return f"{kind} limit · {text}" if text and kind else text


#: engine -> the `limit_noted_at` its probe claim wrote: the call that was routed as that probe.
_probe_grants: dict[str, float] = {}


def claim_probe(engine: str) -> None:
    """Take the probe of `engine`'s remembered limit if it is due, so the pod's other calls skip it."""
    meter = _child_meter(engine)
    if _meters and meter and _router._candidate(engine, meter, True, time.time()).state == "probe":
        _meters.claim_probe(meter.account)
        if meter.limit_noted_at is not None:
            _probe_grants[engine] = meter.limit_noted_at


def holds_probe_grant(engine: str) -> bool:
    """Return whether `engine`'s limit is held by the probe claim of a call routed on it, still unanswered.

    The claim re-dates the limit, so the engine reads exhausted again to the call that holds it (a
    delegation chosen by `_delegation_engine` and run later); a refusal or a clear changes the date again
    and ends the grant.
    """
    meter = _child_meter(engine)
    return bool(
        meter and meter.limit_noted_at is not None and _probe_grants.get(engine) == meter.limit_noted_at
    )


def note_success(engine: str, started: float | None = None) -> None:
    """Record that a call on `engine`, begun at `started`, was answered: a remembered limit on it is over."""
    if _meters and engine:
        try:
            _meters.succeeded(engine, _limit_account(engine), started)
        except _METER_ERRORS as exc:  # meters must not fail the work
            _timeline._log_line(f"[meter] {type(exc).__name__}", err=True)


def clear_limit_direction(engine: str) -> str:
    """Act on `/clear-limit <engine>`: forget the limit here, tell the other pods, return the row to show."""
    told = True
    if _meters:
        if not _meters.clear_limit(engine):
            _meters.wake(engine)  # a pause on a notice the meter never recorded is woken too
        if _meters.share:
            told = _meters.share.clear_engine(engine)
    if not told:  # `_limit_share` logged the failure; the other pods still remember the limit
        return (
            f"limit direction: {engine} limit cleared here; the state store could not be written, "
            "so other pods were not told"
        )
    return f"limit direction: {engine} limit cleared; calls on {engine} are tried again now"


def _show_meter(store: _meter.MeterStore, meter: _meter.Meter, timeline: _timeline._Timeline | None) -> None:
    try:
        if timeline:
            timeline.meter(meter)
            for warning in store.warnings(meter):
                timeline.row("⚠️", warning)
    except _METER_ERRORS as exc:  # malformed display data must not fail a call
        _timeline._log_line(f"[meter] {type(exc).__name__}", err=True)


async def _read_meters(timeline: _timeline._Timeline) -> None:
    """Refresh the Claude and Codex meters, at most once per `_meter.MIN_INTERVAL_S`.

    Called every `_METER_EVERY_S` and on demand before a review round and a delegation; the
    floor makes the on-demand calls cheap. Never raises: a meter is advice, not the work.
    """
    try:
        store = _meters
        if store is None:
            return
        _ingest_statusline(store, timeline)
        if meter := _gemini_shared_meter():
            store.update(meter)
        async with _meter_lock:
            if not store.due():
                return
            store.mark_attempt()
            readers: dict[str, Callable[[], Awaitable[_meter.Meter]]] = {}
            token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
            if token and _meter.SETUP_TOKEN_USAGE_SUPPORTED:
                readers["claude"] = lambda: _meter.read_claude(
                    token, _session_config._claude_account(), setup_token=True
                )
            # Codex's meter comes from exec events (`CodexProcess.meter`): the app-server read needs a
            # login file, which a Codex access token is not.
            for engine, read in readers.items():
                account = _session_config._claude_account()
                if not store.due(account):
                    continue
                store.mark_attempt(account)
                try:
                    meter = await read()
                    line = store.update(meter)
                except _METER_ERRORS as exc:
                    store.note_failure(account, type(exc).__name__)
                    _show_meter(store, store.readings[account], timeline)
                    _timeline._log_line(f"[meter] {engine}: {type(exc).__name__}", err=True)
                    continue
                # The log is the history's other copy: the owner can rebuild it from `flyte get logs`.
                _timeline._log_line(f"[meter] {line}")
                _show_meter(store, meter, timeline)
    except _METER_ERRORS as exc:  # meters must not fail the work
        _timeline._log_line(f"[meter] {type(exc).__name__}", err=True)


#: `observed_at` of the last status-line capture ingested, so an unchanged capture is not recorded again.
_statusline_seen = 0.0


def _ingest_statusline(store: _meter.MeterStore, timeline: _timeline._Timeline | None) -> None:
    """Record the coordinator's status-line capture (`_statusline`) as a reading of its Claude credential.

    One of a setup-token's two sources of windows: the TUI fallback's; the structured session's are its
    `rate_limit_event`s (`ingest_author_rate_limit`), since a `-p` session runs no status line. Read on every
    `_read_meters` call, outside the `MIN_INTERVAL_S` floor: it is a local file, not a request. Only a Claude
    author's session writes one and clears it at start (`_session_setup.write_author_settings`); under a
    Codex author a capture is a checkpoint's leftover, perhaps from a token since replaced, so it is not
    credited to it.
    """
    global _statusline_seen
    if _author_engine != "claude":
        return
    capture = _statusline.read_capture(_statusline.locate_capture(_session_config.CONFIG_DIR))
    meter = _meter.from_statusline(capture, _session_config._claude_account())
    if meter is None or meter.observed_at <= _statusline_seen:
        return
    _statusline_seen = meter.observed_at
    # The log is the history's other copy, as for every other reading.
    _timeline._log_line(f"[meter] {store.update(meter)}")
    _show_meter(store, meter, timeline)


def ingest_author_rate_limit(event: dict[str, Any], timeline: _timeline._Timeline | None) -> None:
    """Record a `rate_limit_event` of the structured author session as a reading of its Claude credential.

    Parsed as a sub-agent's are (`_meter.from_claude_events`, source `cli-event`): the session's own refusal
    state is `StreamClaudeProcess`'s, read through `session_reset_at`. An event with no window and no
    refusal records nothing. Never raises: it runs in the session's event reader.
    """
    if not _meters:
        return
    try:
        meter = _meter.from_claude_events([event], _session_config._claude_account())
        if meter is None:
            return
        _timeline._log_line(f"[meter] {_meters.update(meter)}")
        _show_meter(_meters, meter, timeline)
    except _METER_ERRORS as exc:  # meters must not fail the work
        _timeline._log_line(f"[meter] {type(exc).__name__}", err=True)


async def _meter_loop(timeline: _timeline._Timeline, stop: asyncio.Event) -> None:
    while not stop.is_set():
        await _read_meters(timeline)
        try:
            await asyncio.wait_for(stop.wait(), timeout=_METER_EVERY_S)
            return
        except asyncio.TimeoutError:
            pass


#: Reviewer results carry usage in a trailer; direct author children keep it in their Flyte report
#: so the task interface stays unchanged and the author receives clean text.
_USAGE_MARK = "\n<!--factory-usage "
_USAGE_TRAILER = re.compile(r"\n<!--factory-usage (\{.*?\})-->\s*$", re.DOTALL)
#: The review round in progress, for calls that do not carry one (arbiter, contract).
_metering_round = 0


def parse_cli_output(stdout: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return (events, result) from `claude -p` stdout.

    Accepts one `--output-format json` object, a `--verbose` JSON array, or `stream-json` lines.
    `result` is the last `type == "result"` object, else the lone object, else `{}`; whatever does not
    parse contributes nothing. Never raises.
    """
    text = stdout.strip()
    try:
        parsed: Any = json.loads(text)
    except ValueError:
        parsed = []
        for line in text.splitlines():
            try:
                parsed.append(json.loads(line))
            except ValueError:  # a stray non-JSON line must not hide the events around it
                continue
    items = parsed if isinstance(parsed, list) else [parsed]
    events = [e for e in items if isinstance(e, dict)]
    results = [e for e in events if e.get("type") == "result"]
    if results:
        return events, results[-1]
    return events, events[0] if len(events) == 1 else {}


def _usage_trailer(stdout: str) -> str:
    """Return the CLI's own usage and notional cost from `claude -p` output, as a trailer.

    Never raises: it runs inside the sub-agent task after the work is done (qa).
    """
    try:
        events, payload = parse_cli_output(stdout)
        if not events:
            return ""
        usage = payload.get("usage") or {}
        rec: dict[str, Any] = {k: int(usage.get(k) or 0) for k in _session_config._USAGE_FIELDS}
        rec["cost_usd"] = float(payload.get("total_cost_usd") or 0.0)
        rec["models"] = sorted((payload.get("modelUsage") or {}).keys())
        rec["modelUsage"] = payload.get("modelUsage") or {}
        rec["turns"] = int(payload.get("num_turns") or 0)
        observed = _meter.from_claude_events(events, _session_config._claude_account())
        if observed:
            rec["rate_limits"] = observed.to_dict()
        return f"{_USAGE_MARK}{json.dumps(rec)}-->"
    except (ValueError, TypeError, AttributeError, ArithmeticError):  # unparseable usage is no usage
        return ""


def _split_usage(text: str) -> tuple[str, dict[str, Any]]:
    m = _USAGE_TRAILER.search(text or "")
    if not m:
        return text, {}
    try:
        return text[: m.start()], json.loads(m.group(1))
    except ValueError:
        return text[: m.start()], {}


def _with_route(text: str, route: dict[str, Any] | None) -> str:
    """Add a sub-agent's own routing decision to its usage trailer, for the parent to record.

    A sub-agent that routed itself runs in another container, so its `_routes` never reach the
    project's timeline or snapshot unless the result carries them.
    """
    if not route:
        return text
    clean, rec = _split_usage(text)
    return f"{clean}{_USAGE_MARK}{json.dumps({**rec, 'route': route})}-->"


def _ingest_route(route: object, timeline: _timeline._Timeline | None) -> None:
    """Record a decision a sub-agent made and returned (`_with_route`) as if it were ours."""
    if not isinstance(route, dict):
        return
    route = dict(route)
    row = str(route.pop("row", "") or "")
    _session_config._routes.append(route)
    del _session_config._routes[: max(0, len(_session_config._routes) - _ROUTES_KEEP)]
    if row:
        if timeline:
            timeline.row("🔀", row)
        else:
            _timeline._log_line(f"[router] {row}")


def _record_usage(role: str, round_: int, rec: dict[str, Any]) -> bool:
    """Add one call's usage to the ledger under `role@round` (round 0 = outside review).

    Return False when there was nothing to add or the call id was already recorded.
    """
    if not rec:
        return False
    _session_config._load_usage()
    key = f"{role}@{round_}"
    row = _session_config._usage.setdefault(
        key, {f: 0.0 for f in (*_session_config._USAGE_FIELDS, "cost_usd", "calls")}
    )
    call_id = rec.get("call_id")
    if call_id:
        calls = row.setdefault("call_ids", [])
        if call_id in calls:
            return False
        calls.append(call_id)
    _usage_hours.record_subagent(rec, _session_config._claude_account(), read_wall_clock())
    for f in (*_session_config._USAGE_FIELDS, "cost_usd"):
        row[f] += float(rec.get(f) or 0)
    for model, counts in rec.get("modelUsage", {}).items():
        usage = row.setdefault("modelUsage", {}).setdefault(model, {})
        for field, count in counts.items():
            if field in (
                "inputTokens",
                "outputTokens",
                "cacheReadInputTokens",
                "cacheCreationInputTokens",
                "cacheWriteInputTokens",
            ):
                usage[field] = usage.get(field, 0) + count
    row["model_usage_calls"] = row.get("model_usage_calls", 0) + bool(rec.get("modelUsage"))
    row["calls"] += 1
    for field, values in (
        ("models", rec.get("models", [])),
        ("efforts", [rec["effort"]] if rec.get("effort") else []),
        ("engines", [rec["engine"]] if rec.get("engine") else []),
    ):
        row[field] = sorted(set(row.get(field, [])) | set(values))
    if requested := rec.get("requested_models"):  # only a Gemini worker's: other rows keep their shape
        row["requested_models"] = sorted(set(row.get("requested_models", [])) | set(requested))
    # Gemini's own figures; a Claude trailer also carries `turns`, so only a Gemini row sums them.
    for field in ("thinking_tokens", "turns", "duration_seconds"):
        if rec.get("engine") == "gemini" and rec.get(field):
            row[field] = row.get(field, 0) + rec[field]
    with contextlib.suppress(OSError):
        _session_config._usage_path().parent.mkdir(parents=True, exist_ok=True)
        _session_config._usage_path().write_text(json.dumps(_session_config._usage, indent=1))
    return True


def _usage_summary(round_: int | None = None) -> str:
    """One line: tokens and notional $ per role, for one round or the whole run."""
    per: dict[str, list[float]] = {}
    for key, row in _session_config._usage.items():
        role, _, r = key.partition("@")
        if round_ is not None and r != str(round_):
            continue
        acc = per.setdefault(role, [0.0, 0.0])
        acc[0] += sum(row[f] for f in _session_config._USAGE_FIELDS)
        acc[1] += row["cost_usd"]
    if not per:
        return ""
    total = sum(v[1] for v in per.values()) or 1.0
    parts = []
    for role, (tok, cost) in sorted(per.items(), key=lambda kv: -kv[1][1]):
        rows = [
            row
            for key, row in _session_config._usage.items()
            if key.partition("@")[0] == role and (round_ is None or key.partition("@")[2] == str(round_))
        ]
        counts = {field: sum(row.get(field, 0) for row in rows) for field in _session_config._USAGE_FIELDS}
        models = sorted({model for row in rows for model in row.get("models", [])})
        engines = sorted({engine for row in rows for engine in row.get("engines", [])})
        by_model: dict[str, dict[str, Any]] = {}
        for row in rows:
            for model, usage in row.get("modelUsage", {}).items():
                totals = by_model.setdefault(model, {})
                for field, count in usage.items():
                    totals[field] = totals.get(field, 0) + count
        basis = {"tokens": counts, "models": models, "engines": engines}
        # Partial ledgers cannot price the entire role from only the retained model split.
        if all(row.get("model_usage_calls", 0) == row.get("calls") for row in rows):
            basis["modelUsage"] = by_model
        parts.append(
            f"{role} {tok / 1e6:.2f}M tok ${cost:.2f} ({100 * cost / total:.0f}%)"
            + " [usage "
            + json.dumps(basis, separators=(",", ":"))
            + "]"
        )
    return "; ".join(parts)


#: The structured author session's turn ledger, under `STATE_ROOT` (checkpointed with the run).
AUTHOR_LEDGER_NAME = "author-turns.jsonl"

#: What reading the author's transcript can raise: files, and JSON lines that are not the shape expected.
_USAGE_READ_ERRORS = (OSError, ValueError, TypeError, AttributeError)


def read_author_ledger(path: Path, hours: _usage_hours.Hours | None = None) -> dict[str, Any]:
    """Return what the structured author session reported about its turns (`StreamClaudeProcess._record`).

    Tokens and turns are summed over the `result` events; `total_cost_usd` is the conversation's running
    total (carried across `--resume`), so each session counts its latest figure once. `sessions` are the
    conversations it covers, whose transcripts the token count then skips. An unreadable or missing
    ledger is empty: the transcripts are read instead.

    Each row's `at` is Unix seconds (UTC); `total_cost_usd` is Claude Code's USD list-price estimate and
    the token fields are counts. With `hours`, each row's tokens are also added there by its `at`, priced
    at list price as the transcripts' replies are (`_usage_hours.add_author_entry`): the conversations the
    ledger covers are the ones `_author_usage_split` then does not read.
    """
    usage = {f: 0.0 for f in _session_config._USAGE_FIELDS}
    models: dict[str, dict[str, Any]] = {}
    cost: dict[str, float] = {}
    turns = results = errors = 0
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            row = json.loads(line)
            session = str(row["session_id"])
            figures = row.get("usage") or {}
            counts = {f: float(figures.get(f) or 0) for f in _session_config._USAGE_FIELDS}
            spent = float(row.get("total_cost_usd") or 0)
            row_turns = int(row.get("num_turns") or 0)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        results += 1
        if hours is not None and isinstance(row.get("at"), int | float):
            _usage_hours.add_author_turn(hours, float(row["at"]), counts, str(row.get("model") or ""))
        turns += row_turns
        errors += bool(row.get("is_error"))
        cost[session] = max(cost.get(session, 0.0), spent)
        model = models.setdefault(str(row.get("model") or "unknown"), {})
        for field, target in zip(
            _session_config._USAGE_FIELDS,
            ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"),
            strict=True,
        ):
            usage[field] += counts[field]
            model[target] = model.get(target, 0) + counts[field]
    return {
        "sessions": set(cost),
        "usage": {**usage, "modelUsage": models},
        "cost_usd": sum(cost.values()),
        "turns": turns,
        "results": results,
        "errors": errors,
    }


def _author_usage_split(
    config_dir: Path,
    workspace: Path,
    ledger: dict[str, Any] | None = None,
    *,
    hours: _usage_hours.Hours | None = None,
) -> dict[str, dict[str, Any]]:
    """Tokens the author session has used so far, split into `coordinator` and `helpers`.

    `coordinator` is the main conversation. The structured session reports its tokens itself, in the
    `ledger` (`read_author_ledger`); a conversation the ledger does not cover (one the TUI ran, or one from
    before this ledger) is read from its top-level `<session>.jsonl` transcript. `helpers` are the in-pod
    Agent-tool helpers, whose transcripts sit under `<session>/subagents/`.

    With `hours`, each transcript reply read is also added there by its timestamp
    (`_usage_hours.add_author_entry`); the ledger's own turns are added by `read_author_ledger`.

    Claude Code writes one entry per content block of a reply, each carrying the reply's
    usage, so entries are deduplicated by message id.
    """
    folder = config_dir / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(workspace))
    split: dict[str, dict[str, Any]] = {
        name: {**{f: 0.0 for f in _session_config._USAGE_FIELDS}, "modelUsage": {}}
        for name in ("coordinator", "helpers")
    }
    covered: set[str] = set()
    if ledger and ledger.get("results"):
        covered = set(ledger["sessions"])
        split["coordinator"] = _sum_usage(ledger["usage"])
    seen: set[str] = set()
    if not folder.is_dir():
        return split
    # Main transcripts first, so a reply id that appears in both counts for the main conversation.
    paths = sorted(folder.rglob("*.jsonl"), key=lambda p: "subagents" in p.relative_to(folder).parts)
    for path in paths:
        helper = "subagents" in path.relative_to(folder).parts
        if not helper and path.stem in covered:
            continue
        part = split["helpers" if helper else "coordinator"]
        try:
            lines = path.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if '"assistant"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            msg = d.get("message") or {}
            if d.get("type") != "assistant" or not isinstance(msg, dict):
                continue
            mid = str(msg.get("id") or d.get("uuid") or "")
            if not mid or mid in seen:
                continue
            seen.add(mid)
            usage = msg.get("usage") or {}
            if hours is not None:
                _usage_hours.add_author_entry(hours, d, usage, str(msg.get("model") or ""))
            model = part["modelUsage"].setdefault(msg.get("model") or "unknown", {})
            for field, target in zip(
                _session_config._USAGE_FIELDS,
                ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"),
                strict=True,
            ):
                count = float(usage.get(field) or 0)
                part[field] += count
                model[target] = model.get(target, 0) + count
    return split


def _sum_usage(*parts: dict[str, Any]) -> dict[str, Any]:
    """Add usage dicts of the `_author_usage` shape: the four token fields and `modelUsage` per model."""
    total: dict[str, Any] = {f: sum(p.get(f, 0.0) for p in parts) for f in _session_config._USAGE_FIELDS}
    models: dict[str, dict[str, Any]] = {}
    for part in parts:
        for model, counts in part.get("modelUsage", {}).items():
            into = models.setdefault(model, {})
            for key, count in counts.items():
                into[key] = into.get(key, 0) + count
    return {**total, "modelUsage": models}


def _author_usage(config_dir: Path, workspace: Path) -> dict[str, Any]:
    """Tokens the author session has used so far, helpers included (`_author_usage_split` apart them).

    The total keeps its meaning so that figures from earlier runs stay comparable.
    """
    split = _author_usage_split(config_dir, workspace)
    return _sum_usage(split["coordinator"], split["helpers"])


def _is_coordinator_measured(split: dict[str, dict[str, Any]]) -> bool:
    # A Codex author writes no Claude transcript, so its zeros are "not read", not "nothing used".
    return _author_engine == "claude" or any(
        split["coordinator"].get(f, 0.0) for f in _session_config._USAGE_FIELDS
    )


def _report_usage(round_: int, timeline: _timeline._Timeline) -> None:
    """Return a round's spend by role, plus the run so far, so tuning starts from numbers."""
    _session_config._load_usage()
    author: dict[str, Any] = {}
    ledger = read_author_ledger(_session_config.STATE_ROOT / AUTHOR_LEDGER_NAME)
    with contextlib.suppress(*_USAGE_READ_ERRORS):
        split = _author_usage_split(_session_config.CONFIG_DIR, _session_config.WORKSPACE, ledger)
        author = _sum_usage(split["coordinator"], split["helpers"])
        timeline.set_author_usage(split, author, measured=_is_coordinator_measured(split))
    line = _usage_summary(round_)
    if line:
        timeline.row("💰", f"round {round_} spend (sub-agents): {line}")
    if author:
        # Shown apart: the interactive session reports no dollars, and cache reads dominate a
        # plain token sum, so output and fresh input are given separately.
        timeline.row(
            "💰",
            f"run so far, sub-agents: {_usage_summary() or 'none'} | author session: "
            f"{author['output_tokens'] / 1e6:.2f}M out, {author['input_tokens'] / 1e6:.2f}M in, "
            f"{author['cache_creation_input_tokens'] / 1e6:.2f}M cache-write, "
            f"{author['cache_read_input_tokens'] / 1e6:.1f}M cache-read",
        )
    if ledger["results"]:
        # The structured session's own figures. The dollars are Claude Code's list-price estimate, not a
        # charge: the session runs on the subscription.
        timeline.row(
            "💰",
            f"author session (reported): {ledger['turns']} turns over {ledger['results']} messages, "
            f"{ledger['errors']} ended in error, ${ledger['cost_usd']:.2f} estimated at list price",
        )


#: Roles whose verdict is a second opinion on the author's work.
_QA_ROLES = frozenset(_policy.JUDGE_CONCERNS)
_hard_pins = False
_ROUTES_KEEP = 200
#: The engine the author session of this process runs on; `project` sets it once it has chosen.
_author_engine = "claude"


def _static_engine(purpose: str) -> tuple[str, bool]:
    """Return the engine a role prefers, and whether policy pins it.

    `AGENT_FACTORY_<PURPOSE>_ENGINE` (set from the profile's policy) is a pin. Without one, a QA judge
    defaults to Codex when it is deployed (a different engine from the Claude author), and the builder
    side (author, delegates, planner) stays on Claude: load is balanced by role, not drained onto one
    engine (owner, inbox 038).
    """
    key = re.sub(r"[^A-Z0-9]", "_", (purpose or "").upper())
    choice = _profile.normalize_engine(_policy.read(f"{key}_ENGINE"))
    if choice not in ("claude", "codex", "gemini") and purpose in _QA_ROLES:
        choice = _profile.normalize_engine(_policy.read("JUDGE_ENGINE"))  # every judge at once
    if choice == "gemini":
        return choice, True
    if choice in ("claude", "codex"):
        return (
            (choice, True) if choice == "claude" or _session_config._codex_deployed() else ("claude", False)
        )
    if _session_config._codex_deployed() and purpose in _QA_ROLES and _qa_differs():
        return "codex", False
    return "claude", False


def _qa_differs() -> bool:
    differs: bool = _policy.read("QA_DIFFERENT_ENGINE", "true").lower() == "true"
    return differs


def _engine_for(purpose: str) -> str:
    """Return the static choice for `purpose`: the engine the router keeps unless it is limited."""
    return _static_engine(purpose)[0]


def _engine_exhausted(engine: str) -> bool:
    """Return the meter says `engine` cannot take a call now. False when it is unknown."""
    return bool(_meters) and _router.exhausted(_child_meter(engine), time.time())


def _child_meter(engine: str) -> _meter.Meter | None:
    """Return the latest meter for the credential a child on `engine` will use."""
    if not _meters:
        return None
    if engine == "claude":
        return _meters.readings.get(_session_config._claude_account())
    return _meters.latest.get(engine)


def _record_route(decision: _router.Decision, timeline: _timeline._Timeline | None) -> None:
    """Log a decision as a timeline row and keep its machine-readable record."""
    _session_config._routes.append(decision.record())
    del _session_config._routes[: max(0, len(_session_config._routes) - _ROUTES_KEEP)]
    if timeline:
        timeline.row("🔀", decision.row())
    else:
        _timeline._log_line(f"[router] {decision.row()}")


def _route(
    purpose: str,
    timeline: _timeline._Timeline | None,
    *,
    pin: str = "",
    exclude: tuple[str, ...] = (),
    setting: Callable[[str], tuple[str, str]] | None = None,
) -> _router.Decision:
    """Ask the router for `purpose`'s engine from the supervisor's meters, and log the decision.

    A QA judge prefers any engine but the author's. `exclude` is engines that just refused this call.
    `setting(engine)` applies and returns the (model, effort) the call will use there, so the record
    carries them.
    """
    static, pinned = _static_engine(purpose)
    # The builder roles take their pin, and whether it is hard, from `_pins`; the rest keep the run-wide flag.
    hard = _hard_pins
    if role_pin := {"author": _pins.author_pin, "delegate": _pins.delegate_pin}.get(purpose):
        found = role_pin()
        pin, hard = pin or found.engine, found.hard
    available = _author_engines()
    decision = _router.route(
        purpose,
        {e: _child_meter(e) for e in available} if _meters else {},
        available=available,
        now=time.time(),
        preferred=pin or static,
        pin=pin or (static if pinned else ""),
        hard_pin=hard,
        builders=(_author_engine,) if purpose in _QA_ROLES and _qa_differs() else (),
        exclude=exclude,
    )
    if decision.probe:
        assert decision.engine is not None  # a probe is a chosen engine
        claim_probe(decision.engine)
    if setting and not decision.deferred:
        assert decision.engine is not None  # not deferred
        model, effort = setting(decision.engine)
        decision = replace(decision, model=model, effort=effort)
    _record_route(decision, timeline)
    return decision


def _deferred(decision: _router.Decision) -> _router.RouterDeferred:
    # The limit mark is what `_one_judge` and the review loop already wait on.
    return _router.RouterDeferred(
        f"{USAGE_LIMIT_MARK} {decision.row()}", retry_at=decision.retry_at, probe_at=decision.probe_at
    )


def _delegation_engine(timeline: _timeline._Timeline) -> Callable[[], Awaitable[str]]:
    """Return the `Delegations` engine callable: routes each delegation as it starts."""

    async def engine() -> str:
        await _read_meters(timeline)
        decision = _route(
            "delegate",
            timeline,
            setting=lambda target: (
                _policy.resolve_codex("delegate")
                if target == "codex"
                else _policy.resolve_gemini("delegate")
                if target == "gemini"
                else _policy.DEFAULTS["author"]
            ),
        )
        if decision.deferred:
            raise _deferred(decision)
        assert decision.engine is not None  # not deferred
        engine_name: str = decision.engine
        return engine_name

    return engine


#: How long a Codex token that failed to authenticate stays out of routing. Only a new token mends it
#: (a person replaces the `[secrets] codex_token` secret); long enough that nothing retries the dead one.
_CODEX_BROKEN_S = 6 * 3600.0
_CODEX_LOGIN_UNUSABLE = "codex login unusable"


def _note_codex_broken(reason: str = "") -> None:
    """Record the Codex token as unusable, so routers and delegates stop choosing it."""
    if _meters:
        _meters.note_limit(
            "codex", time.time() + _CODEX_BROKEN_S, _limit_account("codex"), error=_CODEX_LOGIN_UNUSABLE
        )
    _timeline._log_line(f"[meter] {_CODEX_LOGIN_UNUSABLE}: {reason[:200]}", err=True)


def _note_engine_limit(engine: str, refusal: str) -> None:
    """Remember a refusal's reset time so later calls can route around the limit."""
    if engine == "codex" and _CODEX_LOGIN_UNUSABLE in refusal:
        _note_codex_broken(refusal)
        return
    if _meters:
        until = _refusal_until(refusal)
        if until is None:
            _timeline._log_line(f"[meter] {_unknown_reset_note(engine, refusal)}")
        _meters.note_limit(
            engine, until or time.time() + _session_config.LIMIT_RETRY_S, _limit_account(engine)
        )


def _unknown_reset_note(engine: str, text: str) -> str:
    """Say the reset is not known, so a 30-minute poll is not mistaken for the real limit."""
    minutes = round(_session_config.LIMIT_RETRY_S / 60)
    shown = f' ("{" ".join(text.split())[:120]}")' if text.strip() else ""
    return f"{engine} reset time unknown{shown}; retrying after {minutes} minutes"


def _limit_account(engine: str) -> str:
    """Return the account a child's refusal on `engine` belongs to; empty keeps the engine-wide record.

    Codex's is the login this pod runs on, as its usage reading names it (`_session_config._codex_account`),
    reading or not: every slot has its own login, so a limit must meet only a clear on the same one.
    """
    if engine == "claude":
        return _session_config._claude_account()
    return (
        _session_config._codex_account() if engine == "codex" and _session_config.CODEX_TOKEN_SECRET else ""
    )


def _same_limit_notice(text: str, earlier: str) -> bool:
    """Whether `text` is the notice already seen, allowing for a redraw that cut or garbled it."""
    return text == earlier or bool(
        text
        and earlier
        and (
            text.startswith(earlier)
            or earlier.startswith(text)
            or difflib.SequenceMatcher(None, text, earlier).ratio() >= 0.95
        )
    )


def _note_session_limit(
    reset_at: float | None,
    timeline: _timeline._Timeline,
    codex_meter: _meter.Meter | None = None,
    text: str = "",
) -> None:
    """Record a refusal of the headless session's own credential as a meter.

    Without a usage endpoint for setup-tokens nothing else reads this account, so slots and the
    router would never learn that the credential is exhausted. A Codex author's refusal is recorded
    as a child's is, on top of the rate limits its last turn reported (`codex_meter`). `reset_at` is a
    fresh future reset or None; with none, the refusal is remembered for `LIMIT_RETRY_S` and the row
    quotes `text`, the notice that gave no usable time.
    """
    if _author_engine == "codex":
        if not _meters:
            return
        try:
            if codex_meter is not None:
                _meters.update(codex_meter)
                blocking_resets = [
                    at
                    for pct, at in (
                        (codex_meter.five_hour_pct, codex_meter.five_hour_resets_at),
                        (codex_meter.weekly_pct, codex_meter.weekly_resets_at),
                    )
                    if pct is not None and pct >= 100 and at is not None and at > time.time()
                ]
                reset_at = reset_at or (max(blocking_resets) if blocking_resets else None)
            if reset_at is None:
                timeline.row("⏳", _unknown_reset_note("codex", text))
            _meters.note_limit(
                "codex", reset_at or time.time() + _session_config.LIMIT_RETRY_S, _limit_account("codex")
            )
            _show_meter(_meters, _meters.latest["codex"], timeline)
        except _METER_ERRORS as exc:  # meters must not fail the work
            _timeline._log_line(f"[meter] {type(exc).__name__}", err=True)
        return
    if not _meters or not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip():
        return
    account = _session_config._claude_account()
    try:
        if reset_at is None:
            timeline.row("⏳", _unknown_reset_note("claude", text))
        _meters.note_limit("claude", reset_at or time.time() + _session_config.LIMIT_RETRY_S, account)
        _show_meter(_meters, _meters.readings[account], timeline)
    except _METER_ERRORS as exc:  # meters must not fail the work
        _timeline._log_line(f"[meter] {type(exc).__name__}", err=True)


def _ingest_subagent_usage(
    text: str,
    purpose: str,
    round_: int,
    timeline: _timeline._Timeline | None,
    *,
    engine: str = "",
    effort: str = "",
    call_id: str = "",
    started: float | None = None,
    action_started_at: float | None = None,
) -> str:
    """Record what a sub-agent's result carries.

    `started` is when its call began; `action_started_at`, for a result read later (a child's report, a
    reattached delegate), is when it ran: that tells a stale refusal from a new one.
    """
    clean, rec = _split_usage(text)
    rec.pop("verdict_followup", None)  # read by `_call_reviewer`; not a usage field
    route = rec.pop("route", None)
    for decision in rec.pop("routes", None) or [route]:
        _ingest_route(decision, timeline)
    refusals = rec.pop("refusals", {})
    # Only a call whose start is known proves a limit over: a report re-read later (a failed child, one from
    # before a restart) would clear a limit noted after it began.
    if started is not None and (answered := engine or rec.get("engine", "")) not in refusals:
        note_success(answered, started)
    for refused, until in refusals.items():
        # A report re-read after a clear is old news when its call ran before the clear: noting it now would
        # date it after the clear and bring the cleared limit back. A live refusal reaches the meters by
        # `_note_engine_limit`. A report that says nothing about when it ran counts as old after any clear.
        if _meters and (
            started is not None
            or not _meters.cleared_since(refused, _limit_account(refused), action_started_at)
        ):
            _meters.note_limit(refused, until, _limit_account(refused))
    # After the refusals: a dead login's record replaces the plain limit noted for the same engine.
    if "codex" in rec.pop("unusable", []):
        _note_codex_broken(f"a sub-agent ({purpose}) could not authenticate")
    limits = rec.pop("rate_limits", None)
    if _meters and isinstance(limits, dict):
        # Codex's own rate-limit report from the call: the cheapest reading there is.
        try:
            meter = _meter.Meter.from_dict(cast("_meter.MeterData", limits))
            _timeline._log_line(f"[meter] {_meters.update(meter)}")
            _show_meter(_meters, meter, timeline)
        except (_meter.MeterError, OSError, ValueError, TypeError) as exc:  # meters must not fail a call
            _timeline._log_line(f"[meter] {type(exc).__name__}", err=True)
    if rec:
        rec.setdefault("engine", engine)
        rec.setdefault("effort", effort)
    if call_id:
        rec["call_id"] = call_id
    # A replayed call (same call id) is neither counted nor shown again.
    if _record_usage(purpose or "subagent", round_, rec) and rec.get("engine") == "gemini" and timeline:
        from . import _gemini_turns  # imported here: _gemini_turns imports this module

        timeline.row("🤖", _gemini_turns.format_summary_row(purpose or "subagent", rec))
    return clean


def read_action_start(action: Any) -> float | None:
    """Return when a remote action began (Unix time), None if it does not say."""
    started: Any = getattr(action, "start_time", None)
    return started.timestamp() if hasattr(started, "timestamp") else None


#: A sub-agent turned away by the usage limit says so in its result (HTTP 429). Marked so the
#: supervisor waits for the reset instead of asking a human (seen in a past run).
USAGE_LIMIT_MARK = "USAGE_LIMIT:"


def _reset_at(text: str, now: float | None = None) -> float | None:
    """Unix time the limit in `text` reopens, judged at `now`; None if the text does not say.

    A stale notice (its time has passed) returns that past time, so a caller can tell "already reset"
    from "unknown".
    """
    reset = _limit_reset.parse_reset(text or "", time.time() if now is None else now)
    return reset.at if reset else None


def _redraw_passed(proc: Any) -> bool:
    """Whether a redraw of a notice already handled names a reset that has passed.

    The structured session's reset is a number (`limit_reset_at`). A TUI notice is judged on the bare reset
    text, with no limit kind: a weekly notice's 24-hour reading of a bare clock time (`_limit_reset`) would
    turn the reset that already came into the same time tomorrow, and the supervisor would start a false
    day-long episode on a redraw of a notice it has just resumed from.
    """
    structured = getattr(proc, "limit_reset_at", None)
    reset = float(structured) if structured is not None else _reset_at(getattr(proc, "limit_text", ""))
    return reset is not None and reset <= time.time()


def session_reset_at(proc: Any) -> float | None:
    """Unix time the refusal `proc` last hit reopens; None if it does not say.

    The structured session reports it (`limit_reset_at`, from the `rate_limit_event`'s `resetsAt`); only the
    TUI fallback has to read it out of the notice's text, with its kind (`compose_limit_notice`).
    """
    structured = getattr(proc, "limit_reset_at", None)
    if structured is not None:
        return float(structured)
    return _reset_at(compose_limit_notice(proc))


def session_refusal_until(proc: Any) -> float | None:
    """`_refusal_until` for the refusal `proc` last hit: its reset if still ahead, else None."""
    structured = getattr(proc, "limit_reset_at", None)
    if structured is not None:
        return float(structured) if structured > time.time() else None
    return _refusal_until(compose_limit_notice(proc), getattr(proc, "limit_seen_wall", None))


def _refusal_until(text: str, observed_at: float | None = None) -> float | None:
    """Return the future reset to record for a fresh refusal; None when unknown or stale (callers fall back).

    Goes through `_reset_at`, which tests stub to None.
    """
    at = _reset_at(text, observed_at)
    return at if at is not None and at > time.time() else None


def _keep_later_reset(text: str, known: float | None) -> float | None:
    """Return the later of a reset already known (headers, meter) and a future one `text` names.

    A notice's clock time never shortens what the headers said: a stale "resets 2:50am" beside a weekly
    reset five days out keeps the five days.
    """
    said = _refusal_until(text)
    return max(known, said) if known and said else known or said


def _author_engines() -> tuple[str, ...]:
    """Return the engines this slot holds a credential for, Claude first.

    Read from what the pod was given, so a slot without `AGENT_FACTORY_CODEX_TOKEN_SECRET` is never
    offered Codex, nor one without a `[gemini]` credential Gemini.
    """
    claude = (
        os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
        or _names.getenv("AGENT_FACTORY_CLAUDE_TOKEN_SECRET", "").strip()
    )
    return (
        *(("claude",) if claude else ()),
        *(("codex",) if _session_config._codex_deployed() else ()),
        *(("gemini",) if _session_config._gemini_deployed() else ()),
    )
