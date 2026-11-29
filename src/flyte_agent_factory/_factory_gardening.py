"""How a queued gardening launch ranks: its priority read from Flyte, the factory's state and GitHub."""

from __future__ import annotations

import os
import time
from datetime import timezone
from typing import cast

from flyte import remote

from flyte_agent_factory import _deploy, _factory_base, _gardening, _github, _queue
from flyte_agent_factory._errors import REMOTE_ERRORS


def _ended_at(run: remote.Run) -> float | None:
    """When a terminal run ended, as a timestamp; None while it has not."""
    status = run.pb2.action.status
    if not status.HasField("end_time"):
        return None
    return cast(float, status.end_time.ToDatetime().replace(tzinfo=timezone.utc).timestamp())


def _gardening_targets() -> list[_gardening.Target] | None:
    """Return the owner's targets from the workspace's default branch, or None when they cannot be read.

    A workspace without `gardening.toml` has no targets: gardening is opt-in.
    """
    profile = _factory_base.PROFILE
    if not (profile.github.configured and _deploy.GITHUB_KEY_ENV in os.environ and profile.repo):
        return None
    app = _github.GithubApp(
        profile.github.app_id, os.environ[_deploy.GITHUB_KEY_ENV], permissions=_github.CONTENTS_READ
    )
    try:
        text = app.read_file(_github.parse_repo(profile.repo), _gardening.FILE)
    except _github.GithubError as exc:
        if exc.status == 404:
            return []
        raise
    return _gardening.parse(text, profile.repos)


def gardening_decision(now: float | None = None) -> tuple[str, list[str]]:
    """How a queued gardening launch ranks now (`_gardening.priority`), read from Flyte, state and GitHub."""
    now = time.time() if now is None else now
    runs = [
        ended
        for run in _factory_base._labelled_runs(_gardening.NAME, limit=50)
        if _factory_base._phase(run) == "SUCCEEDED" and (ended := _ended_at(run)) is not None
    ]
    open_issues = 0
    if (
        _factory_base.PROFILE.github.configured
        and _deploy.GITHUB_KEY_ENV in os.environ
        and _factory_base.PROFILE.repo
    ):
        app = _github.GithubApp(
            _factory_base.PROFILE.github.app_id,
            os.environ[_deploy.GITHUB_KEY_ENV],
            permissions=_github.ISSUES_READ,
        )
        open_issues = len(app.open_issues(_github.parse_repo(_factory_base.PROFILE.repo), _gardening.LABEL))
    regression = _gardening.regressed(_gardening.read_counts())
    # With the targets unknown, a reserved slot could go to a launch that has nothing to tend.
    try:
        targets = _gardening_targets()
    except (*REMOTE_ERRORS, _github.GithubError) as exc:
        return "low", [f"gardening targets unknown: {type(exc).__name__}: {exc}"]
    if targets is None:
        return "low", ["gardening targets unknown: GitHub or the workspace repository is not configured"]
    return _gardening.priority(
        now, runs, regression, open_issues, _factory_base.PROFILE.gardening, len(targets)
    )


def effective_priority(request: _queue.Request) -> str:
    """Return the priority `request` is admitted by: its own, except a low gardening launch may rise."""
    if request.priority != "low" or request.name != _gardening.NAME:
        return request.priority
    try:
        return gardening_decision()[0]
    except (*REMOTE_ERRORS, _github.GithubError) as exc:  # unknown is the quiet case: stay low
        print(f"[queue] gardening priority unavailable, staying low: {type(exc).__name__}: {exc}", flush=True)
        return "low"


def gardening_status() -> str:
    """Return the overview line for a waiting gardening launch, or "" when none waits."""
    if not any(e.name == _gardening.NAME for e in _queue.pending(_factory_base.queue_root())):
        return ""
    try:
        return _gardening.describe(*gardening_decision())
    except (*REMOTE_ERRORS, _github.GithubError) as exc:
        return f"gardening: priority unknown ({type(exc).__name__})"
