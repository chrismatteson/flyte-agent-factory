"""What one `agy` turn reports about itself: the model that ran, its time, turns and tokens.

The figures go four places: a timeline row per turn, `gemini-turns.jsonl` beside the process's journal, the
coordinator's own `author@0` ledger record (`_gemini.GeminiAdapter`), and (for a worker) the usage trailer the
other engines' workers return. A failed turn carries what `agy` said went wrong (`agy_response`) in each of
them; a failed worker puts its trailer on the error it raises, and `agent.subagent` reports it to the parent
so the call is still counted. `agy` echoes `--model` in its `init`
event and nothing else says which model ran, so a turn that set no model reports none; that is recorded as
such and never filled in with the requested name.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import _timeline, _usage
from ._bridge import redact_tokens

NOT_REPORTED = "model not reported by agy"
AGY_DEFAULT = "agy default"

#: How much of what `agy` said a record keeps: enough for a rejection message, not a pasted stack trace.
_RESPONSE_CHARS = 500

#: `result.usage` keys (headless docs), kept under their own names in the record.
_TOKENS = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")


def _read_number(value: object) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def find_reported_model(docs: list[object], result: dict[str, Any]) -> str:
    """Return the model `agy` reports (`init.model`, or `model` in the result), or "" when it reports none."""
    candidates: list[object] = [result.get("model")]
    for doc in docs:
        if isinstance(doc, dict) and doc.get("event") == "init" and isinstance(doc.get("init"), dict):
            candidates.insert(0, doc["init"].get("model"))
    return next((c.strip() for c in candidates if isinstance(c, str) and c.strip()), "")


def clean_response(text: str) -> str:
    """Return what `agy` said as one bounded line with credential-shaped text masked.

    Done when the record is built: the jsonl and the ledger do not pass through `_timeline.row`.
    """
    return redact_tokens(" ".join(text.split()))[:_RESPONSE_CHARS]


def build_record(
    docs: list[object], result: dict[str, Any], *, requested: str, thinking: str, agy_response: str = ""
) -> dict[str, Any]:
    """Return one turn's record from its parsed stream (`result` is the final result event's payload).

    `agy_response` is what `agy` said went wrong; the caller passes "" for a turn that succeeded.
    """
    raw_usage = result.get("usage")
    usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    return {
        "requested_model": requested,
        "reported_model": find_reported_model(docs, result),
        "thinking": thinking,
        "status": str(result.get("status") or ""),
        "agy_response": clean_response(agy_response),
        "duration_seconds": _read_number(result.get("duration_seconds")),
        "num_turns": int(_read_number(result.get("num_turns"))),
        "usage": {k: int(_read_number(usage.get(k))) for k in _TOKENS},
    }


def describe_model(requested: list[str], reported: list[str]) -> str:
    """Return how a turn's (or a worker's) models read in a row; both lists hold real names only.

    `MODEL MISMATCH` only when one name was requested, one reported, and they differ.
    """
    asked = ", ".join(requested) or AGY_DEFAULT
    if not reported:
        return f"{NOT_REPORTED} (requested: {asked})"
    if len(requested) == 1 and len(reported) == 1:
        if requested != reported:
            return f"MODEL MISMATCH: requested {requested[0]}, agy reported {reported[0]}"
        return reported[0]
    return f"requested {asked}; agy reported {', '.join(reported)}"


def _describe_figures(
    thinking: str,
    seconds: float,
    turns: int,
    tokens: dict[str, int],
    status: str = "SUCCESS",
    agy_response: str = "",
) -> str:
    """Return the part of a row after the model, shared by the coordinator's and the worker's rows."""
    failed = f"; status {status or 'none'}" if status != "SUCCESS" else ""
    said = f"; agy said: {agy_response}" if agy_response else ""
    return (
        f"{failed}; thinking {thinking or AGY_DEFAULT}; {seconds:.1f}s, {turns} turns; "
        f"tokens in {tokens['input']} out {tokens['output']} thinking {tokens['thinking']} "
        f"cached {tokens['cached']}{said}"
    )


def format_row(rec: dict[str, Any]) -> str:
    """Return the timeline row for a turn, showing a model mismatch or a failed status."""
    requested, reported = rec["requested_model"], rec["reported_model"]
    u = rec["usage"]
    tokens = {
        "input": u["input_tokens"],
        "output": u["output_tokens"],
        "thinking": u["thinking_tokens"],
        "cached": u["cache_read_tokens"],
    }
    model = describe_model([requested] if requested else [], [reported] if reported else [])
    return (
        "gemini turn: "
        + model
        + _describe_figures(
            rec["thinking"],
            rec["duration_seconds"],
            rec["num_turns"],
            tokens,
            rec["status"],
            rec["agy_response"],
        )
    )


def append(path: Path, rec: dict[str, Any]) -> None:
    """Add a turn to the ledger; a ledger that cannot be written must not fail the turn."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as out:
            out.write(json.dumps(rec) + "\n")
    except OSError as exc:
        _timeline._log_line(f"[usage] gemini turn not recorded: {type(exc).__name__}", err=True)


def build_usage_record(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Return turns in the shape `_usage._record_usage` reads, or {} when they carry nothing to add."""
    total = {k: sum(r["usage"][k] for r in records) for k in _TOKENS}
    failed = [r for r in records if r["status"] != "SUCCESS"]
    # A stream that reported neither tokens nor a model has nothing to add to the usage report, unless the
    # turn failed: that call still happened and its reason is what the parent needs.
    if not any(total.values()) and not any(r["reported_model"] for r in records) and not failed:
        return {}
    return {
        # Only a failed turn carries these; a successful call's record keeps its shape.
        **({"status": failed[-1]["status"], "agy_response": failed[-1]["agy_response"]} if failed else {}),
        "input_tokens": total["input_tokens"],
        "output_tokens": total["output_tokens"],
        "cache_read_input_tokens": total["cache_read_tokens"],
        "cache_creation_input_tokens": 0,
        "thinking_tokens": total["thinking_tokens"],
        "cost_usd": 0.0,
        "models": sorted({r["reported_model"] or NOT_REPORTED for r in records}),
        "requested_models": sorted({r["requested_model"] or AGY_DEFAULT for r in records}),
        "engine": "gemini",
        "effort": records[-1]["thinking"],
        "turns": sum(r["num_turns"] for r in records),
        "duration_seconds": sum(r["duration_seconds"] for r in records),
    }


def format_trailer(records: list[dict[str, Any]]) -> str:
    """Return the usage trailer for a worker's turns, in the shape `_usage._record_usage` reads."""
    rec = build_usage_record(records)
    return f"{_usage._USAGE_MARK}{json.dumps(rec)}-->" if rec else ""


def format_summary_row(purpose: str, rec: dict[str, Any]) -> str:
    """Return the timeline row for a worker's trailer; its figures read as a coordinator turn's do."""
    # The trailer keeps the sentinels (ledger rows are keyed on them); only real names are compared.
    requested = [m for m in rec.get("requested_models", []) if m != AGY_DEFAULT]
    reported = [m for m in rec.get("models", []) if m != NOT_REPORTED]
    tokens = {
        "input": int(rec.get("input_tokens") or 0),
        "output": int(rec.get("output_tokens") or 0),
        "thinking": int(rec.get("thinking_tokens") or 0),
        "cached": int(rec.get("cache_read_input_tokens") or 0),
    }
    return (
        f"gemini {purpose}: "
        + describe_model(requested, reported)
        + _describe_figures(
            rec.get("effort") or "",
            float(rec.get("duration_seconds") or 0),
            int(rec.get("turns") or 0),
            tokens,
            str(rec.get("status") or "SUCCESS"),
            str(rec.get("agy_response") or ""),
        )
    )
