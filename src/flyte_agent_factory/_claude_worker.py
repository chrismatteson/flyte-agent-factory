"""Run a delegated Claude worker."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from . import _auth, _policy, _seal_subagent, _session_config, _session_setup, _subagent_run, _unprivileged
from ._auth import mark_trusted, write_settings


async def run(
    *,
    work: Path,
    base: Path,
    bridge_dir: Path,
    brief: str,
    sealed: Any,
    role: str,
    model: str,
    effort: str,
    answer_only: bool,
    verdict_followup: bool,
    max_turns: int,
    partial_base: str,
) -> str:
    config_dir = sealed.config_dir("claude") if sealed else base / "claude"
    if not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip():
        raise RuntimeError("no Claude setup-token available for the sub-agent ([secrets] claude_token)")
    jail = await sealed.open("claude", config_dir) if sealed else None
    write_settings(
        config_dir, hold_dialogs=False, extra=_seal_subagent.claude_settings(jail) if jail else None
    )
    mark_trusted(config_dir, work)

    _session_setup._write_managed_block(
        work / "CLAUDE.md", _subagent_run._subagent_memory(answer_only=answer_only)
    )
    roles = _session_setup._seed_team(work)

    argv = [
        "claude",
        "-p",
        (
            f"Read {_session_config._BRIEF_FILE} and carry it out. "
            "Your final message is your entire answer: "
            "nothing you write to files is kept, so put everything the brief asks for in it."
            if answer_only
            else f"Read {_session_config._BRIEF_FILE} and carry it out. "
            "Finish with a short report of what you did."
        ),
        "--output-format",
        "stream-json",
        "--verbose",
        *_policy.argv(_policy.Setting(model, effort)),
        "--max-turns",
        str(max_turns),
        # Nothing here can answer a permission prompt, and a stalled sub-agent
        # burns its parent's wall clock. `ask-human` is the escape hatch.
        "--permission-mode",
        "bypassPermissions",
    ]
    if role:
        if role not in roles:
            raise ValueError(f"unknown role {role!r}; available: {', '.join(sorted(roles))}")
        argv += ["--agent", role]

    env = {
        **_session_setup._session_env(_session_setup._export_runtime_env()),
        "CLAUDE_CONFIG_DIR": str(config_dir),
        "AGENT_FACTORY_WORKSPACE": str(work),
        "AGENT_FACTORY_BRIDGE_DIR": str(bridge_dir),
        **(jail.env if jail else {}),
    }

    async with _subagent_run._worker_bridge(work, bridge_dir, brief):
        if jail:
            # In the role's pod, with its key and no token descriptor: the relay holds the token.
            proc = await jail.spawn(
                "a Claude Code sub-agent", argv, cwd=str(work), env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )  # fmt: skip
        else:
            # The setup-token goes in through a pipe: the sub-agent's Bash calls can print its env.
            with _auth.token_fd(env, os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()) as (
                child_env,
                pass_fds,
            ):
                proc = await _unprivileged.spawn(
                    "a Claude Code sub-agent",
                    *argv,
                    cwd=str(work),
                    env=child_env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    pass_fds=pass_fds,
                )
        raw, err = await proc.communicate()
        if sealed:
            sealed.exit_code = proc.returncode
    summary = await _subagent_run._claude_summary(
        raw,
        err,
        proc.returncode,
        work,
        argv,
        env,
        brief=brief,
        role=role,
        model=model,
        effort=effort,
        max_turns=max_turns,
        answer_only=answer_only,
        partial_base=partial_base,
        jail=jail,
        verdict_followup=verdict_followup,
    )
    return summary
