"""After the session's first push, `@{u}` must resolve in the clone (the DONE preflight needs it)."""

import asyncio
import os
import shutil
import subprocess
from typing import Any, cast

import pytest

from flyte_agent_factory import (
    _git_https,
    _pull_requests,
    _seal_session,
    _session_config,
    _session_setup,
    _supervise_support,
    _timeline,
)
from tests._seal_bench import git
from tests._seal_fakes import SPEC
from tests._seal_relay_thread import RelayThread, make_role
from tests.test_seal_author import author as sealed_author  # noqa: F401  # a sealed author on the local launcher
from tests.test_seal_proxy import _GitCGI, _serve
from tests.test_seal_session import _clone

pytest_plugins = ["tests._seal_bench"]

needs_backend = pytest.mark.usefixtures("git_http_backend")


def _refs(workspace):
    return git(workspace, "for-each-ref", "--format=%(refname)").splitlines()


def test_claim_branch_creates_the_project_branch_at_the_default_tip_and_is_idempotent(bench, tmp_path, store):
    bare, _ = bench
    workspace = _clone(bare, tmp_path, store)
    assert git(bare, "rev-parse", "--verify", "--quiet", "factory/x", check=False).returncode != 0
    assert _seal_session.claim_branch(workspace, "x") is True
    assert git(bare, "rev-parse", "factory/x") == git(bare, "rev-parse", "main")
    assert _seal_session.claim_branch(workspace, "x") is True  # already there: nothing to do
    _seal_session.limit_fetch(workspace, "x")
    git(workspace, "fetch", "--prune", "origin")
    refs = _refs(workspace)
    assert "refs/remotes/origin/factory/x" in refs
    assert not any("other" in ref for ref in refs)  # the other project's branch is still not fetched


def test_claim_branch_reports_a_remote_it_cannot_reach(bench, tmp_path, store):
    workspace = _clone(bench[0], tmp_path, store)
    git(workspace, "remote", "set-url", "origin", (tmp_path / "gone.git").as_uri())
    assert _seal_session.claim_branch(workspace, "x") is False


def test_the_harness_fetch_works_before_and_after_the_branch_exists_and_brings_no_other_branch(
    bench, tmp_path, store
):
    bare, foreign = bench
    workspace = _clone(bare, tmp_path, store)
    git(workspace, "fetch", "--prune", "origin")  # before: no branch, no refspec for it
    git(bare, "branch", "factory/x", "main")
    _seal_session.refresh_upstream(workspace, "x")
    git(workspace, "fetch", "--prune", "origin")  # after
    refs = _refs(workspace)
    assert "refs/remotes/origin/factory/x" in refs
    assert not any("other" in ref for ref in refs)
    assert git(workspace, "cat-file", "-e", foreign, check=False).returncode != 0


def _push_through_the_route(workspace, bare, tmp_path, store):
    """Push `HEAD` as the session does (`git push -u origin ...`), through the relay's keyed route."""
    host = tmp_path / "host"
    host.mkdir()
    (host / "ws.git").symlink_to(bare)  # the push lands in the repo that origin fetches from
    git(bare, "config", "http.receivepack", "true")
    server = _serve(_GitCGI)
    server.root = str(host)
    try:
        with RelayThread(push_remote=f"{server.url}/ws.git", allow_http_upstreams_for_tests=True) as relays:
            handle = relays.add(make_role(tmp_path / "logs", SPEC, push_auth=_git_https.push_auth(store)))
            # The clone's push URL is this role's keyed route on the relay, as a role pod's would be.
            _seal_session.route_pushes(
                workspace, bare.as_uri(), f"http://127.0.0.1:{handle.port}/k/{handle.key}/push/"
            )
            return subprocess.run(
                ["sh", "-c", "git push -u origin HEAD:refs/heads/factory/x "
                 "; git rev-list --count @{u}..HEAD"],
                cwd=workspace,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                capture_output=True, text=True, timeout=120,
            )  # fmt: skip
    finally:
        server.shutdown()
        server.server_close()


def _session_in(workspace, monkeypatch):
    """The harness's setup for the project branch, as `_checkout_project_branch` does it."""
    monkeypatch.setattr(_session_config, "WORKSPACE", workspace)
    monkeypatch.setattr(_session_config, "_project_name", "x")
    monkeypatch.setattr(_session_config, "_seal", SPEC)
    asyncio.run(_session_setup._checkout_project_branch("factory/x", _timeline._Timeline()))
    (workspace / "work.txt").write_text("done")
    git(workspace, "add", ".")
    git(workspace, "commit", "-qm", "work")


def _preflight(workspace, monkeypatch):
    pull = _pull_requests.PullRequests(cast(Any, None), "acme/bench", "x", "", lambda *_: None)
    monkeypatch.setattr(_session_setup, "_pr", pull)
    return asyncio.run(_supervise_support._done_preflight(workspace))


@needs_backend
def test_a_claimed_branch_resolves_the_upstream_straight_after_the_first_push(
    bench, tmp_path, store, monkeypatch
):
    bare, _ = bench
    workspace = _clone(bare, tmp_path, store)
    assert _seal_session.claim_branch(workspace, "x")
    _seal_session.limit_fetch(workspace, "x")
    _session_in(workspace, monkeypatch)
    done = _push_through_the_route(workspace, bare, tmp_path, store)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == "0"  # inside the session: nothing ahead of @{u}
    assert "no upstream" not in _preflight(workspace, monkeypatch)
    assert "not pushed" not in _preflight(workspace, monkeypatch)
    git(workspace, "fetch", "--prune", "origin")
    assert not any("other" in ref for ref in _refs(workspace))


@needs_backend
def test_when_the_claim_failed_the_refresh_before_the_preflight_resolves_the_upstream(
    bench, tmp_path, store, monkeypatch
):
    bare, _ = bench
    workspace = _clone(bare, tmp_path, store)  # no claim: the branch is created by the session's push
    _session_in(workspace, monkeypatch)
    done = _push_through_the_route(workspace, bare, tmp_path, store)
    assert git(bare, "rev-parse", "factory/x") == git(workspace, "rev-parse", "HEAD"), done.stderr
    assert done.returncode != 0  # the push worked; `@{u}` does not resolve yet
    assert git(workspace, "rev-list", "--count", "@{u}..HEAD", check=False).returncode != 0
    problem = _preflight(workspace, monkeypatch)  # the harness refreshes before it judges
    assert "no upstream" not in problem and "not pushed" not in problem
    assert git(workspace, "rev-list", "--count", "@{u}..HEAD") == "0"


async def test_an_author_pod_pushes_via_the_relay_and_the_collect_brings_the_repo_back_before_the_preflight(
    sealed_author,  # noqa: F811 -- the imported fixture
    monkeypatch,
):
    author = sealed_author
    # Design section 10, end to end: the author role on the local launcher pushes via the relay, the DONE's
    # COLLECT puts the pod's repo (commit, upstream, tracking ref) over the harness's, and only then the
    # preflight judges it.
    pull = _pull_requests.PullRequests(cast(Any, None), "acme/bench", "x", "", lambda *_: None)
    monkeypatch.setattr(_session_setup, "_pr", pull)
    monkeypatch.setattr(_session_config, "_project_name", "x")
    # The fixture's relay pushes to a bare copy of the task repo; here the push lands in the repo origin
    # fetches from, as it does in a run, so the preflight's refresh sees the push.
    shutil.rmtree(author.upstream)
    author.upstream.symlink_to(author.bare)
    git(author.bare, "config", "http.receivepack", "true")
    proc = await author.start()
    seen = await author.turn(proc, write={"work.txt": "done\n"}, push=True, done="DONE: pushed")
    assert seen["push"]["rc"] == 0, seen["push"]
    assert [roots[0] for roots in author.collects] == [author.workspace]  # the DONE's collect
    work = author.workspace
    assert git(work, "log", "-1", "--format=%s") == "work"  # the pod's commit is in the harness's clone
    assert git(author.upstream, "rev-parse", "factory/x") == git(work, "rev-parse", "HEAD")
    assert git(work, "rev-list", "--count", "@{u}..HEAD") == "0"
    problem = await _supervise_support._done_preflight(work)
    assert "no upstream" not in problem and "not pushed" not in problem, problem
