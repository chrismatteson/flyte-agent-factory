"""A sealed project's author session: its role, its workspace clone and its task snapshot.

`project` calls `begin` once the author engine is chosen and `end` when the project ends. In between,
`_author` asks `role()` for the launcher to start the session through, `_session_setup` clones the
benchmark workspace through `clone_workspace` and places the task repo with `place_task_repo`, and the DONE
path calls `close_record` before review. Sub-agents are sealed separately (`_seal_role.register_subagent`).
"""

from __future__ import annotations

import logging
import shutil
import tempfile
from pathlib import Path
from typing import Any

import flyte.errors

from . import (
    _bridge,
    _gate_base,
    _git_https,
    _pull_requests,
    _push_guard,
    _seal_audit,
    _seal_git,
    _seal_guard,
    _seal_record,
    _seal_relay,
    _seal_role,
    _session_config,
)
from ._errors import REMOTE_ERRORS
from ._seal_snapshot import snapshot_task_repo
from ._seal_spec import SealSpec
from ._workspace import run_git

#: The audit of the record at the session's latest DONE, kept beside the record (not in it) for the operator.
AUDIT_AT_DONE = "seal-audit-at-done.json"

_log = logging.getLogger(__name__)

_role: _seal_role.SealedRole | None = None
_config_dir: Path | None = None


def role() -> _seal_role.SealedRole | None:
    """Return the author's sealed role, or None for an ordinary project."""
    return _role


def begin(seal: str, engine: str, push_store: Path) -> _seal_role.SealedRole:
    """Seal the author: set the project's spec, register its role and record, and return the role.

    The role is not up yet. `begin` is synchronous and the author's pod is a launch that waits, so the pod
    is launched by `ensure_open` (the session start calls it; `_author._start_session`), after the harness
    has prepared the workspace it will be shipped, and again whenever the pod is lost. Until then the role
    knows its guard settings and where its record is, which is what the session's setup and the DONE hook
    need. `push_store` is the push token's file: the relay holds the token and the pod never gets the file.
    """
    global _role, _config_dir
    end()
    if engine == "gemini":
        # Nothing contains an `agy` session the way the sealed role contains the others.
        raise flyte.errors.NonRecoverableError("a sealed run cannot use the Gemini coordinator engine")
    spec = SealSpec.from_json(seal)
    config_dir = _session_config.CODEX_HOME_DIR if engine == "codex" else _session_config.CONFIG_DIR
    config_dir.mkdir(parents=True, exist_ok=True)
    workspace = _session_config.WORKSPACE
    root = _session_config.SEAL_RECORD
    if not (_seal_record.role_paths(root, "author").dir / "role.json").is_file():
        _seal_record.register(
            root, "author", "author", engine=engine, seal=_seal_role.seal_flags(spec, engine)
        )
    # The hook's directory is named in the engine's settings file, so it is the same for every pod.
    guard_dir = Path(tempfile.mkdtemp(prefix="sealg"))
    settings: dict[str, Any] = {}
    if engine == "claude":
        settings = _seal_role.build_guard_hook_settings(guard_dir, spec, "author", [workspace])
    # Held by the harness alone: the push token, and a Codex login (the relay holds the credential).
    keep = [push_store, *([config_dir / "auth.json"] if engine == "codex" else [])]
    role = _seal_role.AuthorRole(
        role_id="author",
        env={},
        settings_extra=settings,
        engine=engine,
        role_dir=_seal_record.role_paths(root, "author").dir,
        open_args={
            "spec": spec,
            "record_root": root,
            "role_id": "author",
            "kind": "author",
            "engine": engine,
            "workdir_roots": [workspace],
            "push_auth": _git_https.push_auth(push_store),
            "config_dir": config_dir,
            # `flyte-note`, `ask-human`, `delegate` and DONE reach the supervisor through the relay's routes.
            "bridge_dir": _bridge.BRIDGE_DIR,
            "guard": (guard_dir, settings),
            # The `ask-human` / `flyte-note` wrappers on PATH: run from the pod, never collected back.
            "ship_only": [_session_config.BIN_DIR],
            "keep": keep,
            "prepare": lambda claim: _route_pushes_through(claim, workspace),
        },
    )
    _role, _config_dir = role, config_dir
    _session_config._seal = spec
    return role


def _route_pushes_through(claim: _seal_relay.Claim, workspace: Path) -> None:
    """Point the clone's pushes at this pod's keyed push route (the key exists once the pod is claimed)."""
    remote = _seal_git.remote_url(workspace)
    if remote is None:  # `arm_workspace` never armed this clone: nothing of the harness's to rewrite
        return
    route = f"{claim.relay_url}/k/{claim.key}/push/"
    _seal_git.set_push_route(workspace, route)
    route_pushes(workspace, remote, route)


def settings_extra(base: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return `base` (the session's own settings) with the guard's hook merged in when sealed."""
    return _seal_guard.merge_settings(base, _role.settings_extra) if _role is not None else base


async def ensure_open() -> None:
    """Launch the author's pod if none is up (the session start calls it); no-op for an ordinary project."""
    if _role is not None:
        await _role.ensure_open()


def end() -> None:
    """Forget the author's role and the project's seal; idempotent.

    Synchronous, so it cannot collect from the pod: the project's end calls `end_async`, which does,
    and then this.
    """
    global _role, _config_dir
    role, _role, _config_dir = _role, None, None
    _session_config._seal = None
    _seal_git.disarm_all()
    if isinstance(role, _seal_role.AuthorRole):
        if role._stack is not None:
            _log.warning("the author's pod was still open at end(); `end_async` closes it")
        shutil.rmtree(role.open_args["guard"][0], ignore_errors=True)


async def end_async() -> None:
    """Close the author's role (collect its work, write `end.json`, stop its pod), then `end`."""
    try:
        if isinstance(_role, _seal_role.AuthorRole):
            await _role.close()
    except REMOTE_ERRORS:  # the role's record says its collect failed; the project still ends
        _log.exception("closing the author's role failed")
    finally:
        end()


def close_record() -> None:
    """Bring the author's record up to date; the DONE path calls it before review.

    The session is still running, so this records what exists now; `audit_record` reads it next.
    """
    if _config_dir is not None:
        _seal_role.close_author_record(_session_config.SEAL_RECORD, _config_dir, _role)


def audit_record() -> str:
    """Audit the record as it stands at DONE; write the verdict beside it and return one line for the report.

    Without the gold (a run never holds it), so `reached` waits for the operator's audit; every other reason
    is checked. It does not bounce the DONE: nothing the author does now can make a void run clean (it is
    excluded and rerun under a new name), and telling it so would only change what it does next. "" when the
    project is not sealed.
    """
    spec = _session_config._seal
    if spec is None:
        return ""
    root = _session_config.SEAL_RECORD
    verdict = _seal_audit.audit(root, task_project=spec.task_project, forbidden=spec.forbidden_paths)
    (root.parent / AUDIT_AT_DONE).write_text(verdict.to_json() + "\n")
    attempts = f"{len(verdict.attempts)} blocked attempt(s) recorded"
    if verdict.verdict == "clean":
        return f"seal audit at DONE (no gold): clean, {verdict.counts.get('roles', 0)} role(s), {attempts}"
    first = verdict.reasons[0]
    return (
        f"seal audit at DONE (no gold): VOID, {len(verdict.reasons)} reason(s); first: {first.kind} "
        f"{first.role_id} {first.file}:{first.line} {first.evidence[:160]}; {attempts}"
    )


def require_https_push(slug: str) -> None:
    """Refuse a sealed project whose push is not by the GitHub App's HTTPS token.

    The seal leaves no route to ssh, so a deploy key could never push; and the proxy's push route
    authenticates with that token.
    """
    if not slug:
        raise flyte.errors.NonRecoverableError(
            "a sealed project pushes through the seal's proxy with a GitHub App token, and none is armed "
            'for this repo: set [github] push = "app" and AGENT_FACTORY_GITHUB_PUSH=app on the slot'
        )


def arm_workspace(checkout: Path, remote_url: str, store: Path) -> None:
    """Make the harness's git on the session's clone hooks-off and config-sanitised (`_seal_git`).

    Call it before the harness's first git call on the clone. `remote_url` is the one the harness clones
    from and `store` the push token's credential file: the harness's own fetch and push authenticate with
    it through the environment (`_seal_git.harness_env`), as the sanitised `.git/config` has no helper.
    """
    _seal_git.arm(checkout, remote_url, push_route=_seal_role.PUSH_ROUTE, store=store)


def _default_branch(checkout: Path) -> str:
    return (
        run_git(checkout, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        .strip()
        .removeprefix("origin/")
    )


def claim_branch(checkout: Path, project: str) -> bool:
    """Create `factory/<project>` on the remote, at the default branch's tip, unless it is there; best effort.

    The harness does this before the session starts, outside the seal. The session's first push then
    updates `refs/remotes/origin/factory/<project>`, so `@{u}` resolves straight after `git push -u`
    (which `git rev-list --count @{u}..HEAD`, and the DONE preflight, need). Git updates a tracking ref
    only through a fetch refspec of the remote, and `limit_fetch` lists the branch's refspec only once the
    remote has the branch: a refspec for a missing branch makes every `git fetch origin` fail, and the
    harness runs one. Rejected: a pattern refspec for the branch, which also matches other projects'
    branches (`factory/<project>-r2`), the exact thing the clone must never fetch. Costs an empty branch
    on the benchmark repo for a project that never pushes: it equals the default branch, so it holds no work.
    Returns False when the branch could not be created; `refresh_upstream` then covers the first push.
    Call it before `route_pushes`, which would send this push to the proxy route.
    """
    branch = _pull_requests.branch_name(project)
    try:
        if run_git(checkout, "ls-remote", "--heads", "origin", f"refs/heads/{branch}").strip():
            return True
        default = _default_branch(checkout)
        run_git(checkout, "push", "origin", f"refs/remotes/origin/{default}:refs/heads/{branch}")
    except RuntimeError:
        return False
    return True


def refresh_upstream(checkout: Path, project: str) -> None:
    """Re-list the project branch's refspec and fetch, so `@{u}` resolves after the session's first push.

    The harness runs this before the DONE preflight, outside the seal (the session cannot fetch). It covers
    a branch `claim_branch` could not create. A fetch that fails changes nothing the preflight then judges.
    """
    try:
        limit_fetch(checkout, project)
        run_git(checkout, "fetch", "--prune", "origin")
    except RuntimeError:
        pass


def limit_fetch(checkout: Path, project: str) -> None:
    """Make `git fetch origin` in the clone bring only the default branch and `factory/<project>`.

    The harness runs `git fetch --prune origin` here, and the delegate workers' tarballs carry the clone's
    `.git`: with the clone's one branch and these two refspecs, no other project's work (an earlier attempt,
    another arm) is ever in the session's reach. The project branch is listed only once the remote has it,
    because a refspec for a missing branch makes the whole fetch fail (`claim_branch` makes it exist).
    """
    default = _default_branch(checkout)
    branch = _pull_requests.branch_name(project)
    refspecs = [_refspec(default)]
    run_git(checkout, "config", "--replace-all", "remote.origin.fetch", refspecs[0])
    try:
        listed = run_git(checkout, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
    except RuntimeError:  # the remote cannot be asked: the clone's own branch is enough to work from
        listed = ""
    if listed.strip():
        refspecs.append(_refspec(branch))
        run_git(checkout, "config", "--add", "remote.origin.fetch", refspecs[1])
    # The sanitiser writes these back whatever the role puts in `.git/config` before the next fetch.
    _seal_git.set_fetch(checkout, refspecs)


def _refspec(branch: str) -> str:
    return f"+refs/heads/{branch}:refs/remotes/origin/{branch}"


def route_pushes(checkout: Path, remote_url: str, push_route: str = _seal_role.PUSH_ROUTE) -> None:
    """Send the clone's pushes to `remote_url` through the relay's push-only route, `push_route`.

    Git rewrites the push URL only (`pushInsteadOf`), so the harness's fetches keep the real URL. The
    pre-push hook is installed without `_push_guard.install`'s own rewrites, which would send the route's
    http:// URL to a refused directory: the proxy is the only way out of the seal and admits a push and
    nothing else, but the hook still scans the pushed commits for credentials (`_push_guard.scan_main`),
    which no proxy rule can do.
    """
    run_git(checkout, "config", "--replace-all", f"url.{push_route}.pushInsteadOf", remote_url)
    _push_guard.install_hook(checkout, push_route)


def task_dir_rel(spec: SealSpec | None) -> Path | None:
    """Return the task repo's path relative to the workspace for a sealed project, else None."""
    if spec is None:
        return None
    project = _gate_base.project_rel(
        _session_config._project_name, _session_config._layout(), _session_config._project_folder
    )
    return Path(project) / spec.task_dir


def place_task_repo(workspace: Path, spec: SealSpec, name: str, layout: str, folder: str) -> Path:
    """Put the task snapshot at `<project folder>/<task_dir>` (outside the seal), out of the clone's git.

    Skipped when it is already there. A resumed project may lack it, because the checkpoint leaves out the
    ignored files of the workspace, so existence rather than "first start" decides.
    """
    if layout != "workspace":
        raise flyte.errors.NonRecoverableError(
            "the sealed workspace repo must be a workspace (a `projects/` directory on its default branch): "
            f"the task repo goes in projects/{name}/{spec.task_dir}"
        )
    dest = _gate_base.project_dir(workspace, name, layout, folder) / spec.task_dir
    if not (dest / ".git").exists():
        snapshot_task_repo(spec.task_repo, spec.base_sha, dest)
    _seal_git.arm(dest)  # no remote: the snapshot has none, so any the role adds is dropped
    exclude = Path(run_git(workspace, "rev-parse", "--git-path", "info/exclude").strip())
    exclude = exclude if exclude.is_absolute() else workspace / exclude
    entry = f"/{dest.relative_to(workspace).as_posix()}/"
    # The role owns `.git`: a link at `exclude` is neither read nor written through, it is replaced.
    plain = exclude.is_file() and not exclude.is_symlink()
    lines = exclude.read_text().splitlines() if plain else []
    if entry not in lines or not plain:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        text = "".join(f"{line}\n" for line in [*lines, *([] if entry in lines else [entry])])
        _seal_git.replace_file(exclude, text.encode(), 0o644, strict_parent=True)
    return dest
