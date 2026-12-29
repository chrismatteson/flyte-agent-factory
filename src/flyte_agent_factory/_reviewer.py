"""Calling a reviewer sub-agent: the routed, bounded attempt and the errors a review round can end in."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import flyte
import flyte.errors
from flyte.io import Dir

from flyte_agent_factory import (
    _policy,
    _roles,
    _seal_pod_spec,
    _seal_role,
    _session_config,
    _timeline,
    _union_identity,
    _usage,
)
from flyte_agent_factory._errors import REMOTE_ERRORS

#: How long a reviewer may wait to be placed before it is moved to on-demand, and
#: then given up on. In a past run three reviewers sat in WAITING_FOR_RESOURCES
#: for over twenty minutes (25 placement attempts) and the run, which only
#: learns of a reviewer by its result, sat "idle" with a finished project.
_REVIEWER_QUEUE_BOUND = timedelta(minutes=5)


async def _call_reviewer(
    purpose: str = "",
    round_: int = 0,
    timeline: _timeline._Timeline | None = None,
    on_engine: Callable[[str, str], object] | None = None,
    on_setting: Callable[[str, str, str], object] | None = None,
    on_followup: Callable[[str], object] | None = None,
    **kwargs: Any,
) -> tuple[str, Dir]:
    """Return a sub-agent call, metered under `purpose` (judge name, planner, arbiter, contract).

    Codex is the second engine: a role can be put on it outright (`_engine_for`), and a call
    the Claude account refuses with its usage limit is retried there before anyone waits --
    a separate meter keeps review moving through a Claude limit.

    `on_engine(engine, label)` and `on_setting(engine, model, effort)` are told what each call is about to
    run on, the second as separate values; a call that moves to the other engine reports again.
    `on_followup(result)` is told what a `verdict_followup=True` call's same-session follow-up did
    (`recovered` or `failed: <why>`); it is not called when none ran.
    """
    engine = kwargs.pop("engine", None)
    # A pre-routed Codex delegation passes Codex settings, which cannot run on Claude.
    claude_setting: dict[str, Any] = (
        {} if engine in ("codex", "gemini") else {k: kwargs[k] for k in ("model", "effort") if k in kwargs}
    )
    # A role whose static engine is Claude keeps its Claude effort when the router moves it to Codex.
    preferred_engine = engine or _usage._engine_for(purpose)

    def settle(target: str) -> tuple[str, str]:
        """Point the call at `target` with that engine's model and effort; returns them."""
        nonlocal engine
        engine = target
        if target == "codex":
            setting = _policy.resolve_codex(
                purpose,
                claude_effort=kwargs.get("effort", "") if preferred_engine != "codex" else "",
                warn=timeline.row if timeline else lambda icon, message: _timeline._log_line(message),
            )
            kwargs.update(model=setting.model, effort=setting.effort)
        elif target == "gemini":
            setting = _policy.resolve_gemini(purpose)
            kwargs.update(model=setting.model, effort=setting.effort)
        else:
            for k in ("model", "effort"):
                kwargs.pop(k, None)
            kwargs.update(model=_policy.DEFAULTS["author"].model, effort=_policy.DEFAULTS["author"].effort)
            kwargs.update(claude_setting)
        return kwargs.get("model", ""), kwargs.get("effort", "")

    def announce() -> None:
        model = kwargs.get("model", _policy.DEFAULTS["author"].model if engine == "claude" else "")
        if on_engine:
            on_engine(engine, f"{engine} {model or 'default'}/{kwargs.get('effort') or 'default'}")
        if on_setting:
            on_setting(engine, model or "", kwargs.get("effort") or "")
        if timeline:
            timeline.row(
                "🔧",
                f"{purpose or 'subagent'}: {engine} "
                f"{kwargs.get('model') or 'default'}/{kwargs.get('effort') or 'default'}",
            )

    if (
        engine
        and (engine != "gemini" or engine in _usage._author_engines())
        and (not _usage._engine_exhausted(engine) or _usage.holds_probe_grant(engine))
    ):
        # A delegation may have waited on its snapshot/upload since choosing this engine. One routed as
        # the engine's probe holds its claim, which makes the engine read exhausted: it makes that call.
        _usage.claim_probe(engine)
        if engine in ("codex", "gemini"):
            settle(engine)
    else:
        decision = _usage._route(purpose, timeline, pin=engine or "", setting=settle)
        if decision.deferred:
            raise _usage._deferred(decision)
    suffix = ""
    announce()
    started = _usage.read_wall_clock()
    try:
        text, out = await _call_sealed(purpose, engine, **kwargs)
    except REMOTE_ERRORS as e:  # what a failed sub-agent action raises
        limited = _usage.USAGE_LIMIT_MARK in str(e)
        # A cross-check is preferred, not required: when the other engine fails outright, the review
        # runs on the builder's engine instead of `_one_judge` retrying the failing one and ending
        # unreviewed. A limit goes through the router, whose reason says the same. A hard pin never moves.
        builder = _usage._author_engine
        cross_check = (
            purpose in _usage._QA_ROLES
            and _usage._qa_differs()
            and engine != builder
            # A Gemini call is always a pin (the router never picks it), and a pin is not re-run elsewhere.
            and engine != "gemini"
            and not _usage._hard_pins
        )
        if not limited and (
            not cross_check or builder not in _usage._author_engines() or _usage._engine_exhausted(builder)
        ):
            raise
        if limited:
            _usage._note_engine_limit(engine, str(e))
            # Ask again with the refusing engine out: the other one may be exhausted too, and a call to
            # an engine the router knows is full only burns a queue slot to be refused.
            refused = engine
            decision = _usage._route(purpose or "subagent", timeline, exclude=(refused,), setting=settle)
            if decision.deferred:
                raise _usage._deferred(decision) from e
            suffix = f"+{decision.engine}"
        else:
            message = f"{purpose}: cross-check unavailable: {engine} failing; reviewed on {builder}"
            if timeline:
                timeline.row("🔀", f"{message} ({type(e).__name__}: {e})")
            else:
                _timeline._log_line(f"[router] {message}")
            settle(builder)
            _usage.claim_probe(builder)  # the builder's engine may be due a re-check: this call is it
            suffix = f"+{builder}"
        announce()
        started = _usage.read_wall_clock()
        try:
            text, out = await _call_sealed(purpose, engine, **kwargs)
        except Exception as retry_error:
            if _usage.USAGE_LIMIT_MARK in str(retry_error):
                _usage._note_engine_limit(engine, str(retry_error))
            raise
    if suffix:
        purpose = f"{purpose or 'subagent'}{suffix}"
    if on_followup and (followup := _usage._split_usage(text)[1].get("verdict_followup")):
        on_followup(str(followup))
    clean = _usage._ingest_subagent_usage(
        text,
        purpose or kwargs.get("role") or "subagent",
        round_,
        timeline,
        engine=engine,
        effort=kwargs.get("effort", ""),
        started=started,
    )
    return clean, out


#: The `subagent` task. It has to stay in agent.py (its module path is its registered identity) and
#: this module cannot import agent, so agent.py sets this right after defining the task.
subagent_task: Any = None


async def _call_sealed(purpose: str, engine: str, **kwargs: Any) -> tuple[str, Dir]:
    """Run one routed sub-agent call; in a sealed project, register its role first and merge its record after.

    The role is registered before the call and has no dir until its record is merged, so a call that fails,
    times out or is lost leaves a role the audit reports as incomplete. Each call is its own role: a retry
    on the other engine is a new sub-agent run.
    """
    spec = _session_config._seal
    if spec is None:
        return await _call_reviewer_raw(
            engine=engine, routed=True, action=_roles.action_name(purpose), **kwargs
        )
    root = _session_config.SEAL_RECORD
    role_id = _seal_role.register_subagent(spec, root, _seal_role.kind_for(purpose), engine)
    text, out = await _call_reviewer_raw(
        engine=engine,
        routed=True,
        action=_roles.action_name(purpose),
        seal=spec.to_json(),
        seal_role=role_id,
        **kwargs,
    )
    await merge_record(out, root)
    return text, out


async def merge_record(out: Dir, root: Path) -> None:
    """Download only the `.seal-record/` part of a sub-agent's returned `Dir` and merge it into `root`."""
    with tempfile.TemporaryDirectory(prefix="seal-bundle-") as tmp:
        await _seal_role.fetch_bundle(out, Path(tmp))
        _seal_role.merge_result(Path(tmp), root)


async def _call_reviewer_raw(action: str = _roles.SUBAGENT_ACTION, **kwargs: Any) -> tuple[str, Dir]:
    """Run the reviewer sub-agent as an action named `action`: spot first, bounded; then on-demand, bounded.

    `action` is only the console's display name (`short_name`, `_roles.action_name`): the task, its
    environment, image, secrets and resources are the one `subagent` task's whatever the role.

    Spot is cheaper and a separate pool, so it is tried first -- but an unplaceable
    action is neither a failure nor progress, so each attempt carries a queue
    bound and a miss falls through to the other pool. A second miss raises, which
    `_one_judge` retries and, if every reviewer misses, turns into ReviewUnavailable.
    """
    bound = flyte.Timeout(max_queued_time=_REVIEWER_QUEUE_BOUND)
    # A sealed call's harness hosts the relay its role pod dials; the pod label is what the policy admits.
    relay: dict[str, Any] = {
        "pod_template": _seal_pod_spec.build_relay_template(
            _seal_pod_spec.build_shape_from_profile(_session_config._PROFILE)
        )
    }
    sealed = relay if kwargs.get("seal") else {}
    with _union_identity.denied("submitting a reviewer"):
        try:
            spot = subagent_task.override(short_name=action, interruptible=True, timeout=bound, **sealed)
            return await spot.aio(**kwargs)  # type: ignore[no-any-return]  # Flyte's `.aio` is untyped
        except flyte.errors.MaxQueuedTimeExceededError:
            on_demand = subagent_task.override(
                short_name=action, interruptible=False, timeout=bound, **sealed
            )
            return await on_demand.aio(**kwargs)  # type: ignore[no-any-return]  # as above


#: Every failing judge's findings, every round: (round, judge, findings). Shown to
#: all judges, so one cannot fail what another required without saying so.
_review_ledger: list[tuple[int, str, str]] = []
_LEDGER_ITEM_CHARS = 1500
_LEDGER_CHARS = 9000


def _earlier_requirements(judge: str, round_: int) -> str:
    """Earlier rounds' findings from every judge, minus this judge's last round (shown separately).

    Newest first, so a cap drops the oldest rounds rather than the ones being fixed now.
    """
    parts: list[str] = []
    used = 0
    for r, who, findings in reversed(_review_ledger):
        if r >= round_ or (r == round_ - 1 and who == judge):
            continue
        # Head and verdict tail: the blocking finding is at the start of a report, the verdict at its end.
        text = findings.strip()
        if len(text) > _LEDGER_ITEM_CHARS:
            text = text[: _LEDGER_ITEM_CHARS - 300] + "\n[...]\n" + text[-300:]
        item = f"### Round {r}, {who} reviewer\n\n{text}"
        if used + len(item) > _LEDGER_CHARS:
            parts.append("(older rounds omitted)")
            break
        parts.append(item)
        used += len(item)
    return "\n\n".join(parts)


#: What a sub-agent returns when it ended without a final message: no plan, no verdict.
_NO_FINAL_MESSAGE = "(the sub-agent produced no final message)"


class ReviewUnavailable(Exception):
    """No reviewer examined the work. Not a pass, not a fail, not the author's fault."""


class ReviewIncomplete(ReviewUnavailable):
    """Some required judge returned no verdict or could not run, and none failed: not a round.

    `missing` maps each such judge to why (`NO_VERDICT: no output`, `NOT_RUN: ...`). The verdicts the
    other judges returned on the same commit are kept (`_Timeline.carried`), so a re-run asks only these.
    """

    def __init__(self, missing: dict[str, str]) -> None:
        """Keep `missing`, judge -> reason, for the timeline and the re-run."""
        super().__init__(
            "review incomplete, no verdict from "
            + "; ".join(f"{j} ({why})" for j, why in sorted(missing.items()))
        )
        self.missing = dict(missing)


class ReviewLimited(ReviewUnavailable):
    """A required judge could not run because of a usage limit; the review re-runs after the reset.

    `retry_at` is the router's own time to ask again (unix seconds) when it deferred the call; otherwise
    None, and the supervisor reads the reset from `reset_text`. `probe_at` is the earlier time a remembered
    limit is due a re-check, if one is; the review waits until the earlier of the two. `missing` names the
    deferred judges; the verdicts the others returned are kept for the re-run, as for `ReviewIncomplete`.
    """

    def __init__(
        self,
        reset_text: str,
        retry_at: float | None = None,
        missing: dict[str, str] | None = None,
        probe_at: float | None = None,
    ) -> None:
        """Keep `reset_text`, when the usage limit lifts, as the account reports it (may be empty)."""
        super().__init__(f"the reviewers are on the usage limit ({reset_text or 'reset time not shown'})")
        self.reset_text = reset_text
        self.retry_at = retry_at
        self.probe_at = probe_at
        self.missing = dict(missing or {})
