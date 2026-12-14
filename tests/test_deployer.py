"""The factory-deployer's labelled attempts and the deploy library under it. Offline.

Fakes sit at GitHub HTTP, Flyte run submission/listing, and the final subprocess boundary.
"""

import base64
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import flyte
import httpx
import pytest
from connectrpc.code import Code
from connectrpc.errors import ConnectError
from flyte import remote
from flyteidl2.workflow.run_definition_pb2 import ActionStatus  # type: ignore[import-untyped]  # no py.typed marker
from google.protobuf.timestamp_pb2 import Timestamp  # type: ignore[import-untyped]  # no stubs installed

from flyte_agent_factory import (
    _bootstrap_base,
    _bootstrap_github,
    _bootstrap_profile,
    _deploy,
    _deploy_apps,
    _deploy_child,
    _deployer,
    _factory,
    _factory_base,
    _factory_meters,
    _git,
    _github,
    _profile,
    _state_store,
    _union_identity,
)
from flyte_agent_factory._deploy import DeployError, Refused
from tests.test_github import PRIVATE_PEM, Clock, FakeGithub

WORK = Path(__file__).resolve().parent / "profiles" / "work.toml"
SHA = "a" * 40
#: What GitHub answers a token request for more than the installation was granted.
GITHUB_422 = "The level of access for permissions requested are not granted to this installation."
OLD_SHA = "b" * 40
DIRECTION_SHA = "d" * 40
OLD_DIRECTION_SHA = "e" * 40
MOVED_SHA = "c" * 40  # the head of the repo a commit moves [direction] to
#: The real runs of the engine tree's own code, before `World` replaces them with in-process ones.
REAL_CHECK_IN_TREE = _deploy.check_in_tree
REAL_DEPLOY_IN_TREE = _deploy.deploy_in_tree
PACKAGE = Path(_profile.__file__).resolve().parent


def _scope() -> str:
    return f"{_deployer.PROJECT}/{_deployer.DOMAIN}"


def make_profile(state_uri: str, *, auto: bool = True) -> _profile.Profile:
    text = WORK.read_text().replace(
        '[repo]\nproject = "git@example.org:team/work-sandbox.git"',
        '[repo]\nproject = "git@example.org:team/work-sandbox.git"\nfactory = '
        '"git@github.com:acme/factory.git"',
    )
    text += f"""
[deploy]
auto = {"true" if auto else "false"}

[state]
uri = "{state_uri}"

[github]
app_id = "12345"
private_key_secret = "github_key_x"
"""
    return _profile.parse(text, "work+deployer")


def make_direction_profile(state_uri: str, *, ref: str = "") -> _profile.Profile:
    text = make_profile(state_uri).text + '\n[direction]\nrepo = "git@github.com:acme/direction.git"\n'
    return _profile.parse(text + (f'ref = "{ref}"\n' if ref else ""), "work+direction")


class LegacyLocks:
    """The lock refs an older deployer left in GitHub: `heads/factory-deployer-lock/<key>`, readable only.

    Older engines wrote them with contents:write. The current one only reads them (migration), so any other
    request than a GET of a ref or of its commit is a bug and fails the test.
    """

    def __init__(self):
        self.holders: dict[str, str] = {}  # repo -> run name holding the ref there
        self.taken: dict[str, str] = {}  # repo -> the lock commit's committer date, when the test sets one
        self.messages: dict[str, str] = {}  # repo -> a lock commit message other than the holder's record
        self.requests: list[tuple[str, str]] = []

    def hold(self, repo: str, run: str, *, taken: str = "", message: str = "") -> None:
        self.holders[repo] = run
        if taken:
            self.taken[repo] = taken
        if message:
            self.messages[repo] = message

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        assert request.method == "GET", f"the legacy lock is never written: {request.method} {path}"
        repo = "/".join(path.split("/")[2:4])
        if repo not in self.holders:
            return httpx.Response(404, json={"message": "Not Found"})
        if "/git/ref/heads/factory-deployer-lock/" in path:
            return httpx.Response(200, json={"object": {"sha": "legacy"}})
        assert path.endswith("/git/commits/legacy"), path
        message = {
            "run": self.holders[repo],
            "profile": "work",
            "scope": f"{_deployer.PROJECT}/{_deployer.DOMAIN}",
        }
        body: dict[str, object] = {"message": self.messages.get(repo) or json.dumps(message)}
        if repo in self.taken:
            body["committer"] = {"date": self.taken[repo]}
        return httpx.Response(200, json=body)


class World:
    def __init__(self, tmp_path: Path, monkeypatch, consistent=False):
        self.state = tmp_path / "state"
        self.profile = make_profile(f"file://{self.state}")
        self.clock = Clock(time.time())
        self.gh = FakeGithub(self.clock)
        self.gh.statuses = [{"context": "factory/verifier", "state": "success"}]
        # A second repository, the direction repo, answered by a second FakeGithub (which only knows
        # acme/factory, hence the path rewrite). Its default branch is "trunk"; `ref` branches are
        # in `direction_refs`.
        self.direction_gh = FakeGithub(self.clock)
        self.direction_gh.head_sha = DIRECTION_SHA
        self.direction_gh.statuses = [{"context": "direction/profile-pins", "state": "success"}]
        self.direction_refs: dict[str, str] = {}
        # A third, the repo a commit moves [direction] to: its own data, tree, fetch error and install state.
        self.moved_gh = FakeGithub(self.clock)
        self.moved_gh.head_sha = MOVED_SHA
        self.moved_gh.statuses = [{"context": "direction/profile-pins", "state": "success"}]
        client = httpx.Client(base_url=_github.API, transport=httpx.MockTransport(self.handler))
        self.app = _github.GithubApp("12345", PRIVATE_PEM, client=client, clock=self.clock)
        # The deploy lease (`RUN_LISTING_CONSISTENT=False`, production) is a file on the state branch of
        # `[repo] project`: a real bare repository, reached through git's `insteadOf` so the profile keeps
        # its ssh URL. Its own cache, so no test sees another's tip.
        self.remote = tmp_path / "lease-remote.git"
        subprocess.run(["git", "init", "--bare", "--quiet", str(self.remote)], check=True)
        monkeypatch.setenv("AGENT_FACTORY_BASE", str(tmp_path / "base"))
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{self.remote}.insteadOf")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", self.profile.repo)
        _state_store.configure(None)  # forget the stores an earlier test built
        # The deploy key is mounted in the deployer (`state_secrets`); no key material is needed locally.
        self.deploy_key: str | None = "/key"
        monkeypatch.setattr(_git, "install_deploy_key", lambda repo="": self.deploy_key)
        # The App's grant, as GitHub enforces it: a token request for more than this is a 422. None: any.
        self.granted: dict[str, str] | None = None
        self.token_requests: list[dict[str, str]] = []
        # The older engines' lock refs: only read.
        self.legacy = LegacyLocks()
        self.said: list[str] = []
        self.live_runs: list[str] = []
        self.runs: list[SimpleNamespace] = []
        self.submissions: list[Any] = []
        # Flyte secrets that exist; `Secret.get` of any other name is NOT_FOUND, unless `secret_error` is set.
        self.secrets: set[str] = set()
        self.secret_error: Code | None = None
        self.fetched: list[tuple[str, str]] = []
        self.slot_calls: list[dict[str, Any]] = []
        self.factory_calls: list[dict[str, Any]] = []
        self.profile_checks: list[dict[str, Any]] = []
        self.slot_rc = self.factory_rc = 0
        self.tree = tmp_path / "tree"
        (self.tree / "src").mkdir(parents=True)
        self.direction_tree = tmp_path / "direction-tree"
        self.direction_tree.mkdir()
        self.direction_fetch_error: str | None = None
        self.direction_reads: list[tuple[str, Any]] = []
        # The compare endpoint: a body per (base, head), else `compare_default`, else 404; an int is a status.
        self.compares: dict[tuple[str, str], Any] = {}
        self.compare_default: Any = None
        self.compare_calls: list[tuple[str, str]] = []
        # The recursive tree at a head: `direction_tree` as it is on disk (links as links), unless this is set
        # (a body, or an int status). `subtree_answer` is the same for a tree sha served before, which is
        # otherwise that tree listed whole; `recursive_calls` is every recursive request.
        self.tree_answer: Any = None
        self.subtree_answer: Any = None
        self.recursive_calls: list[str] = []
        # The non-recursive trees (what `_deploy_reads` compares): the tree each sha asked for was served as,
        # and every request. Paths here are absent from the deployed direction commit's tree.
        self.subtrees: dict[str, list[dict[str, str]]] = {}
        self.tree_calls: list[str] = []
        self.added_since_deployed: set[str] = set()
        self.moved_tree = tmp_path / "moved-tree"
        self.moved_tree.mkdir()
        self.moved_fetch_error: str | None = None

        @contextlib.contextmanager
        def fetched_tree(url, sha):
            self.fetched.append((url, sha))
            if "acme/new-direction" in url:
                if self.moved_fetch_error:
                    raise DeployError(self.moved_fetch_error)
                yield self.moved_tree
            elif "acme/direction" in url:
                if self.direction_fetch_error:
                    raise DeployError(self.direction_fetch_error)
                yield self.direction_tree
            else:
                yield self.tree

        # The fetched engine is this checkout's code: `_deploy_child`'s steps, in-process, down to the
        # deploy children (`deploy_slots`, `deploy_factory`), which are faked below.
        def check_in_tree(src, text, where, *, tree, base_env, diagnostics=None):
            self.profile_checks.append({"src": src, "text": text, "tree": tree, "base_env": base_env})
            try:
                profile = _deploy_child.load(text, where, tree)
                _deploy.check_slots(profile, [s.env for s in profile.slots])
            except (_profile.ProfileError, Refused) as exc:
                raise DeployError(f"the engine being deployed refuses {where}: {exc}") from exc
            return _deploy.planned_envs(profile)

        def deploy_in_tree(src, text, where, *, tree, project, domain, ref, base_env):
            profile = _deploy_child.load(text, where, tree)
            _deploy_child.deploy(profile, src, project=project, domain=domain, ref=ref, base_env=base_env)
            return _deploy.planned_envs(profile)

        def deploy_slots(profile, src, slots, **kw):
            self.slot_calls.append({"profile": profile, "src": src, "slots": slots, **kw})
            return self.slot_rc

        def deploy_factory(profile, src, **kw):
            self.factory_calls.append({"profile": profile, "src": src, **kw})
            return self.factory_rc

        # The apps stage always starts a child (it stops apps a profile dropped); none runs here.
        self.app_calls: list[dict[str, Any]] = []

        def deploy_apps(profile, src, **kw):
            self.app_calls.append({"profile": profile, "src": src, **kw})
            return 0

        async def listall(**kw):
            runs = list(self.runs)
            if kw.get("sort_by", ("", "desc"))[1] == "desc":
                runs.reverse()
            listed = 0
            for run in runs:
                if kw.get("in_phase") and run.phase not in kw["in_phase"]:
                    continue
                if any(run.pb2.labels.get(k) != v for k, v in kw.get("with_labels", {}).items()):
                    continue
                if listed == kw.get("limit", 100):  # the SDK's default, as the server honours it
                    return
                listed += 1
                yield run
            if kw.get("in_phase") == _deployer._LIVE:
                for name in self.live_runs:
                    yield SimpleNamespace(name=name)

        def get(name):
            for run in self.runs:
                if run.name == name:
                    return run
            raise LookupError(name)

        def say(message):
            self.said.append(message)
            return real_say(message)

        real_say = _deployer._say
        self.labels: list[dict[str, str]] = []

        async def submit(task_name, *, labels=None, **inputs):
            self.submissions.append((task_name, inputs))
            self.labels.append(labels or {})
            if task_name == _deploy.DEPLOYER_TASK:
                return SimpleNamespace(name="follow-up")
            return self.add_run("RUNNING", labels=labels, inputs=inputs)

        # `git ls-remote` would reach the network: no anonymous head, so the App reads it unless set.
        self.public_heads: dict[str, str] = {}
        monkeypatch.setattr(_deploy, "public_head", lambda repo: self.public_heads.get(repo, ""))
        monkeypatch.setattr(_deployer, "SETTLE", 0)
        monkeypatch.setattr(_deployer, "RUN_LISTING_CONSISTENT", consistent)
        monkeypatch.setattr(_deployer, "_say", say)
        monkeypatch.setattr(remote.Run, "get", get)

        def get_secret(name, *args, **kw):
            if self.secret_error is not None:
                raise ConnectError(self.secret_error, "lookup failed")
            if name not in self.secrets:
                raise ConnectError(Code.NOT_FOUND, f"secret {name} not found")
            return SimpleNamespace(name=name)

        monkeypatch.setattr(remote.Secret, "get", get_secret)
        monkeypatch.setattr(_deployer, "_submit", submit)
        monkeypatch.setattr(_deploy, "fetched_tree", fetched_tree)
        monkeypatch.setattr(_deploy, "check_in_tree", check_in_tree)
        monkeypatch.setattr(_deploy, "deploy_in_tree", deploy_in_tree)
        monkeypatch.setattr(_deploy, "deploy_slots", deploy_slots)
        monkeypatch.setattr(_deploy, "deploy_factory", deploy_factory)
        monkeypatch.setattr(_deploy, "deploy_apps", deploy_apps)
        monkeypatch.setattr(remote.Run, "listall", SimpleNamespace(aio=listall))

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/repos/acme/direction/git/trees/"):
            return self.git_tree(request)
        if path.endswith("/access_tokens"):
            wanted = json.loads(request.content)["permissions"]
            self.token_requests.append(wanted)
            if self.granted is not None and any(
                not self.allows(name, level) for name, level in wanted.items()
            ):
                # GitHub's own answer to a token request for more than the installation was granted.
                return httpx.Response(
                    422,
                    json={"message": GITHUB_422},
                )
        if "/git/" in path:
            return self.legacy.answer(request)
        if path.startswith("/repos/acme/new-direction"):
            return self.moved_gh.handler(
                httpx.Request(
                    request.method,
                    request.url.copy_with(path=path.replace("acme/new-direction", "acme/factory")),
                )
            )
        if not path.startswith("/repos/acme/direction"):
            return self.gh.handler(request)
        if path.startswith("/repos/acme/direction/compare/"):
            return self.compare(request)
        if path.startswith("/repos/acme/direction/contents/"):
            # The tick reads the direction profile at the head it judges, to find a move (`_move_head`).
            self.direction_reads.append(
                (path.removeprefix("/repos/acme/direction/contents/"), request.url.params)
            )
            file = self.direction_tree / path.removeprefix("/repos/acme/direction/contents/")
            if self.direction_fetch_error or not file.is_file():
                return httpx.Response(404, json={"message": "Not Found"})
            content = base64.b64encode(file.read_bytes()).decode()
            return httpx.Response(200, json={"encoding": "base64", "content": content})
        branch = path.removeprefix("/repos/acme/direction/commits/")
        if branch in self.direction_refs:
            return httpx.Response(200, json={"sha": self.direction_refs[branch]})
        return self.direction_gh.handler(
            httpx.Request(
                request.method, request.url.copy_with(path=path.replace("acme/direction", "acme/factory"))
            )
        )

    def allows(self, name: str, level: str) -> bool:
        have = (self.granted or {}).get(name)
        return have == "write" or (have == "read" and level == "read")

    def compare(self, request: httpx.Request) -> httpx.Response:
        base, head = request.url.path.removeprefix("/repos/acme/direction/compare/").split("...")
        self.compare_calls.append((base, head))
        answer = self.compares.get((base, head), self.compare_default)
        if answer is None:
            return httpx.Response(404, json={"message": "Not Found"})
        if isinstance(answer, int):
            return httpx.Response(answer, json={"message": "failed"})
        # GitHub pages the file list (at most 300 files in all).
        page, per_page = int(request.url.params["page"]), int(request.url.params["per_page"])
        if not isinstance(answer.get("files"), list):
            return httpx.Response(200, json=answer)
        files = answer["files"][(page - 1) * per_page : page * per_page]
        return httpx.Response(200, json={**answer, "files": files})

    def git_tree(self, request: httpx.Request) -> httpx.Response:
        sha = request.url.path.removeprefix("/repos/acme/direction/git/trees/")
        if "recursive" not in request.url.params:
            return self.git_subtree(sha)
        self.recursive_calls.append(sha)
        answer = self.subtree_answer if sha in self.subtrees else self.tree_answer
        if isinstance(answer, int):
            return httpx.Response(answer, json={"message": "failed"})
        if answer is not None:
            return httpx.Response(200, json=answer)
        if sha in self.subtrees:
            return httpx.Response(200, json={"sha": sha, "tree": self.flatten(sha, ""), "truncated": False})
        entries = []
        for item in sorted(self.direction_tree.rglob("*")):
            rel_path = item.relative_to(self.direction_tree)
            if any((self.direction_tree / up).is_symlink() for up in rel_path.parents if up.name):
                continue  # git does not descend into a linked directory
            rel = rel_path.as_posix()
            mode = "120000" if item.is_symlink() else "040000" if item.is_dir() else "100644"
            entries.append({"path": rel, "mode": mode, "type": "tree" if mode == "040000" else "blob"})
        return httpx.Response(200, json={"sha": "t", "tree": entries, "truncated": False})

    def git_subtree(self, sha: str) -> httpx.Response:
        """One directory of the direction tree, for a commit sha (its root) or a tree sha served before.

        Shas come from content: a blob's from its bytes, a tree's from its entries. For the deployed commit
        (the base of the latest compare) every path `compare_default` names, and each ancestor, differs, so
        "these files changed between the two commits" means just that to a comparison of objects.
        """
        self.tree_calls.append(sha)
        # A sha not served before is a commit: its root is the tree on disk.
        if sha not in self.subtrees:
            base, head = self.compare_calls[-1] if self.compare_calls else ("", "")
            if sha not in (base, head):
                return httpx.Response(404, json={"message": "Not Found"})
            answer = self.compares.get((base, head), self.compare_default)
            files = answer.get("files") if isinstance(answer, dict) else None
            names = {
                name
                for f in files or []
                if isinstance(f, dict)
                for name in (f.get("filename"), f.get("previous_filename"))
                if name
            }
            return httpx.Response(
                200, json={"sha": sha, "tree": self.serve_tree(deployed=sha == base, changed=names)}
            )
        return httpx.Response(200, json={"sha": sha, "tree": self.subtrees[sha], "truncated": False})

    def flatten(self, sha: str, prefix: str) -> list[dict[str, str]]:
        """A tree served before, with every subtree below it, as a recursive request lists it."""
        entries = []
        for entry in self.subtrees[sha]:
            entries.append({**entry, "path": prefix + entry["path"]})
            if entry["type"] == "tree":
                entries += self.flatten(entry["sha"], f"{prefix}{entry['path']}/")
        return entries

    def serve_tree(self, *, deployed: bool, changed: set[str]) -> list[dict[str, str]]:
        """The root of the on-disk tree, as the deployed commit saw it (with `changed`), or the head."""
        files: dict[str, tuple[str, bytes]] = {}  # path -> (mode, bytes)
        for item in sorted(self.direction_tree.rglob("*")):
            rel_path = item.relative_to(self.direction_tree)
            if any((self.direction_tree / up).is_symlink() for up in rel_path.parents if up.name):
                continue  # git does not descend into a linked directory
            if item.is_symlink():
                files[rel_path.as_posix()] = ("120000", os.readlink(item).encode())
            elif item.is_file():
                files[rel_path.as_posix()] = ("100644", item.read_bytes())
        if deployed:
            for name in changed:
                mode, content = files.get(name, ("100644", b""))
                files[name] = (mode, content + b"|before")
            for name in self.added_since_deployed:
                files.pop(name, None)
        return self.record_tree(files, "")

    def record_tree(self, files: dict[str, tuple[str, bytes]], prefix: str) -> list[dict[str, str]]:
        entries: dict[str, dict[str, str]] = {}
        for path, (mode, content) in files.items():
            name, _, rest = path.removeprefix(prefix).partition("/")
            if rest:
                continue
            blob = hashlib.sha1(content).hexdigest()
            entries[name] = {"path": name, "mode": mode, "type": "blob", "sha": blob}
        for path in files:
            name, _, rest = path.removeprefix(prefix).partition("/")
            if rest and name not in entries:
                entries[name] = {"path": name, "mode": "040000", "type": "tree", "sha": ""}
        for name, entry in entries.items():
            if entry["type"] == "tree":
                inside = {p: v for p, v in files.items() if p.startswith(f"{prefix}{name}/")}
                below = self.record_tree(inside, f"{prefix}{name}/")
                entry["sha"] = self.tree_sha(below)
        listing = sorted(entries.values(), key=lambda e: e["path"])
        self.subtrees[self.tree_sha(listing)] = listing
        return listing

    @staticmethod
    def tree_sha(entries: list[dict[str, str]]) -> str:
        return hashlib.sha1(json.dumps(entries).encode()).hexdigest()

    def changed(self, *names: str | tuple[str, str], status: str = "ahead") -> dict[str, Any]:
        """A compare body for these files; a (previous, new) pair is a rename."""
        files = [
            {"filename": n[1], "previous_filename": n[0], "status": "renamed"}
            if isinstance(n, tuple)
            else {"filename": n, "status": "modified"}
            for n in names
        ]
        return {"status": status, "files": files}

    def add_run(self, phase, *, labels=None, inputs=None, output=None, record=None, name=None, started=True):
        async def outputs():
            if isinstance(run.output, Exception):
                raise run.output
            return (run.output,)

        async def first_failure():
            return SimpleNamespace(error_message=run.error)

        run = SimpleNamespace(
            name=name or f"attempt-{len(self.runs)}",
            phase=phase,
            pb2=SimpleNamespace(
                labels=labels or {},
                # A run that never left the queue has no start time, as the server reports it.
                action=SimpleNamespace(
                    status=ActionStatus(start_time=Timestamp(seconds=1 if started else 0))
                ),
            ),
            inputs=inputs,
            output=output,
            record=record,
            error="",
            outputs=SimpleNamespace(aio=outputs),
            first_failure=SimpleNamespace(aio=first_failure),
        )
        self.runs.append(run)
        return run

    @property
    def last(self) -> dict[str, Any] | None:
        for run in reversed(self.runs):
            if run.phase == "SUCCEEDED" and isinstance(run.output, dict) and run.output.get("deployed"):
                if run.record is not None:
                    return cast(dict[str, Any], run.record)
                # The output, not the labels: a run that followed a moved head deployed a later pair.
                pair = {"sha": run.output["sha"]}
                if run.output["direction_sha"]:
                    pair["direction_sha"] = run.output["direction_sha"]
                return {**pair, "envs": run.output["envs"], "run": run.name, "deployed_at": "now"}
        return None

    @property
    def failed(self) -> dict[str, Any] | None:
        failed = []
        for run in reversed(self.runs):
            if run.phase == "SUCCEEDED" and run.output.get("deployed"):
                break
            if run.phase in _deployer._FAILED:
                failed.append(run)
        if not failed:
            return None
        latest = failed[0]
        labels = latest.pb2.labels
        pair = {"sha": labels["deploy-sha"]}
        if labels["deploy-direction"] != "none":
            pair["direction_sha"] = labels["deploy-direction"]
        return {
            **pair,
            "attempts": sum(r.pb2.labels == labels for r in failed),
            "last_error": latest.error,
            "at": "now",
        }

    def ship_profile(self, text: str) -> Path:
        """Put `profiles/<name>.toml` in the fetched tree, as a merged change to it would."""
        path = self.tree / "profiles" / f"{self.profile.name}.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def ship_direction_profile(self, text: str | None = None) -> Path:
        """Put the profile in the direction repo's tree, by default the pod's own text plus a marker."""
        path = self.direction_tree / "profiles" / f"{self.profile.name}.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.profile.text + "\n# from direction\n" if text is None else text)
        return path

    def ship_moved_profile(self, text: str) -> Path:
        """Put the profile in the repo [direction] moves to."""
        path = self.moved_tree / "profiles" / f"{self.profile.name}.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def record(self, sha: str, direction_sha: str = "") -> dict[str, Any]:
        pair = {"sha": sha, **({"direction_sha": direction_sha} if direction_sha else {})}
        self.add_run(
            "SUCCEEDED",
            labels=_deployer._pair_labels(self.profile, sha, direction_sha),
            output={"deployed": True, "envs": ["factory"], "sha": sha, "direction_sha": direction_sha},
            record=pair,
        )
        return pair

    def hold(self, holder: str):
        """An older `deploy_pair` run that is live and holds the deploy lock on either path."""
        run = self.add_run(
            "RUNNING", labels=_deployer._pair_labels(self.profile, SHA, ""), name=holder, inputs={}
        )
        assert _deployer._acquire_lease(self.profile, self.app, holder)
        return run

    def lease(self) -> dict[str, str] | None:
        """The deploy lease record on the state branch, or None when nothing holds it."""
        body = _deployer._open_lease_store(self.profile).read(
            _deployer._build_lease_key(self.profile), fresh=True
        )
        return None if body is None else cast(dict[str, str], json.loads(body))

    async def attempt(self, run) -> str:
        """Run a submitted `deploy_pair` attempt as Flyte would; what it said it did."""
        said = len(self.said)
        try:
            run.output = await _deployer.run_pair(self.profile, self.app, run.name, **run.inputs)
        except BaseException as exc:
            run.phase, run.error = "FAILED", str(exc)
            raise
        run.phase = "SUCCEEDED"
        lines = self.said[said:]
        return "; ".join(line for line in lines if line.startswith("deployed ")) or lines[-1]

    async def tick(self, run="run-me") -> str:
        message = await _deployer.run_once(self.profile, run, self.app, self.clock())
        if not message.startswith("submitted"):
            return message
        return await self.attempt(self.runs[-1])

    @property
    def deployed(self) -> bool:
        return bool(self.slot_calls or self.factory_calls)


@pytest.fixture
def world(tmp_path, monkeypatch, request):
    # The state-branch lease unless a test asks for both paths with `both_paths`: it is what production uses.
    return World(tmp_path, monkeypatch, consistent=getattr(request, "param", False))


#: Run a test on the state-branch lease (production) and on the consistent-listing rule.
both_paths = pytest.mark.parametrize("world", [False, True], indirect=True, ids=["lease", "listing"])


# --- ticks -------------------------------------------------------------------------------------


async def test_auto_off_does_nothing(world, capsys):
    world.profile = make_profile(f"file://{world.state}", auto=False)
    assert "off" in await _deployer.run_once(world.profile, "run-me", None)
    assert not world.deployed and not world.state.exists() and not world.gh.requests
    assert "[deploy] auto off" in capsys.readouterr().out


async def test_no_change_means_no_deploy(world, capsys):
    world.record(SHA)
    assert await world.tick() == f"up to date at {SHA}"
    assert not world.deployed and world.fetched == []
    assert f"[deploy] auto up to date at {SHA}" in capsys.readouterr().out


async def test_every_token_a_deploy_mints_names_its_permissions_and_none_writes_contents(world):
    # The lease is a file on the state branch, pushed with the deploy key: the App never writes code (#83).
    world.record(OLD_SHA)
    assert (await world.tick()).startswith(f"deployed {SHA}")
    minted = [json.loads(r.content) for r in world.gh.requests if r.url.path.endswith("/access_tokens")]
    assert minted and all(body["permissions"] for body in minted)
    assert all(body["permissions"].get("contents") != "write" for body in minted)
    assert world.lease() == {"run": world.runs[-1].name, "profile": "work", "scope": _scope()}  # taken


@both_paths
async def test_a_change_deploys_that_sha_once_and_records_it(world, capsys):
    world.record(OLD_SHA)
    result = await world.tick()
    assert result.startswith(f"deployed {SHA}")
    assert [sha for _, sha in world.fetched] == [SHA]
    (slots,), (factory,) = world.slot_calls, world.factory_calls
    assert slots["ref"] == SHA and slots["src"] == world.tree / "src"
    assert slots["slots"] == ["agent-one", "agent-two"]
    assert factory["src"] == world.tree / "src"
    last = world.last
    assert last["sha"] == SHA and last["run"] == world.runs[-1].name and last["deployed_at"]
    assert {
        "agent-one",
        "sub-one",
        "agent-two",
        "sub-two",
        "factory-setup",
        "factory",
        "factory-mcp",
        "factory-deployer",
        "gardening-scan",
        # State step 1: with the App, factory-reconcile heals the issue milestones.
        "factory-reconcile",
    } == set(last["envs"])
    out = capsys.readouterr().out
    assert f"[deploy] auto deployed {SHA}" in out


async def test_first_ever_tick_deploys(world):
    await world.tick()
    assert world.last["sha"] == SHA


async def test_the_clone_url_carries_a_token_that_is_never_logged(world, capsys):
    await world.tick()
    ((url, _),) = world.fetched
    assert url == "https://x-access-token:ghs_token1@github.com/acme/factory.git"
    out = capsys.readouterr()
    assert "ghs_token1" not in out.out + out.err


async def test_deploy_children_never_get_the_app_key(world, monkeypatch):
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "-----BEGIN PRIVATE KEY-----")  # gitleaks:allow
    await world.tick()
    assert "GITHUB_APP_PRIVATE_KEY" not in world.slot_calls[0]["base_env"]
    assert "GITHUB_APP_PRIVATE_KEY" not in world.factory_calls[0]["env"]
    assert "GITHUB_APP_PRIVATE_KEY" not in world.profile_checks[0]["base_env"]


async def test_deploy_children_never_get_the_app_key_under_flytes_second_name(world, monkeypatch):
    # Flyte mounts a secret twice: as its `as_env_var` and as `_UNION_<SECRET KEY>` (`_pull_requests`).
    monkeypatch.setenv("_UNION_GITHUB_KEY_X", "-----BEGIN PRIVATE KEY-----")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_x")
    await world.tick()
    for env in (
        world.slot_calls[0]["base_env"],
        world.factory_calls[0]["env"],
        world.profile_checks[0]["base_env"],
    ):
        assert "_UNION_GITHUB_KEY_X" not in env and "GITHUB_TOKEN" not in env


@pytest.mark.parametrize("stage", ["slots", "factory"])
async def test_a_failed_deploy_is_not_recorded_and_raises(world, stage):
    world.record(OLD_SHA)
    setattr(world, "slot_rc" if stage == "slots" else "factory_rc", 1)
    with pytest.raises(DeployError, match=f"{stage.removesuffix('s')} deploy of {SHA} failed"):
        await world.tick()
    assert world.last == {"sha": OLD_SHA}  # next tick retries
    assert bool(world.factory_calls) == (stage == "factory")  # factory only after slots succeed


async def test_failing_status_skips_without_recording(world, capsys):
    world.gh.statuses = [
        {"context": "ci/test", "state": "success"},
        {"context": "factory/verifier", "state": "failure"},
    ]
    result = await world.tick()
    assert result == f"skipped {SHA}: factory/verifier failing"
    assert f"[deploy] auto skipped {SHA}: factory/verifier failing" in capsys.readouterr().out
    assert not world.deployed and world.last is None


async def test_failing_check_run_skips(world):
    world.gh.check_runs = [{"name": "build", "status": "completed", "conclusion": "timed_out"}]
    assert "build failing" in await world.tick()
    assert not world.deployed and world.last is None


async def test_a_failing_standards_gate_skips_the_main_commit(world):
    # The engine's own gate blocks: its check-run failing is the commit failing, whatever else passed.
    world.gh.check_runs = [
        {"name": "Tests (not slow)", "status": "completed", "conclusion": "success"},
        {"name": "Tests (slow)", "status": "completed", "conclusion": "success"},
        {"name": "Standards gate", "status": "completed", "conclusion": "failure"},
    ]
    assert await world.tick() == f"skipped {SHA}: Standards gate failing"
    assert not world.deployed and world.last is None


async def test_pending_skips_this_tick(world):
    world.gh.statuses = [{"context": "ci/test", "state": "pending"}]
    assert "ci/test pending" in await world.tick()
    assert not world.deployed and world.last is None


async def test_green_runs_with_a_running_actions_suite_skip_this_tick(world):
    # The gate job's check-run does not exist yet, so the runs alone look finished.
    world.gh.check_runs = [{"name": "test", "status": "completed", "conclusion": "success"}]
    world.gh.check_suites = [
        {"app": {"slug": "github-actions"}, "status": "in_progress", "latest_check_runs_count": 1}
    ]
    result = await world.tick()
    assert "github-actions check suite in_progress" in result and "retrying next tick" in result
    assert not world.deployed and world.last is None


async def test_no_statuses_at_all_is_not_deployed(world):
    # A repository whose commits report no CI at all: deploying it would deploy untested code silently.
    world.gh.statuses, world.gh.check_runs = [], []
    message = await world.tick()
    assert "no CI reported on" in message and "must run CI" in message
    assert not world.slot_calls and not world.factory_calls and not world.submissions


async def test_without_checks_permission_the_deploy_line_says_check_runs_were_not_read(world, capsys):
    # Live u5bc4c03363f83585: the App lacked Checks: read. Deploying on statuses alone must be visible.
    world.gh.checks_forbidden = True
    await world.tick()
    assert len(world.slot_calls) == 1
    out = capsys.readouterr().out
    assert "deploying" in out and "check-runs unreadable" in out


async def test_a_deploy_repo_is_required(world):
    # The profile refuses this at parse time; the tick still checks, for a profile built another way.
    world.profile = dataclasses.replace(world.profile, deploy=_profile.Deploy(auto=True))
    with pytest.raises(DeployError, match=r"needs a \[deploy\] repo or a \[repo\] factory"):
        await world.tick()


async def test_github_errors_fail_the_run_without_the_token(world):
    world.gh.fail_body = "boom ghs_token1"
    with pytest.raises(DeployError) as err:
        await world.tick()
    assert "ghs_token1" not in str(err.value) and "HTTP 500" in str(err.value)


@both_paths
async def test_another_live_deployer_run_holds_the_lease(world):
    # Re-pointed from the lease file: an older live `deploy_pair` holds the lock, and a younger one
    # (two ticks that each saw no pair in flight) stands down.
    world.hold("run-other")
    younger = world.add_run(
        "RUNNING",
        labels=_deployer._pair_labels(world.profile, SHA, ""),
        inputs={"sha": SHA, "direction_sha": ""},
    )
    assert await world.attempt(younger) == "lease held by run-other"
    assert not world.deployed and not world.state.exists()


# --- every env the factory owns ----------------------------------------------------------------


def test_the_deployer_deploys_every_owned_env_including_the_subagents(world):
    envs = _deploy.planned_envs(world.profile)
    assert set(envs) == {
        "agent-one",
        "sub-one",
        "agent-two",
        "sub-two",
        "factory-setup",
        "factory",
        "factory-mcp",
        "factory-deployer",
        "gardening-scan",
        # State step 1: with the App, factory-reconcile heals the issue milestones.
        "factory-reconcile",
    }
    assert set(_deploy.FACTORY_ENVS) == {"factory", "factory-mcp", "factory-deployer", "gardening-scan"}


async def test_a_tick_hands_the_slot_deploy_every_slot_and_the_factory_deploy_the_rest(world):
    await world.tick()
    assert world.slot_calls[0]["slots"] == ["agent-one", "agent-two"]
    assert len(world.factory_calls) == 1
    assert set(world.last["envs"]) == set(_deploy.planned_envs(world.profile))


def test_a_slot_deploy_names_the_slot_and_its_subagent_env_to_the_child(world, monkeypatch, tmp_path):
    monkeypatch.undo()  # the real deploy_slots, with the child process replaced
    calls = []

    def run_child(*args, **kw):
        calls.append(args)
        return 0

    monkeypatch.setattr(_deploy, "_run_child", run_child)
    assert _deploy.deploy_slots(world.profile, tmp_path, ["agent-one"], project="p", domain="d", ref="x") == 0
    (_, script, _, env, _, _, names) = calls[0]
    assert script == _deploy.SLOTS_CHILD and names == "agent-one,factory-setup,sub-one"
    assert (
        env["AGENT_FACTORY_ENV_NAME"] == "agent-one" and env["AGENT_FACTORY_SUBAGENT_ENV_NAME"] == "sub-one"
    )


async def test_a_refusal_in_a_tick_is_a_failure_not_a_system_exit(world, monkeypatch):
    def refuse(*a, **k):
        raise Refused("refusing: nope")

    monkeypatch.setattr(_deploy, "check_slots", refuse)
    with pytest.raises(DeployError, match="refusing: nope"):
        await world.tick()


# --- shape of the task -------------------------------------------------------------------------


def test_the_task_runs_every_five_minutes_on_spot():
    # The test profile has `[deploy] auto` off, so the schedule is asked of an auto profile.
    (trigger,) = _deployer._triggers(make_profile("file:///unused", auto=True))
    assert trigger.name == "deploy-on-merge"
    assert cast(flyte.FixedRate, trigger.automation).interval_minutes == 5
    assert trigger.auto_activate is True
    assert _deployer.env.name == "factory-deployer"
    assert _deployer.env.interruptible is True
    assert _deployer.deploy_if_changed.report is True


# --- not a project -----------------------------------------------------------------------------


def _run(name, task, phase="RUNNING"):
    meta = {"action": {"metadata": {"task": {"id": {"name": task}}}}}
    return SimpleNamespace(name=name, phase=phase, to_dict=lambda: meta)


def test_deployer_runs_are_never_live_projects(monkeypatch):
    runs = [
        _run("tick", _deploy.DEPLOYER_TASK),
        _run("attempt", _deploy.DEPLOY_PAIR),
        _run("proj", _factory_base.SLOTS[0]),
        _run("tick-queued", _deploy.DEPLOYER_TASK, "QUEUED"),
    ]
    monkeypatch.setattr(remote.Run, "listall", lambda **kw: runs)
    assert [r.name for r in _factory.live_runs()] == ["proj"]
    assert [r.name for r in _factory.operated_live()] == ["proj"]
    assert [r.name for r in _factory.recent_runs()] == ["proj"]


# --- the deploy library ------------------------------------------------------------------------


def test_deploy_slots_attempts_every_slot_and_reports_a_failure(monkeypatch, tmp_path):
    profile = _profile.load(str(WORK))
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw))
        return SimpleNamespace(returncode=3 if len(calls) == 1 else 0)

    monkeypatch.setattr(subprocess, "run", run)
    rc = _deploy.deploy_slots(
        profile, tmp_path, ["agent-one", "agent-two"], project="p", domain="d", ref="abc", base_env={}
    )
    assert rc == 3 and len(calls) == 2  # the second slot is still deployed
    argv, kw = calls[0]
    assert argv[-1] == "agent-one,factory-setup,sub-one" and argv[3:5] == [str(tmp_path), "0"]
    assert kw["env"]["AGENT_FACTORY_ENV_NAME"] == "agent-one" and kw["env"]["PYTHONPATH"] == str(tmp_path)


def test_deploy_factory_runs_the_factory_child(monkeypatch, tmp_path):
    seen: dict[str, Any] = {}

    def run(argv, **kw):
        seen.update(argv=argv, kw=kw)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", run)
    profile = _profile.load(str(WORK))
    assert _deploy.deploy_factory(profile, tmp_path, project="p", domain="d", env={}, dry_run=True) == 0
    assert seen["argv"][2] is _deploy.FACTORY_CHILD and seen["argv"][4] == "1"


def git(*args, cwd):
    subprocess.run(
        ["git", "-c", "user.email=t@example.org", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def test_fetched_tree_checks_out_exactly_the_sha(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    git("init", "-q", "-b", "main", cwd=origin)
    (origin / "f.txt").write_text("one")
    git("add", ".", cwd=origin)
    git("commit", "-qm", "one", cwd=origin)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=origin, check=True, capture_output=True, text=True
    ).stdout.strip()
    (origin / "f.txt").write_text("two")
    git("commit", "-qam", "two", cwd=origin)
    with _deploy.fetched_tree(str(origin), sha) as tree:
        assert (tree / "f.txt").read_text() == "one"
        kept = tree
    assert not kept.exists()


def test_fetched_tree_errors_never_carry_the_credential():
    url = "https://x-access-token:s3cr3t-token@127.0.0.1:1/acme/factory.git"
    with pytest.raises(DeployError) as err, _deploy.fetched_tree(url, SHA):
        pass
    assert "s3cr3t-token" not in str(err.value) and "git fetch" in str(err.value)


def test_redact_hides_url_passwords():
    assert (
        _deploy.redact("fatal: 'https://u:pw@github.com/a/b.git' x")
        == "fatal: 'https://u:***@github.com/a/b.git' x"
    )


def test_live_phases_are_phases_the_server_filter_accepts():
    # `Run.listall(in_phase=...)` maps each name to ACTION_PHASE_<name>; an unknown one raises
    # ValueError on every tick, before the deployer can decide anything.
    from flyteidl2.common import phase_pb2  # type: ignore[import-untyped]  # no py.typed marker

    from flyte_agent_factory import _deployer

    for phase in _deployer._LIVE:
        phase_pb2.ActionPhase.Value(f"ACTION_PHASE_{phase.upper()}")


def test_a_deploying_profile_carries_the_mcp_public_url(tmp_path):
    # The deployer has no deploy shell to pass FACTORY_MCP_PUBLIC_URL; without it in the profile an
    # auto-deploy would ship factory-mcp with no allowed hosts or origins.
    from pathlib import Path

    from flyte_agent_factory import _profile

    example = (Path(__file__).resolve().parents[1] / "profiles" / "example.toml").read_text()
    path = tmp_path / "deploying.toml"
    path.write_text(
        example.replace("auto = false", "auto = true").replace(
            '# factory = "git@github.com:you/factory.git"', 'factory = "git@github.com:you/factory.git"'
        )
    )
    profile = _profile.load(str(path))
    assert profile.deploy.auto
    assert profile.mcp is not None
    assert profile.mcp.public_url.startswith("https://")


# --- project listings ask the server -----------------------------------------------------------


class ServerRuns:
    """A `Run.listall` that honours `task_name`, `in_phase` and `limit` as the server does."""

    def __init__(self, runs):
        self.runs = runs  # newest first
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kw):
        self.calls.append(kw)
        runs = self.runs
        if "task_name" in kw:
            runs = [r for r in runs if _factory_base._task_name(r) == kw["task_name"]]
        if "in_phase" in kw:
            runs = [r for r in runs if r.phase in kw["in_phase"]]
        return runs[: kw.get("limit", 100)]


def _busy_project(monkeypatch):
    ticks = [_run(f"tick-{i}", _deploy.DEPLOYER_TASK, "SUCCEEDED") for i in range(300)]
    server = ServerRuns([*ticks, _run("proj", _factory_base.SLOTS[0])])  # the project is older than 300 ticks
    monkeypatch.setattr(remote.Run, "listall", server)
    return server


def test_a_live_project_is_found_behind_three_hundred_deployer_runs(monkeypatch):
    server = _busy_project(monkeypatch)
    assert [r.name for r in _factory.live_runs()] == ["proj"]
    assert [r.name for r in _factory.operated_live()] == ["proj"]
    assert all(c["in_phase"] == _factory_base.SERVER_LIVE for c in server.calls)
    slot_calls = [c for c in server.calls if "task_name" in c]
    assert {c["task_name"] for c in slot_calls} == set(_factory_base.SLOTS)


def test_server_live_phases_are_phases_the_server_accepts_and_live_keeps_waiting():
    from flyteidl2.common import phase_pb2

    for phase in _factory_base.SERVER_LIVE:
        phase_pb2.ActionPhase.Value(f"ACTION_PHASE_{phase}")
    assert set(_factory_base.SERVER_LIVE) < set(_factory_base.LIVE) and "WAITING" in _factory_base.LIVE


def test_recent_runs_and_headroom_query_each_slot(monkeypatch):
    server = _busy_project(monkeypatch)
    assert [r.name for r in _factory.recent_runs()] == ["proj"]
    recent = [c for c in server.calls if "updated_at" in c]
    assert {c["task_name"] for c in recent} == set(_factory_base.SLOTS) and all(
        c["limit"] <= 20 for c in recent
    )
    server.calls.clear()
    proj = server.runs[-1]
    proj.get_report = lambda: ""
    assert _factory_meters.slot_headroom(_factory_base.SLOTS) == {s: None for s in _factory_base.SLOTS}
    # Each slot's newest runs once, plus one bounded listing of the idle-login probe (board #15).
    slot_calls = [c for c in server.calls if c["task_name"] in _factory_base.SLOTS]
    assert sorted(c["task_name"] for c in slot_calls) == sorted(_factory_base.SLOTS)
    assert all(c["limit"] <= 5 and c["sort_by"] == ("created_at", "desc") for c in slot_calls)
    probes = [c for c in server.calls if c not in slot_calls]
    assert [c["task_name"] for c in probes] == ["factory.read_login_meter"] and probes[0]["limit"] <= 100


# --- failed deploys retry a bounded number of times --------------------------------------------


async def _fail_ticks(world, n):
    world.factory_rc = 1
    for _ in range(n):
        with pytest.raises(DeployError):
            await world.tick()


@both_paths
async def test_a_failure_is_recorded_with_its_sha_and_attempts(world):
    world.record(OLD_SHA)
    await _fail_ticks(world, 1)
    failed = world.failed
    assert failed["sha"] == SHA and failed["attempts"] == 1 and failed["at"]
    assert "factory deploy of" in failed["last_error"]
    await _fail_ticks(world, 1)
    assert world.failed["attempts"] == 2
    assert world.last == {"sha": OLD_SHA}


@both_paths
async def test_the_same_sha_is_tried_three_times_then_given_up_on(world, capsys):
    await _fail_ticks(world, 3)
    assert len(world.factory_calls) == 3
    capsys.readouterr()
    for _ in range(
        2
    ):  # every later tick says so, names the run that failed last and why, and deploys nothing
        message = await world.tick()
        assert message.startswith(f"giving up on {SHA} after 3 attempts; waiting for a new commit. ")
        assert f"run {world.runs[-1].name}: " in message and "factory deploy of" in message
    out = capsys.readouterr().out
    assert out.count(f"[deploy] auto giving up on {SHA} after 3 attempts; waiting for a new commit") == 2
    assert len(world.factory_calls) == 3 and world.failed["attempts"] == 3


@both_paths
async def test_a_new_sha_resets_the_attempts(world):
    await _fail_ticks(world, 3)
    world.gh.head_sha = "c" * 40
    world.factory_rc = 0
    assert (await world.tick()).startswith(f"deployed {'c' * 40}")
    assert world.failed is None  # a success clears the record


@both_paths
async def test_a_new_sha_after_a_failure_counts_from_one(world):
    await _fail_ticks(world, 2)
    world.gh.head_sha = "c" * 40
    await _fail_ticks(world, 1)
    assert world.failed["sha"] == "c" * 40 and world.failed["attempts"] == 1


async def test_a_failure_record_never_holds_a_credential(world, monkeypatch):
    def boom(url, sha):
        raise DeployError("git fetch failed: https://x-access-token:s3cr3t@github.com/a/b.git")

    monkeypatch.setattr(_deploy, "fetched_tree", boom)
    with pytest.raises(DeployError):
        await world.tick()
    assert "s3cr3t" not in world.failed["last_error"]


def test_deploy_pair_has_a_bounded_runtime_and_queue():
    timeout = cast(flyte.Timeout, _deployer.deploy_pair.timeout)
    assert timeout.max_runtime == timedelta(minutes=60)
    assert timeout.max_queued_time == timedelta(minutes=5)


# --- the task itself ---------------------------------------------------------------------------


async def test_a_missing_app_key_is_a_reported_failure(world, monkeypatch):
    reports = []

    async def replace(html, do_flush=False):
        reports.append(html)

    monkeypatch.setattr(_deployer, "PROFILE", world.profile)
    monkeypatch.setattr(_union_identity, "establish", lambda probe=True: None)  # no Union here
    monkeypatch.delenv("GITHUB_APP_PRIVATE_KEY", raising=False)
    monkeypatch.setattr(flyte, "ctx", lambda: SimpleNamespace(action=SimpleNamespace(run_name="r")))
    monkeypatch.setattr(flyte.report, "replace", SimpleNamespace(aio=replace))
    with pytest.raises(DeployError, match="GITHUB_APP_PRIVATE_KEY"):
        await _deployer.deploy_if_changed.func()
    assert len(reports) == 1 and "failed" in reports[0] and "GITHUB_APP_PRIVATE_KEY" in reports[0]


# --- the profile and standards ship with the merged tree ---------------------------------------


async def test_the_children_get_the_merged_trees_profile(world, capsys):
    changed = world.profile.text.replace('subagent_env = "sub-one"', 'subagent_env = "sub-one-v2"', 1)
    world.ship_profile(changed)
    await world.tick()
    (slots,), (factory,) = world.slot_calls, world.factory_calls
    assert slots["profile"].slots[0].subagent_env == "sub-one-v2"
    assert factory["profile"] is slots["profile"]
    assert slots["profile"] != world.profile
    out = capsys.readouterr().out
    assert f"[deploy] auto profile: profiles/{world.profile.name}.toml from {SHA}" in out


async def test_the_standards_come_from_the_tree_too(world):
    """Kept name (#72): a profile shipped in the engine tree gets the tree's standards only when its
    `[standards] dir` names them; the engine's own `standards/` is never a default (docs/standards.md)."""
    world.ship_profile(world.profile.text + '\n[standards]\ndir = "standards"\n')
    standards = world.tree / "standards"
    standards.mkdir()
    (standards / "engineering.md").write_text("# TREE-ENGINEERING-MARKER\n")
    (standards / "security.md").write_text("# tree security\n")
    await world.tick()
    deployed = world.slot_calls[0]["profile"].deployment_text()
    assert "TREE-ENGINEERING-MARKER" in _profile.parse(deployed).captured_standards()["engineering.md"]


async def test_an_engine_tree_profile_without_a_standards_dir_ships_no_standards(world):
    world.ship_profile(world.profile.text)
    (world.tree / "standards").mkdir()
    (world.tree / "standards" / "engineering.md").write_text("# TREE-ENGINEERING-MARKER\n")
    await world.tick()
    deployed = world.slot_calls[0]["profile"].deployment_text()
    assert _profile.parse(deployed).captured_standards() == {}


async def test_without_a_profile_in_the_tree_the_pod_profile_is_used(world, capsys):
    await world.tick()
    # The pod's profile, read back by the tree's code from the text it was handed.
    for call in (world.slot_calls[0], world.factory_calls[0]):
        assert call["profile"] == world.profile
        assert call["profile"].deployment_text() == world.profile.deployment_text()
    out = capsys.readouterr().out
    assert f"[deploy] auto no profiles/{world.profile.name}.toml in {SHA}; using the deployed profile" in out
    assert world.last["sha"] == SHA


@pytest.mark.parametrize("breakage", ["name = ", "[[slots]]\nenv = 1\n", "\x00not toml"])
async def test_an_invalid_tree_profile_deploys_nothing_and_records_nothing(world, breakage):
    world.record(OLD_SHA)
    world.ship_profile(world.profile.text + "\n" + breakage)
    with pytest.raises(DeployError, match=rf"profiles/{world.profile.name}.toml.*{SHA}"):
        await world.tick()
    assert not world.deployed and world.last == {"sha": OLD_SHA}


async def test_the_deployed_envs_are_the_trees(world):
    world.ship_profile(
        world.profile.text.replace('"agent-two"', '"agent-three"').replace('"sub-two"', '"sub-three"')
    )
    await world.tick()
    assert {"agent-three", "sub-three"} <= set(world.last["envs"]) and "agent-two" not in world.last["envs"]


# --- a merged profile that retires or edits nothing special ---------------------------------------


async def test_a_merged_profile_with_a_self_agent_table_deploys_its_slots_and_says_it_was_ignored(
    world, capsys
):
    # [self_agent] is retired and ignored, never a reason to stall auto-deploy; "x" is not deployed.
    world.record(OLD_SHA)
    world.ship_profile(
        world.profile.text + '\n[self_agent]\nenv = "x"\nclaude_login = "l"\ndeploy_key = "k"\n'
    )
    await world.tick()
    assert world.last["sha"] == SHA
    assert "x" not in world.slot_calls[0]["slots"]
    assert "[self_agent] was retired and is ignored" in capsys.readouterr().err


async def test_the_deployer_deploys_whatever_the_merged_slots_say(world):
    # No env is held back as "the running agent": a merged profile's slots are all deployed.
    world.ship_profile(world.profile.text.replace('"agent-two"', '"agent-own"'))
    await world.tick()
    assert world.slot_calls[0]["slots"] == ["agent-one", "agent-own"]


@both_paths
async def test_an_unexpected_failure_still_counts_towards_the_attempt_cap(world, monkeypatch):
    # An attempt is counted before the deploy starts, so a crash, a kill at max_runtime or a
    # preemption -- after which nothing of ours runs -- cannot retry forever.
    def explode(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(_deploy, "deploy_slots", explode)
    world.record(OLD_SHA)
    for _ in range(_deployer.MAX_ATTEMPTS):
        with pytest.raises(DeployError, match="disk full"):
            await world.tick()
    assert world.failed["attempts"] == _deployer.MAX_ATTEMPTS
    assert "giving up" in await world.tick()


def test_the_profile_imports_without_pyjwt():
    # Images built before the deployer have no jwt; parsing a profile must not need it.
    import subprocess
    import sys

    code = (
        "import sys; sys.modules['jwt'] = None\n"
        "from flyte_agent_factory import _profile, _github\n"
        "print(_github.parse_repo('git@github.com:o/r.git'))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip()


async def test_a_refusal_is_recorded_with_its_reason(world, monkeypatch):
    def refuse(*_a, **_k):
        raise _deploy.Refused("refusing: test refusal")

    monkeypatch.setattr(_deploy, "check_slots", refuse)
    world.record(OLD_SHA)
    with pytest.raises(_deploy.DeployError, match="test refusal"):
        await world.tick()
    assert "test refusal" in world.failed["last_error"]


async def test_no_object_storage_call_is_made(world, monkeypatch):
    import flyte.storage

    def refuse(*args, **kwargs):
        raise AssertionError("deployer used object storage")

    for name in ("exists", "get_stream", "put_stream", "get_underlying_filesystem"):
        monkeypatch.setattr(flyte.storage, name, refuse)
    await world.tick()
    assert world.last["sha"] == SHA


def test_the_deployer_image_can_import_the_mcp_app_it_deploys():
    # Live (deploy-on-merge u556ef509c346e751): deploying factory-mcp in the deployer pod failed with
    # "mcp is not installed. Please install 'flyte[mcp]'": the agent image has the bare SDK.
    from flyte_agent_factory import _deployer

    packages = [
        p for layer in cast(flyte.Image, _deployer.env.image)._layers for p in getattr(layer, "packages", ())
    ]
    for name in ("mcp", "starlette", "uvicorn"):
        assert any(
            p == name or p.startswith((f"{name}>", f"{name}=", f"{name}<", f"{name}[")) for p in packages
        ), name


# --- [direction]: the profile comes from a separate repository ---------------------------------


@pytest.fixture
def directed(world):
    """A world whose profile has [direction], with a valid profile in the direction repo."""
    world.profile = make_direction_profile(f"file://{world.state}")
    world.ship_direction_profile()
    return world


def test_direction_defaults_and_validation():
    profile = make_direction_profile("file:///s")
    assert profile.direction == _profile.Direction(
        "git@github.com:acme/direction.git", f"profiles/{profile.name}.toml", ""
    )
    pinned = make_direction_profile("file:///s", ref="release")
    assert pinned.direction is not None
    assert pinned.direction.ref == "release"
    assert make_profile("file:///s").direction is None


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ('repo = "git@gitlab.com:acme/direction.git"', "must be a github.com repository"),
        ('repo = "git@github.com:acme/d.git"\nprofile = "../x.toml"', "path inside the repository"),
        ('repo = "git@github.com:acme/d.git"\nprofile = "/etc/x.toml"', "path inside the repository"),
        ('repo = "git@github.com:acme/d.git"\nbranch = "x"', "unknown key"),
        ('profile = "profiles/x.toml"', "missing key 'repo'"),
    ],
)
def test_direction_is_validated(table, message):
    with pytest.raises(_profile.ProfileError, match=message):
        _profile.parse(make_profile("file:///s").text + f"\n[direction]\n{table}\n", "t")


def test_direction_requires_auto():
    text = make_profile("file:///s", auto=False).text + '\n[direction]\nrepo = "git@github.com:acme/d.git"\n'
    with pytest.raises(_profile.ProfileError, match=r"\[direction\] requires \[deploy\] auto"):
        _profile.parse(text, "t")


async def test_a_new_pair_deploys_and_records_both_shas(directed, capsys):
    directed.record(OLD_SHA)
    result = await directed.tick()
    assert result.startswith(f"deployed {SHA} with direction {DIRECTION_SHA}")
    assert [sha for _, sha in directed.fetched] == [SHA, DIRECTION_SHA]
    assert directed.last["sha"] == SHA and directed.last["direction_sha"] == DIRECTION_SHA
    assert directed.failed is None


async def test_only_the_direction_moving_deploys(directed):
    directed.record(SHA, OLD_DIRECTION_SHA)
    await directed.tick()
    assert len(directed.slot_calls) == 1 and directed.slot_calls[0]["ref"] == SHA
    assert directed.last["direction_sha"] == DIRECTION_SHA


async def test_only_the_engine_moving_deploys(directed):
    directed.record(OLD_SHA, DIRECTION_SHA)
    await directed.tick()
    assert len(directed.slot_calls) == 1


async def test_the_same_pair_is_up_to_date(directed, capsys):
    directed.record(SHA, DIRECTION_SHA)
    assert await directed.tick() == f"up to date at {SHA} with direction {DIRECTION_SHA}"
    assert not directed.deployed and directed.fetched == []


async def test_an_old_last_json_without_direction_sha_deploys_once(directed):
    directed.record(SHA)
    await directed.tick()
    assert len(directed.slot_calls) == 1 and directed.last["direction_sha"] == DIRECTION_SHA
    await directed.tick()
    assert len(directed.slot_calls) == 1


async def test_the_deployed_slots_and_factory_get_the_direction_profile_text(directed):
    directed.ship_profile(directed.profile.text + "\n# from the engine tree\n")  # must lose
    await directed.tick()
    (slots,), (factory,) = directed.slot_calls, directed.factory_calls
    assert slots["profile"] is factory["profile"]
    assert slots["profile"].text.endswith("# from direction\n")
    # What lands in a pod is the direction text, with the engine tree's code.
    assert slots["profile"].deployment_text().endswith("# from direction\n")
    assert slots["src"] == directed.tree / "src"


async def test_the_standards_default_to_the_engine_tree_and_a_relative_dir_resolves_there(directed):
    """The name is kept (the review contract forbids removing a test); the old behaviour is gone.

    The engine tree's `standards/` is never read: the direction repository's `standards/` is the default and
    a relative `[standards] dir` resolves beside the profile, in the direction repository.
    """
    for tree, marker in (
        (directed.tree, "ENGINE-TREE-MARKER"),
        (directed.direction_tree, "DIRECTION-MARKER"),
    ):
        (tree / "standards").mkdir()
        (tree / "standards" / "engineering.md").write_text(f"# {marker}\n")
        (tree / "standards" / "security.md").write_text("# s\n")
    await directed.tick()
    files = _profile.parse(directed.slot_calls[0]["profile"].deployment_text()).captured_standards()
    assert "DIRECTION-MARKER" in files["engineering.md"]
    assert "ENGINE-TREE-MARKER" not in files["engineering.md"]

    own = directed.direction_tree / "own"
    own.mkdir()
    (own / "engineering.md").write_text("# OWN-DIR-MARKER\n")
    (own / "security.md").write_text("# s\n")
    directed.ship_direction_profile(directed.profile.text + '\n[standards]\ndir = "own"\n')
    directed.runs.clear()
    await directed.tick()
    files = _profile.parse(directed.slot_calls[1]["profile"].deployment_text()).captured_standards()
    assert "OWN-DIR-MARKER" in files["engineering.md"]


async def test_the_ref_picks_the_direction_branch(directed):
    directed.profile = make_direction_profile(f"file://{directed.state}", ref="release")
    directed.ship_direction_profile()  # the direction file carries the same [direction] (ref included)
    directed.direction_refs["release"] = "f" * 40
    await directed.tick()
    assert directed.last["direction_sha"] == "f" * 40
    assert [sha for _, sha in directed.fetched] == [SHA, "f" * 40]


async def test_an_unreadable_direction_fails_the_tick_and_deploys_nothing(directed):
    directed.direction_fetch_error = "git fetch of dddd failed: not found"
    with pytest.raises(DeployError, match="git fetch"):
        await directed.tick()
    assert not directed.deployed and directed.last is None
    assert directed.failed["sha"] == SHA and directed.failed["direction_sha"] == DIRECTION_SHA
    assert directed.failed["attempts"] == 1 and "git fetch" in directed.failed["last_error"]


async def test_a_direction_head_that_cannot_be_resolved_fails_the_tick(directed):
    directed.direction_gh.installed = False
    with pytest.raises(DeployError, match="direction repo acme/direction cannot be read, nothing deployed"):
        await directed.tick()
    assert not directed.deployed and directed.last is None


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (None, "is not in the direction repository"),
        ("name = 'x'\nnot toml [", "not valid TOML"),
        ("bogus = 1\n", "unknown top-level key"),
    ],
)
async def test_an_absent_or_invalid_direction_profile_fails_the_tick(directed, text, message):
    path = directed.direction_tree / "profiles" / f"{directed.profile.name}.toml"
    if text is None:
        path.unlink()
    elif text.startswith("bogus"):  # a valid profile with a key before its first table
        path.write_text(text + directed.profile.text)
    else:
        path.write_text(text)
    with pytest.raises(DeployError, match=message):
        await directed.tick()
    assert not directed.deployed and directed.last is None  # never the pod's profile
    assert directed.failed["attempts"] == 1


@pytest.mark.parametrize("change", ["drop", "elsewhere"])
async def test_a_direction_profile_that_changes_its_own_direction_fails_the_tick(directed, change):
    # qa: a direction file without [direction] deployed the deployer with direction off; every later direction
    # commit was then ignored with no error. A move is two-sided: the old repo names the new one, and the new
    # one must name itself, or the deployer would silently follow another repo.
    text = directed.profile.text
    start = text.index("[direction]")
    end = text.find("\n[", start + 1)
    table = text[start:] if end == -1 else text[start:end]
    if change == "drop":
        directed.ship_direction_profile(text.replace(table, ""))
        match = r"must keep a \[direction\]"
    else:
        # The old repo moves to acme/new-direction, which names acme/elsewhere.
        directed.ship_direction_profile(moved_text(directed))
        directed.ship_moved_profile(text.replace("acme/direction.git", "acme/elsewhere.git"))
        match = (
            f"profiles/work.toml at {DIRECTION_SHA} of acme/direction moves \\[direction\\] to "
            f"acme/new-direction, but profiles/work.toml at {MOVED_SHA} of acme/new-direction names "
            "acme/elsewhere, profiles/work.toml, ref default: a move needs the new profile to name its own "
            "repo; nothing deployed"
        )
    if change == "drop":
        with pytest.raises(DeployError, match=match):
            await directed.tick()
    else:
        # Refused rather than failed: the new repo fixes it with a commit, which is not a new counted pair.
        await refused_move(directed, match)
    assert not directed.deployed


async def test_a_direction_profile_naming_the_same_repo_over_https_is_the_same_direction(directed):
    text = directed.profile.text
    directed.ship_direction_profile(
        text.replace("git@github.com:acme/direction.git", "https://github.com/acme/direction")
    )
    await directed.tick()
    assert directed.deployed


async def test_a_direction_profile_for_another_name_fails_the_tick(directed):
    directed.ship_direction_profile(
        directed.profile.text.replace(f'name = "{directed.profile.name}"', 'name = "other"')
    )
    with pytest.raises(DeployError, match="is profile 'other'"):
        await directed.tick()
    assert not directed.deployed


async def test_failures_are_counted_per_pair(directed):
    directed.direction_fetch_error = "boom"
    for _ in range(_deployer.MAX_ATTEMPTS):
        with pytest.raises(DeployError):
            await directed.tick()
    assert directed.failed["attempts"] == _deployer.MAX_ATTEMPTS
    assert "giving up" in await directed.tick()
    # A new direction commit is a new pair: the count starts again.
    directed.direction_gh.head_sha = "9" * 40
    with pytest.raises(DeployError):
        await directed.tick()
    assert directed.failed["attempts"] == 1


async def test_a_failing_direction_commit_blocks_the_deploy(directed):
    directed.direction_gh.statuses = [{"context": "direction/profile-pins", "state": "failure"}]
    result = await directed.tick()
    assert result == f"skipped direction {DIRECTION_SHA}: direction/profile-pins failing"
    assert not directed.deployed and directed.fetched == [] and directed.failed is None


async def test_a_pending_direction_commit_waits(directed):
    directed.direction_gh.statuses = [{"context": "direction/profile-pins", "state": "pending"}]
    assert "direction/profile-pins pending; retrying next tick" in await directed.tick()
    assert not directed.deployed


async def test_a_direction_commit_without_statuses_deploys(directed):
    directed.direction_gh.statuses = []
    await directed.tick()
    assert directed.deployed


async def test_a_failing_engine_commit_still_blocks_with_a_direction(directed):
    directed.gh.statuses = [{"context": "factory/verifier", "state": "failure"}]
    assert (await directed.tick()).startswith(f"skipped {SHA}")
    assert not directed.deployed


# --- [direction]: a commit moves it to another repository ---------------------------------------


def moved_text(world: World, *, to: str = "git@github.com:acme/new-direction.git") -> str:
    return world.profile.text.replace("git@github.com:acme/direction.git", to)


async def refused_move(world: World, match: str) -> str:
    """Tick on a move the new repo refuses: said once, recorded, nothing deployed and no failed attempt."""
    result = await world.tick()
    assert re.search(match, result) and result.endswith("; leaving it for the next tick"), result
    assert result.count("next tick") == 1, result
    run = world.runs[-1]  # the attempt `tick` ran
    assert run.phase == "SUCCEEDED" and run.output["refused"] in result
    # The run succeeds, so its report is the only place outside the pod log that says why nothing deployed.
    report = _deployer._describe_outcome(run.output)
    assert run.output["refused"] in report and report.count("next tick") == 1, report
    assert not world.deployed and world.last is None and world.failed is None
    return result


@pytest.fixture
def moving(directed):
    """The old repo's profile names acme/new-direction, whose own profile names itself."""
    directed.ship_direction_profile(moved_text(directed) + "\n# from new direction\n")
    directed.ship_moved_profile(moved_text(directed) + "\n# from new direction\n")
    return directed


async def test_a_move_both_repos_agree_on_deploys_from_the_new_repo(moving):
    result = await moving.tick()
    assert result.startswith(f"deployed {SHA} with direction {MOVED_SHA}")
    (slots,) = moving.slot_calls
    assert slots["profile"].direction.repo == "git@github.com:acme/new-direction.git"
    assert slots["profile"].text.endswith("# from new direction\n")
    assert moving.last["direction_sha"] == MOVED_SHA
    assert f"direction moved: acme/direction -> acme/new-direction at {MOVED_SHA}" in moving.said
    # The old repo is read once (to find the move) and not deployed from again after it.
    assert len(moving.slot_calls) == len(moving.factory_calls) == 1
    # The redeployed deployer reads the new repo and has nothing to redo.
    moving.profile = _profile.parse(slots["profile"].deployment_text(), "work+moved")
    assert await moving.tick() == f"up to date at {SHA} with direction {MOVED_SHA}"


async def test_a_move_the_new_profile_does_not_name_is_refused(moving):
    moving.ship_moved_profile(moving.profile.text + "\n# names the old repo\n")
    await refused_move(moving, "names acme/direction, profiles/work.toml, ref default: a move needs")


async def test_a_move_the_new_profile_without_direction_is_refused(moving):
    moving.ship_moved_profile(moving.profile.text.split("[direction]")[0])
    await refused_move(moving, r"names no \[direction\]: a move needs the new profile")


@pytest.mark.parametrize("failure", ["fetch error", "app not installed"])
async def test_a_move_to_an_unreadable_repo_deploys_nothing(moving, failure):
    if failure == "fetch error":
        moving.moved_fetch_error = "git fetch of cccc failed: not found"
        reason = "git fetch of cccc failed"
    else:
        moving.moved_gh.installed = False
        reason = "not installed"
    # Not a failed attempt (#180): installing the App or fixing the new repo does not change the counted pair,
    # so counting it would give up on the move for good after MAX_ATTEMPTS ticks.
    message = await refused_move(
        moving,
        re.escape("[direction] move to acme/new-direction refused: acme/new-direction cannot be read ("),
    )
    assert reason in message and "nothing deployed" in message
    assert "Install the GitHub App on acme/new-direction or fix [direction] in acme/direction." in message


@pytest.mark.parametrize(
    ("text", "message"),
    [(None, "is not in the direction repository"), ("name = 'x'\nnot toml [", "not valid TOML")],
)
async def test_a_move_to_a_repo_without_a_usable_profile_is_refused(moving, text, message):
    path = moving.moved_tree / "profiles" / f"{moving.profile.name}.toml"
    path.unlink() if text is None else path.write_text(text)
    result = await refused_move(moving, message)
    assert "(new direction acme/new-direction)" in result


async def test_a_move_to_a_profile_of_another_name_is_refused(moving):
    moving.ship_moved_profile(moving.profile.text.replace('name = "work"', 'name = "other"'))
    await refused_move(moving, r"is profile 'other'.*\(new direction acme/new-direction\)")


async def test_a_move_to_a_commit_failing_ci_is_not_deployed(moving):
    moving.moved_gh.statuses = [{"context": "direction/profile-pins", "state": "failure"}]
    result = await moving.tick()
    # Refused by the tick, as the direction repo's own CI is: no deploy run is spent finding it out.
    assert result == f"skipped direction {MOVED_SHA}: direction/profile-pins failing"
    assert moving.runs == [] and moving.fetched == []
    assert not moving.deployed and moving.last is None and moving.failed is None


async def test_a_move_whose_new_commit_fails_ci_after_the_tick_is_refused_by_the_attempt(moving):
    # Green when the tick judged it, failing by the time the attempt deploys: the attempt judges it again.
    assert (await _deployer.run_once(moving.profile, "run-me", moving.app, moving.clock())).startswith(
        "submitted"
    )
    moving.moved_gh.statuses = [{"context": "direction/profile-pins", "state": "failure"}]
    result = await moving.attempt(moving.runs[-1])
    assert result.endswith(
        f"skipped direction {MOVED_SHA}: direction/profile-pins failing; leaving it for the next tick"
    )
    assert _deployer._describe_outcome(moving.runs[-1].output).endswith(
        f"skipped direction {MOVED_SHA}: direction/profile-pins failing; leaving it for the next tick"
    )
    assert not moving.deployed and moving.last is None and moving.failed is None


async def test_a_move_to_a_pending_commit_waits(moving):
    moving.moved_gh.statuses = [{"context": "direction/profile-pins", "state": "pending"}]
    assert "direction/profile-pins pending; retrying next tick" in await moving.tick()
    assert not moving.deployed


async def test_a_move_committed_old_side_first_deploys_once_the_new_side_follows(directed):
    # #180: the owner commits the old repo's [direction] before the new repo names itself. Every tick until
    # then is refused, and none of them counts: they all have the same pair, so counting would give up on it
    # and the new repo's commit (which is not part of the pair) would never be deployed.
    directed.ship_direction_profile(moved_text(directed))
    directed.ship_moved_profile(directed.profile.text)  # still names the old repo
    for _ in range(_deployer.MAX_ATTEMPTS + 1):
        await refused_move(directed, "names acme/direction, profiles/work.toml, ref default: a move needs")
    directed.moved_gh.head_sha = "e" * 40
    directed.ship_moved_profile(moved_text(directed))
    result = await directed.tick()
    assert result.startswith(f"deployed {SHA} with direction {'e' * 40}"), result
    assert f"direction moved: acme/direction -> acme/new-direction at {'e' * 40}" in directed.said


async def test_a_move_whose_new_profile_the_engine_refuses_deploys_once_the_new_repo_fixes_it(moving):
    # Review round 1, finding 1 (C35): the engine check rejecting B's profile is fixed in B, so it is not
    # counted on the (engine, A) pair; otherwise the pair is given up on and the fix in B is never deployed.
    moving.ship_moved_profile("typo_key = 1\n" + moved_text(moving))
    for _ in range(_deployer.MAX_ATTEMPTS + 1):
        await refused_move(
            moving,
            r"unknown top-level key\(s\): typo_key \(new direction acme/new-direction\); nothing deployed",
        )
    moving.moved_gh.head_sha = "2" * 40
    moving.ship_moved_profile(moved_text(moving) + "\n# fixed\n")
    result = await moving.tick()
    assert result.startswith(f"deployed {SHA} with direction {'2' * 40}"), result
    assert f"direction moved: acme/direction -> acme/new-direction at {'2' * 40}" in moving.said


async def test_a_move_whose_new_profile_waits_for_secrets_is_not_a_refusal(moving, monkeypatch):
    # Missing secrets are created by the owner, not fixed by a commit in the new repo: they are reported as
    # waiting, as in the steady case, and not as a refused move.
    needs = {"browser_personal_token": ["claude-browser-personal"]}
    _missing(moving, monkeypatch, needs)
    await moving.tick()
    run = moving.runs[-1]
    assert run.phase == "SUCCEEDED"
    assert run.output == {"deployed": False, "waiting_for_secrets": needs}
    assert not moving.deployed and moving.failed is None


async def test_a_move_to_a_commit_failing_ci_is_never_given_up_on(moving):
    moving.moved_gh.statuses = [{"context": "direction/profile-pins", "state": "failure"}]
    for _ in range(_deployer.MAX_ATTEMPTS + 2):
        assert await moving.tick() == f"skipped direction {MOVED_SHA}: direction/profile-pins failing"
    assert moving.runs == [] and moving.failed is None
    moving.moved_gh.statuses = [{"context": "direction/profile-pins", "state": "success"}]
    assert (await moving.tick()).startswith(f"deployed {SHA} with direction {MOVED_SHA}")


async def test_a_move_to_a_pending_commit_says_it_retries_once_and_is_not_counted(moving):
    moving.moved_gh.statuses = [{"context": "direction/profile-pins", "state": "pending"}]
    for _ in range(_deployer.MAX_ATTEMPTS + 1):
        result = await moving.tick()
        # Not "retrying next tick; leaving it for the next tick": that reads as two retries.
        assert result == f"skipped direction {MOVED_SHA}: direction/profile-pins pending; retrying next tick"
    # A check that stays pending (one that never reports, say) costs no deploy run per tick.
    assert moving.runs == [] and not moving.deployed and moving.failed is None
    moving.moved_gh.statuses = [{"context": "direction/profile-pins", "state": "success"}]
    assert (await moving.tick()).startswith(f"deployed {SHA} with direction {MOVED_SHA}")


async def test_a_move_pending_when_the_attempt_deploys_says_it_retries_once(moving):
    assert (await _deployer.run_once(moving.profile, "run-me", moving.app, moving.clock())).startswith(
        "submitted"
    )
    moving.moved_gh.statuses = [{"context": "direction/profile-pins", "state": "pending"}]
    result = await moving.attempt(moving.runs[-1])
    assert result == f"skipped direction {MOVED_SHA}: direction/profile-pins pending; retrying next tick"
    report = _deployer._describe_outcome(moving.runs[-1].output)
    assert report.endswith("pending; retrying next tick") and report.count("next tick") == 1, report
    assert not moving.deployed and moving.failed is None


async def test_a_failing_move_is_counted_on_the_new_repos_head_too(moving):
    # A move that resolves but fails to deploy is a failed attempt, counted on (engine, old repo, new repo):
    # the fix may be a commit in the new repo, which must start the count again rather than stay given up on.
    moving.slot_rc = 1
    for _ in range(_deployer.MAX_ATTEMPTS):
        with pytest.raises(DeployError):
            await moving.tick()
    assert all(run.pb2.labels["deploy-move"] == MOVED_SHA for run in moving.runs)
    assert moving.failed["attempts"] == _deployer.MAX_ATTEMPTS
    given_up = await moving.tick()
    assert given_up.startswith(
        f"giving up on {SHA} with direction {DIRECTION_SHA} moving to acme/new-direction at {MOVED_SHA} "
        f"after {_deployer.MAX_ATTEMPTS} attempts; waiting for a new commit. Latest failure, run "
    )
    moving.slot_rc = 0
    moving.moved_gh.head_sha = "3" * 40
    assert (await moving.tick()).startswith(f"deployed {SHA} with direction {'3' * 40}")


async def test_a_steady_pair_is_labelled_as_before_a_move_existed(directed):
    # Attempts made before the upgrade carry no move label: a pair that moves nothing keeps their labels,
    # so they still count.
    directed.ship_direction_profile()
    directed.slot_rc = 1
    with pytest.raises(DeployError):
        await directed.tick()
    (run,) = directed.runs
    assert run.pb2.labels == _deployer._pair_labels(directed.profile, SHA, DIRECTION_SHA)
    assert "deploy-move" not in run.pb2.labels


async def test_a_move_naming_the_new_repo_in_another_case_is_the_same_direction(moving):
    # GitHub repository names are case-insensitive: the new repo naming itself `Acme/New-Direction` agrees.
    moving.ship_moved_profile(moved_text(moving, to="https://github.com/Acme/New-Direction"))
    assert (await moving.tick()).startswith(f"deployed {SHA} with direction {MOVED_SHA}")


async def test_the_new_repo_naming_itself_while_the_old_one_does_not_move_is_a_steady_deploy(directed):
    # The deployer never reads a repo the current direction does not name.
    directed.ship_moved_profile(moved_text(directed))
    await directed.tick()
    assert directed.deployed and directed.last["direction_sha"] == DIRECTION_SHA
    assert not [url for url, _ in directed.fetched if "new-direction" in url]


async def test_without_direction_the_tree_profile_and_pod_fallback_are_unchanged(world):
    await world.tick()
    deployed = world.slot_calls[0]["profile"]  # no profile in the tree: the pod's
    assert deployed == world.profile and deployed.deployment_text() == world.profile.deployment_text()
    assert set(world.last) == {"sha", "deployed_at", "envs", "run"}
    assert [url for url, _ in world.fetched if "direction" in url] == []


# --- a push that lands during a deploy ----------------------------------------------------------

NEW_SHA = "c" * 40


@both_paths
async def test_a_head_that_moves_during_the_deploy_is_deployed_by_the_same_run(world, monkeypatch):
    # The webhook drops a push while this run is live, so the run itself must pick it up.
    def push_during_deploy(profile, src, **kw):
        world.factory_calls.append({"profile": profile, "src": src, **kw})
        world.gh.head_sha = NEW_SHA
        return 0

    world.record(OLD_SHA)
    monkeypatch.setattr(_deploy, "deploy_factory", push_during_deploy)
    result = await world.tick()
    assert [call["ref"] for call in world.slot_calls] == [SHA, NEW_SHA]
    assert world.last["sha"] == NEW_SHA and world.last["run"] == world.runs[-1].name
    assert f"deployed {SHA}" in result and f"deployed {NEW_SHA}" in result
    assert not world.state.exists()


@pytest.mark.parametrize("consistent", [False, True], ids=["lease", "listing"])
async def test_a_direction_head_that_moves_during_the_deploy_is_deployed_by_the_same_run(
    directed, monkeypatch, consistent
):
    monkeypatch.setattr(_deployer, "RUN_LISTING_CONSISTENT", consistent)

    def push_during_deploy(profile, src, **kw):
        directed.factory_calls.append({"profile": profile, "src": src, **kw})
        directed.direction_gh.head_sha = OLD_DIRECTION_SHA
        return 0

    monkeypatch.setattr(_deploy, "deploy_factory", push_during_deploy)
    await directed.tick()
    assert len(directed.factory_calls) == 2
    assert directed.last == {**directed.last, "sha": SHA, "direction_sha": OLD_DIRECTION_SHA}


@both_paths
async def test_a_head_that_keeps_moving_is_followed_at_most_three_times(world, monkeypatch):
    heads = iter(c * 40 for c in "123456789")

    def push_during_deploy(profile, src, **kw):
        world.factory_calls.append({"profile": profile, "src": src, **kw})
        world.gh.head_sha = next(heads)
        return 0

    monkeypatch.setattr(_deploy, "deploy_factory", push_during_deploy)
    await world.tick()
    assert len(world.factory_calls) == _deployer.MAX_DEPLOYS_PER_RUN == 3
    # The fourth head is left for the next trigger, which finds it not yet deployed.
    assert world.last["sha"] == "2" * 40 != world.gh.head_sha


@both_paths
@pytest.mark.parametrize("state", ["failure", "pending"])
async def test_a_queued_pair_whose_ci_turned_bad_before_it_ran_does_not_deploy(world, state):
    # The tick saw green and queued the pair; CI on the same sha changed before the run executed.
    message = await _deployer.run_once(world.profile, "run-me", world.app, world.clock())
    assert message.startswith("submitted")
    world.gh.statuses = [{"context": "factory/verifier", "state": state}]
    await world.attempt(world.runs[-1])
    assert not world.deployed and not world.fetched
    assert world.last is None


@both_paths
async def test_a_moved_head_with_failing_ci_is_left_for_the_tick(world, monkeypatch):
    # A follow-up passes the tick's own checks: here the new head's CI is failing.
    def push_during_deploy(profile, src, **kw):
        world.factory_calls.append({"profile": profile, "src": src, **kw})
        world.gh.head_sha = NEW_SHA
        world.gh.statuses = [{"context": "factory/verifier", "state": "failure"}]
        return 0

    monkeypatch.setattr(_deploy, "deploy_factory", push_during_deploy)
    await world.tick()
    assert [call["ref"] for call in world.slot_calls] == [SHA]
    assert world.last["sha"] == SHA


@both_paths
async def test_an_unmoved_head_after_a_deploy_ends_the_run(world):
    world.record(OLD_SHA)
    result = await world.tick()
    assert len(world.factory_calls) == 1
    assert result.startswith(f"deployed {SHA}")


# --- a profile key released together with the code that reads it -------------------------------
#
# The running deployer is the previous engine build. Everything that decides what is deployed (which
# profile keys exist, the slot recipes, the factory envs, the child scripts) must be the code being
# deployed, or a key released with its code is refused, or deployed without what it adds.

WIDGET = '\n[widget]\ncolour = "blue"\n'

# Appended to the copied engine's `_profile.py`: a release that adds [widget], which sets a slot
# recipe variable. Written against this checkout's code, as a real release would be.
_WIDGET_PROFILE = """

def _widget(self):
    return tomllib.loads(self.text).get("widget")


Profile.widget = property(_widget)
_deploy_env_without_widget = Profile.deploy_env


def _deploy_env_with_widget(self, slot):
    env = _deploy_env_without_widget(self, slot)
    if self.widget:
        env["CLAUDE_WIDGET"] = self.widget["colour"]
    return env


Profile.deploy_env = _deploy_env_with_widget
"""

# ... and to its `_deploy.py`: [widget] also enables a factory environment.
_WIDGET_ENVS = """

_factory_envs_without_widget = factory_envs


def factory_envs(profile):
    return _factory_envs_without_widget(profile) | ({"factory-widget"} if profile.widget else set())
"""
_WIDGET_CHILD_ANCHOR = "check_environments(*envs)\n# flyte.deploy"
_WIDGET_CHILD = """
FACTORY_CHILD = FACTORY_CHILD.replace(
    "check_environments(*envs)\\n# flyte.deploy",
    "if _deployer.PROFILE.widget:\\n"
    "    envs += (flyte.TaskEnvironment(name='factory-widget'),)\\n"
    "check_environments(*envs)\\n# flyte.deploy",
)
"""

# Put into every deploy child of the copied engine: no Flyte backend, and a log of what each deployed.
_FLYTE_STUB = """
SLOTS_CHILD, FACTORY_CHILD, APPS_CHILD = (
    child.replace("import os, sys, flyte\\n", "import os, sys, flyte\\n" + _FLYTE_STUB, 1)
    for child in (SLOTS_CHILD, FACTORY_CHILD, APPS_CHILD)
)
"""
_FLYTE_STUB_BODY = r'''
_FLYTE_STUB = """
import asyncio as _asyncio, json as _json, types
from flyteidl2.app import app_definition_pb2 as _pb
flyte.init_from_config = lambda *args, **kw: None


class _App:
    endpoint = "https://factory.example"
    pb2 = types.SimpleNamespace(spec=_pb.Spec())

    def is_active(self):
        return True


class _Deployed:
    def __init__(self, name):
        self.name, self.deployed_app = name, _App()

    def get_name(self):
        return self.name


class _Deployment:
    def __init__(self, envs):
        self.envs, pending = {}, list(envs)
        while pending:
            env = pending.pop()
            self.envs[env.name] = _Deployed(env.name)
            pending.extend(env.depends_on)

    def summary_repr(self):
        return ""


def _stub_deploy(*envs, dry_run):
    deployment = _Deployment(envs)
    if dry_run and not dry:  # an app's "unchanged?" probe in a real deploy: not a deploy
        return [deployment]
    with open(os.environ["TEST_DEPLOY_LOG"], "a") as log:
        entry = {"envs": sorted(deployment.envs), "widget": os.environ.get("CLAUDE_WIDGET")}
        log.write(_json.dumps(entry) + "\\n")
    return [deployment]


flyte.deploy = _stub_deploy


# The control plane has no app: the apps stage finds nothing to stop.
class _NoApps:

    @staticmethod
    def listall(limit=100):
        return []

    @staticmethod
    def get(name):
        from connectrpc.code import Code
        from connectrpc.errors import ConnectError

        if name in ("factory-mcp", "factory-webhook"):  # polled until active; the webhook's URL is read
            return _App()
        raise ConnectError(Code.NOT_FOUND, name)


import flyte.remote as _remote
# The deployed factory-mcp equals the planned one only when a test says so: else it is deployed, as before the
# unchanged check.
_NoApps._app_specs_are_equal = staticmethod(
    lambda old, new: _asyncio.sleep(0, os.environ.get("TEST_MCP_UNCHANGED") == "1")
)
_remote.App = _NoApps
"""
'''


def real_engine(world, monkeypatch, *, knows: tuple[str, ...] = (), widget: bool = False, child: bool = True):
    """Make the fetched engine a copy of this package, run for real down to `flyte.deploy` (stubbed).

    `knows` adds top-level keys its `parse` accepts; `widget` makes it the release that adds [widget],
    and `child=False` leaves the factory env [widget] enables out of its factory child (a broken release).
    """
    package = world.tree / "src" / "flyte_agent_factory"
    shutil.copytree(PACKAGE, package, ignore=shutil.ignore_patterns("__pycache__"))
    profile_py, deploy_py = package / "_profile.py", package / "_deploy.py"
    source = profile_py.read_text()
    anchor = '            "board",\n'
    assert source.count(anchor) == 1  # the known top-level keys in `parse`
    known = "".join(f'            "{key}",\n' for key in (*knows, *(("widget",) if widget else ())))
    profile_py.write_text(source.replace(anchor, anchor + known) + (_WIDGET_PROFILE if widget else ""))
    deploy_source = deploy_py.read_text()
    assert deploy_source.count(_WIDGET_CHILD_ANCHOR) == 1
    if widget:
        deploy_source += _WIDGET_ENVS + (_WIDGET_CHILD if child else "")
    deploy_py.write_text(deploy_source + _FLYTE_STUB_BODY + _FLYTE_STUB)
    world.deploy_log = world.tree.parent / "deploy-log.jsonl"
    monkeypatch.setenv("TEST_DEPLOY_LOG", str(world.deploy_log))
    monkeypatch.setattr(_deploy, "check_in_tree", REAL_CHECK_IN_TREE)
    monkeypatch.setattr(_deploy, "deploy_in_tree", REAL_DEPLOY_IN_TREE)


def deploys(world) -> list[dict[str, Any]]:
    """What the copied engine's deploy children deployed, in order."""
    path = world.deploy_log
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def record_pair(world: World, sha: str, direction_sha: str) -> dict[str, Any]:
    return world.record(sha, direction_sha)


async def test_a_new_key_that_adds_an_env_and_a_slot_variable_deploys_both(directed, monkeypatch, capsys):
    real_engine(directed, monkeypatch, widget=True)
    record_pair(directed, OLD_SHA, DIRECTION_SHA)
    directed.ship_direction_profile(directed.profile.text + WIDGET)
    result = await directed.tick()
    assert result.startswith(f"deployed {SHA} with direction {DIRECTION_SHA}")
    *slots, factory, last = deploys(directed)  # the deployer is a deploy of its own, after the wait
    assert last["envs"] == ["factory-deployer"] and "factory-deployer" not in factory["envs"]
    assert [s["envs"] for s in slots] == [
        ["agent-one", "factory-setup", "sub-one"],
        ["agent-two", "factory-setup", "sub-two"],
    ]
    assert all(s["widget"] == "blue" for s in slots)  # the new recipe variable, from the new code
    assert "factory-widget" in factory["envs"]  # the new env, from the new factory child
    # The successful run reports what the children deployed, including newly introduced envs.
    reported = sorted({env for d in deploys(directed) for env in d["envs"]})
    assert directed.last["envs"] == reported and "factory-widget" in reported
    assert directed.last["sha"] == SHA and directed.failed is None
    assert "widget" in capsys.readouterr().err  # the running deployer says what it did not read
    assert (await directed.tick()).startswith("up to date")
    assert len(deploys(directed)) == 4


async def test_a_deploy_that_leaves_an_unchanged_factory_mcp_running_succeeds(world, monkeypatch, capfd):
    # The engine moved (slot code, say) but factory-mcp would run what it runs: everything else deploys, it
    # is not restarted, and the deploy is a success that counts it as live, URL and all.
    real_engine(world, monkeypatch)
    monkeypatch.setenv("TEST_MCP_UNCHANGED", "1")
    world.record(OLD_SHA)
    assert (await world.tick()).startswith(f"deployed {SHA}")
    *slots, factory, last = deploys(world)
    assert "factory-mcp" not in factory["envs"] and "factory" in factory["envs"]
    assert last["envs"] == ["factory-deployer"]
    assert "factory-mcp" in world.last["envs"] and world.last["sha"] == SHA and world.failed is None
    out = capfd.readouterr()  # the deploy child's output: its own process
    shown = out.out + out.err
    assert "factory-mcp unchanged: not redeployed" in shown and "factory-mcp public URL:" in shown


async def test_a_deploy_that_leaves_an_unchanged_factory_webhook_running_succeeds(world, monkeypatch, capfd):
    # The second app of the factory stage: with a webhook secret in the profile it is left running like
    # factory-mcp, and the release counts it as live with its URL printed.
    real_engine(world, monkeypatch)
    monkeypatch.setenv("TEST_MCP_UNCHANGED", "1")
    world.ship_profile(
        world.profile.text.replace(
            'private_key_secret = "github_key_x"\n',
            'private_key_secret = "github_key_x"\nwebhook_secret = "hook"\n',
        )
    )
    world.record(OLD_SHA)
    assert (await world.tick()).startswith(f"deployed {SHA}")
    *slots, factory, last = deploys(world)
    assert "factory-webhook" not in factory["envs"] and "factory" in factory["envs"]
    assert "factory-webhook" in world.last["envs"] and world.last["sha"] == SHA and world.failed is None
    out = capfd.readouterr()
    shown = out.out + out.err
    assert "factory-webhook unchanged: not redeployed" in shown
    assert "factory-webhook public URL: https://factory.example" in shown
    assert "GitHub webhook URL: https://factory.example/github" in shown


async def test_a_restart_asked_for_deploys_an_unchanged_factory_mcp(world, monkeypatch, capfd):
    real_engine(world, monkeypatch)
    monkeypatch.setenv("TEST_MCP_UNCHANGED", "1")
    # What `ops/deploy_factory.py --restart-mcp` sets.
    monkeypatch.setenv(_deploy_apps.RESTART_APPS_ENV, "factory-mcp")
    world.record(OLD_SHA)
    assert (await world.tick()).startswith(f"deployed {SHA}")
    *slots, factory, last = deploys(world)
    assert "factory-mcp" in factory["envs"]
    out = capfd.readouterr()
    assert "restarting as asked" in out.out + out.err and "factory-mcp unchanged" not in out.out + out.err


async def test_a_new_key_in_the_engine_trees_own_profile_deploys_with_that_engine(world, monkeypatch):
    real_engine(world, monkeypatch, widget=True)
    world.record(OLD_SHA)
    world.ship_profile(world.profile.text + WIDGET)
    await world.tick()
    assert [d["widget"] for d in deploys(world)[:2]] == ["blue", "blue"]
    assert "factory-widget" in world.last["envs"] and world.last["sha"] == SHA


async def test_a_typo_key_the_engine_being_deployed_does_not_know_deploys_nothing(directed, monkeypatch):
    real_engine(directed, monkeypatch, widget=True)
    last = record_pair(directed, OLD_SHA, OLD_DIRECTION_SHA)
    directed.ship_direction_profile(directed.profile.text + WIDGET.replace("widget", "widgte"))
    with pytest.raises(DeployError, match=r"unknown top-level key\(s\): widgte"):
        await directed.tick()
    assert deploys(directed) == [] and directed.last == last
    assert directed.failed["attempts"] == 1 and "widgte" in directed.failed["last_error"]


async def test_an_unknown_key_with_the_engine_unchanged_deploys_nothing(directed, monkeypatch):
    # Only the direction moved: the engine to deploy is the running one, which does not know the key.
    real_engine(directed, monkeypatch)
    last = record_pair(directed, SHA, OLD_DIRECTION_SHA)
    directed.ship_direction_profile(directed.profile.text + WIDGET)
    with pytest.raises(DeployError, match=r"unknown top-level key\(s\): widget"):
        await directed.tick()
    assert deploys(directed) == [] and directed.last == last


async def test_an_env_the_engine_plans_but_does_not_deploy_fails_and_is_not_recorded(directed, monkeypatch):
    real_engine(directed, monkeypatch, widget=True, child=False)
    last = record_pair(directed, OLD_SHA, DIRECTION_SHA)
    directed.ship_direction_profile(directed.profile.text + WIDGET)
    with pytest.raises(DeployError, match="did not deploy factory-widget"):
        await directed.tick()
    assert directed.last == last


async def test_with_an_unknown_key_the_deployers_own_tables_are_still_validated(directed):
    text = directed.profile.text.replace("[direction]\n", "[direction]\nbogus = 1\n") + WIDGET
    directed.ship_direction_profile(text)
    with pytest.raises(DeployError, match=r"unknown key\(s\) in \[direction\]: bogus"):
        await directed.tick()
    assert not directed.deployed and directed.profile_checks == []


# --- running the engine tree's own code --------------------------------------------------------


def stub_tree(tmp_path: Path, child: str) -> Path:
    """A tree whose `_deploy_child` is `child`; returns its src/."""
    package = tmp_path / "stub" / "src" / "flyte_agent_factory"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "_deploy_child.py").write_text(child)
    return package.parent


def check(src: Path, text: str = "", base_env: dict[str, str] | None = None) -> list[str]:
    return REAL_CHECK_IN_TREE(src, text, "the profile", tree=None, base_env=base_env or {})


def test_a_tree_without_the_package_is_never_checked_by_the_installed_copy(world, tmp_path, monkeypatch):
    # The installed copy accepts this profile; only the guard stops it vouching for a tree it is not.
    assert _deploy_child.load(world.profile.deployment_text(), "t", None) == world.profile
    # An interpreter with a copy of the package installed: this checkout's `src`, after the tree's own path.
    installed = Path(_deploy_child.__file__).resolve().parents[1]
    python = tmp_path / "python"
    python.write_text(f'#!/bin/sh\nPYTHONPATH="$PYTHONPATH:{installed}" exec {sys.executable} "$@"\n')
    python.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(python))
    (tmp_path / "empty").mkdir()
    with pytest.raises(DeployError, match="refuses the profile: imported .*, not the engine tree at"):
        check(tmp_path / "empty", world.profile.deployment_text())


@pytest.mark.parametrize("stdout", ["", "garbage", '{"envs": []}', "[1, 2]", '["ok", ""]'])
def test_a_check_that_prints_no_list_of_names_is_a_deploy_error(tmp_path, stdout):
    src = stub_tree(tmp_path, f"print({stdout!r})\n")
    with pytest.raises(DeployError, match="not a list of environment names"):
        check(src)


def test_a_check_that_crashes_reports_the_end_of_its_stderr(tmp_path):
    lines = [
        "Traceback (most recent call last):",
        "  ProfileError: unknown top-level key(s): widgte",
        "  x",
        "  y",
    ]
    src = stub_tree(tmp_path, f"import sys\nprint({chr(10).join(lines)!r}, file=sys.stderr)\nsys.exit(3)\n")
    with pytest.raises(DeployError, match="widgte"):
        check(src)


def test_a_check_reports_the_whole_message_the_child_wrote(world, monkeypatch):
    real_engine(world, monkeypatch)
    text = world.profile.text + WIDGET + "\n[gadget]\nx = 1\n"
    with pytest.raises(DeployError) as exc:
        _deploy.check_in_tree(world.tree / "src", text, "the profile", tree=world.tree, base_env={})
    assert (
        str(exc.value)
        == "the engine being deployed refuses the profile: unknown top-level key(s): gadget, widget"
    )


def test_the_tree_child_gets_only_the_tree_on_its_path_and_no_profile_selection_or_app_key(tmp_path):
    src = stub_tree(
        tmp_path,
        "import json, os, sys\n"
        "names = ('AGENT_FACTORY_PROFILE', 'AGENT_FACTORY_PROFILE_TOML',\n"
        "         'GITHUB_APP_PRIVATE_KEY', 'PYTHONPATH')\n"
        "print(json.dumps([f'{n}={os.environ.get(n)}' for n in names] + [f'stdin={sys.stdin.read()}']))\n",
    )
    base = {
        "AGENT_FACTORY_PROFILE": "/elsewhere/mine.toml",
        "AGENT_FACTORY_PROFILE_TOML": "name = 'pod'",
        "GITHUB_APP_PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----",
        "PYTHONPATH": "/elsewhere/src",
        "PATH": "/usr/bin:/bin",
    }
    assert check(src, "name = 'given'", base) == [
        "AGENT_FACTORY_PROFILE=None",
        "AGENT_FACTORY_PROFILE_TOML=None",
        "GITHUB_APP_PRIVATE_KEY=None",
        f"PYTHONPATH={src}",
        "stdin=name = 'given'",
    ]


def test_a_hung_tree_child_is_killed_with_what_it_started(tmp_path, monkeypatch):
    pid_file = tmp_path / "grandchild.pid"
    src = stub_tree(
        tmp_path,
        "import subprocess, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(subprocess.Popen(['sleep', '60']).pid))\n"
        "time.sleep(60)\n",
    )
    # Long enough for the child interpreter to start and write the pid file on a loaded CI shard: a timeout
    # that fires first leaves no grandchild to check, and the test fails without testing the kill.
    monkeypatch.setattr(_deploy, "CHECK_TIMEOUT", 10)
    with pytest.raises(DeployError, match="check in the engine tree did not finish in"):
        check(src)
    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while _alive(pid):
        assert time.monotonic() < deadline, "the deploy child's own child outlived the timeout"
        time.sleep(0.1)


def _alive(pid: int) -> bool:
    """Whether `pid` runs and is not a zombie; a process reaped between two reads of /proc is gone."""
    try:
        return "Z" not in Path(f"/proc/{pid}/stat").read_text().split()[2]
    except (FileNotFoundError, ProcessLookupError):
        return False


def test_alive_handles_a_process_disappearing_during_proc_read(monkeypatch):
    def disappeared(_path):
        raise ProcessLookupError

    monkeypatch.setattr(Path, "read_text", disappeared)
    assert not _alive(123)


def test_a_deploy_that_reports_nothing_is_a_deploy_error(tmp_path):
    src = stub_tree(tmp_path, "")
    with pytest.raises(DeployError, match=f"deploy of {SHA} reported no environment deployed"):
        _deploy.deploy_in_tree(
            src, "", "p", tree=None, project="p", domain="d", ref=SHA, base_env={"PATH": "/usr/bin:/bin"}
        )


@pytest.mark.parametrize(
    "output",
    [
        "{not json",
        "",
        [1, 2],
        "abc",
        None,
        {},
        {"deployed": "true", "envs": ["factory"]},
        {"deployed": True, "envs": None},
        {"deployed": True, "envs": []},
        OSError("unreadable"),
    ],
)
async def test_an_unreadable_success_output_is_treated_as_unknown(world, output):
    world.add_run("SUCCEEDED", labels=_deployer._pair_labels(world.profile, SHA, ""), output=output)
    result = await world.tick()
    assert result.startswith(f"deployed {SHA}")
    assert world.last["sha"] == SHA


async def test_an_unreadable_newest_output_falls_back_to_the_previous_deploy(world):
    world.record(SHA)
    world.add_run(
        "SUCCEEDED", labels=_deployer._pair_labels(world.profile, OLD_SHA, ""), output=OSError("unreadable")
    )
    assert await world.tick() == f"up to date at {SHA}"
    assert not world.deployed


# --- apps, secrets and failure reasons ---------------------------------------------------------


def test_the_deployer_image_carries_kubernetes_for_the_personal_browsers_pod_template():
    packages = [
        p for layer in cast(flyte.Image, _deployer.env.image)._layers for p in getattr(layer, "packages", ())
    ]
    assert any(p.startswith("kubernetes>=") for p in packages)


def test_a_pair_run_has_a_report():
    assert _deployer.deploy_pair.report is True


def _missing(world, monkeypatch, secrets):
    def check_in_tree(src, text, where, *, tree, base_env, diagnostics=None):
        raise _deploy.MissingSecrets("missing Flyte secrets in p/d: browser_personal_token", secrets)

    monkeypatch.setattr(_deploy, "check_in_tree", check_in_tree)


async def test_missing_secrets_end_the_attempt_without_a_release_or_a_failure(world, monkeypatch):
    needs = {"browser_personal_token": ["claude-browser-personal"]}
    _missing(world, monkeypatch, needs)
    world.record(OLD_SHA)
    await world.tick()
    run = world.runs[-1]
    assert run.phase == "SUCCEEDED"
    assert run.output == {"deployed": False, "waiting_for_secrets": needs}
    assert any("browser_personal_token" in line for line in world.said)
    assert not world.deployed and world.last["sha"] == OLD_SHA  # not a release
    failures = await _deployer._failed_attempts(
        world.profile, _deployer._pair_labels(world.profile, SHA, ""), None
    )
    assert failures.count == 0 and failures.newest is None
    release = await _deployer.deployed_pair(world.profile)
    assert release is not None and release[1] == (OLD_SHA, "")


async def test_the_next_tick_waits_for_the_secrets_instead_of_submitting(world, monkeypatch):
    _missing(world, monkeypatch, {"browser_personal_token": ["claude-browser-personal"]})
    await world.tick()
    submitted = len(world.submissions)
    message = await _deployer.run_once(world.profile, "run-2", world.app, world.clock())
    assert message.startswith(f"waiting for secrets at {SHA}")
    assert "browser_personal_token" in message
    assert len(world.submissions) == submitted


async def test_a_created_secret_lets_the_next_tick_submit(world, monkeypatch):
    _missing(world, monkeypatch, {"browser_personal_token": ["claude-browser-personal"]})
    await world.tick()
    world.secrets.add("browser_personal_token")
    message = await _deployer.run_once(world.profile, "run-2", world.app, world.clock())
    assert message.startswith(f"submitted {SHA}")


async def test_a_moved_head_submits_despite_missing_secrets(world, monkeypatch):
    _missing(world, monkeypatch, {"browser_personal_token": ["claude-browser-personal"]})
    await world.tick()
    world.gh.head_sha = NEW_SHA
    message = await _deployer.run_once(world.profile, "run-2", world.app, world.clock())
    assert message.startswith(f"submitted {NEW_SHA}")


# A tick that cannot tell whether the secrets exist falls back to an attempt naming what the last waited for.
async def test_the_next_tick_names_the_secrets_and_still_submits_an_attempt(world, monkeypatch):
    _missing(world, monkeypatch, {"browser_personal_token": ["claude-browser-personal"]})
    await world.tick()
    world.secret_error = Code.UNAVAILABLE
    message = await _deployer.run_once(world.profile, "run-2", world.app, world.clock())
    assert message.startswith(f"submitted {SHA}") and "waiting for secrets: browser_personal_token" in message
    assert any("could not check secret browser_personal_token" in line for line in world.said)


def test_the_pair_report_names_the_secrets_it_waits_for():
    waiting = {"browser_personal_token": ["claude-browser-personal"]}
    text = _deployer._describe_outcome({"deployed": False, "waiting_for_secrets": waiting})
    assert "browser_personal_token (needed by claude-browser-personal)" in text
    assert "deployed a, b" in _deployer._describe_outcome({"deployed": True, "envs": ["a", "b"]})


@pytest.mark.parametrize("populated", [False, True])
async def test_standards_diagnostics_survive_real_fetched_engine_deploy(world, monkeypatch, populated):
    real_engine(world, monkeypatch)
    text = world.profile.text
    if populated:
        directory = world.tree / "standards"
        directory.mkdir()
        (directory / "engineering.md").write_text("# captured rules\n")
        (directory / "security.md").write_text("# security rules\n")
        text += '\n[standards]\ndir = "standards"\n'
    world.ship_profile(text)
    await world.tick()
    output = world.runs[-1].output
    assert output["deployed"] is True
    assert output["standards"]["configured"] is populated
    report = _deployer._report_html(_deployer._describe_outcome(output))
    assert ("no standards configured" in report) is (not populated)
    assert ("no standards configured" in json.dumps(output)) is (not populated)


async def test_old_fetched_engine_without_standards_metadata_is_explicit(world, monkeypatch):
    real_engine(world, monkeypatch)
    child = world.tree / "src/flyte_agent_factory/_deploy_child.py"
    source = child.read_text()
    # Releases before standards metadata accept no extra CLI arguments and only print the env list.
    anchor = "            report = os.environ.get(_deploy.STANDARDS_REPORT_ENV)"
    if anchor in source:
        start = source.index(anchor)
        end = source.index("            print(json.dumps(_deploy.planned_envs(profile)))", start)
        child.write_text(source[:start] + source[end:])
    await world.tick()
    assert world.runs[-1].output["standards"]["configured"] is None
    report = _deployer._describe_outcome(world.runs[-1].output)
    assert "standards metadata unavailable" in report
    assert "no standards configured" not in report


@pytest.mark.parametrize("metadata", [None, "not JSON", "[]", '{"configured": "false"}'])
def test_check_in_tree_missing_standards_metadata_preserves_stdout_protocol(tmp_path, monkeypatch, metadata):
    def run_in_tree(src, args, *, text, base_env, timeout, capture):
        if metadata is not None:
            Path(base_env[_deploy.STANDARDS_REPORT_ENV]).write_text(metadata)
        return 0, 'progress\n["factory"]\n', ""

    monkeypatch.setattr(_deploy, "_run_in_tree", run_in_tree)
    diagnostics: dict[str, Any] = {}
    assert _deploy.check_in_tree(
        tmp_path, "profile", "test", tree=None, base_env={}, diagnostics=diagnostics
    ) == ["factory"]
    assert diagnostics["configured"] is None
    assert "no standards configured" not in json.dumps(diagnostics)


def test_deploy_child_metadata_captures_uncaptured_profile_from_its_origin(tmp_path, monkeypatch, capsys):
    path = tmp_path / "engine/profiles/name.toml"
    path.parent.mkdir(parents=True)
    path.write_text(WORK.read_text() + '\n[standards]\ndir = "standards"\n')
    profile = _profile.load(str(path))
    assert not profile.standards_digest
    directory = tmp_path / "engine/standards"
    directory.mkdir()
    for name in ("engineering.md", "security.md"):
        (directory / name).write_text("# origin rules\n")
    # Shipped profiles normally carry a bundle; exercise the metadata branch for one without it.
    monkeypatch.setattr(_deploy_child, "load", lambda *_args: profile)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(read=lambda: profile.text))
    monkeypatch.setattr(_deploy_child, "collect_planned_secrets", lambda *_args: {})
    monkeypatch.setattr(_deploy_child, "find_missing_secrets", lambda *_args: {})
    report = tmp_path / "standards.json"
    monkeypatch.setenv(_deploy.STANDARDS_REPORT_ENV, str(report))
    error = tmp_path / "error"
    assert (
        _deploy_child.main(
            ["check", "--where", str(path), "--error", str(error), "--src", str(PACKAGE.parent)]
        )
        == 0
    )
    assert json.loads(report.read_text()) == {"configured": True}
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == _deploy.planned_envs(profile)
    assert not error.exists()


@pytest.mark.parametrize("populated", [True, False])
def test_direction_capture_log_and_bundle_survive_fetched_tree(tmp_path, monkeypatch, capsys, populated):
    profile = make_direction_profile(f"file://{tmp_path}/state")
    assert profile.direction is not None
    origin = tmp_path / "direction"
    path = origin / profile.direction.profile
    path.parent.mkdir(parents=True)
    path.write_text(profile.text)
    if populated:
        (origin / "standards").mkdir()
        (origin / "standards/engineering.md").write_text("private direction rules")
        (origin / "standards/security.md").write_text("private security rules")
    git("init", "-q", "-b", "main", cwd=origin)
    git("add", ".", cwd=origin)
    git("commit", "-qm", "direction", cwd=origin)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=origin, check=True, capture_output=True, text=True
    ).stdout.strip()
    monkeypatch.setattr(_github, "clone_url", lambda *_args: str(origin))
    fetched = []
    real_fetched_tree = _deploy.fetched_tree

    @contextlib.contextmanager
    def fetched_tree(url, ref):
        with real_fetched_tree(url, ref) as tree:
            fetched.append(tree)
            yield tree

    monkeypatch.setattr(_deploy, "fetched_tree", fetched_tree)
    app = cast(
        _github.GithubApp, SimpleNamespace(installation_token=lambda _repo, _permissions=None: "unused-token")
    )
    shipped = _deployer._direction_profile(profile, app, sha)
    assert fetched and not fetched[0].exists()
    deployed = _profile.parse(shipped.deployment_text(), _profile.TOML_ENV)
    files = deployed.captured_standards()
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if "direction standards captured" in line]
    if populated:
        assert files == {
            "engineering.md": "private direction rules",
            "security.md": "private security rules",
        }
        assert len(lines) == 1
        assert "acme/direction" in lines[0] and profile.direction.profile in lines[0]
        assert sha in lines[0] and "2 files" in lines[0]
    else:
        assert files == {}
        assert not lines
        assert "no standards configured" in captured.err
    assert "private direction rules" not in captured.out
    assert "private security rules" not in captured.out
    assert "unused-token" not in captured.out


# --- a deploy repo the App is not installed on: anonymous reads, a lock held elsewhere ---------


@pytest.fixture
def public(world, monkeypatch):
    """A world whose deploy repo is public, without the App; its head is read by `git ls-remote`."""
    world.gh.installed = False
    # The App has no installation anywhere, so nothing but an anonymous read can reach the deploy repo.
    world.gh.installations = []
    world.public_heads["acme/factory"] = SHA
    world.anonymous = []

    def anonymous_client() -> _github.PublicGithub:
        def handler(request: httpx.Request) -> httpx.Response:
            world.anonymous.append(request)
            response: httpx.Response = world.handler(request)
            return response

        return real_public(client=httpx.Client(base_url=_github.API, transport=httpx.MockTransport(handler)))

    real_public = _github.PublicGithub
    monkeypatch.setattr(_github, "PublicGithub", anonymous_client)
    return world


async def test_an_uninstalled_deploy_repo_is_read_anonymously_and_cloned_by_its_public_url(public):
    public.profile = make_direction_profile(f"file://{public.state}")
    public.ship_direction_profile()
    await public.tick()
    assert public.last["sha"] == SHA
    assert ("https://github.com/acme/factory.git", SHA) in public.fetched
    # The head came from git, the health from the anonymous client: no credential reached the deploy repo.
    assert public.anonymous and all("authorization" not in r.headers for r in public.anonymous)


@pytest.fixture
def public_via_installation(public):
    """The deploy repo is public and the App is not installed on it, but is installed elsewhere (id 77)."""
    public.gh.installations = [{"id": 90}, {"id": 77}]
    return public


def _status_reads(world) -> list[httpx.Request]:
    return [r for r in world.gh.requests if r.url.path.endswith("/status")]


async def test_without_any_installation_the_deploy_repo_health_is_read_anonymously(public):
    heads = _deployer._heads(public.profile, public.app)
    assert await _deployer._not_deployable(public.profile, public.app, heads, None)
    assert public.anonymous and all("authorization" not in r.headers for r in public.anonymous)


async def test_the_health_of_an_uninstalled_deploy_repo_is_read_with_an_installation_token(
    public_via_installation,
):
    world = public_via_installation
    heads = _deployer._heads(world.profile, world.app)
    refused, _, _ = await _deployer._not_deployable(world.profile, world.app, heads, None)
    assert refused is None
    reads = _status_reads(world)
    assert reads and world.anonymous == []
    assert all(r.headers["authorization"].startswith("Bearer ghs_") for r in reads)
    # The narrowest token, from the lowest installation, and no secret of its own.
    assert world.token_requests[-1] == {"metadata": "read"}
    assert world.gh.installation_tokens[-1][0] == 77


async def test_the_default_branch_of_an_uninstalled_deploy_repo_is_read_with_an_installation_token(
    public_via_installation,
):
    world = public_via_installation
    world.public_heads.clear()  # `git ls-remote` cannot read it: the REST fallback
    repo, sha, _, _ = _deployer._heads(world.profile, world.app)
    assert (repo, sha) == ("acme/factory", world.gh.head_sha)
    assert world.anonymous == []
    assert world.gh.requests[-1].headers["authorization"].startswith("Bearer ghs_")


def test_a_rate_limit_is_not_a_credential_failure():
    error = _github.GithubError("github GET /x: rate limited (HTTP 403), resets at 2026-12-13T10:00:00Z", 403)
    assert _deployer._find_credential_fix(str(error)) == ""


async def test_the_lock_of_an_uninstalled_deploy_repo_is_held_on_the_state_branch(public):
    public.profile = make_direction_profile(f"file://{public.state}")
    public.ship_direction_profile()
    await public.tick()
    # No repository the App can write is needed: the lease is on the workspace's state branch.
    assert public.lease()["run"] == public.runs[-1].name
    assert not any(method != "GET" for method, _ in public.legacy.requests)


async def test_an_uninstalled_deploy_repo_without_a_direction_repo_deploys_with_the_state_branch_lease(
    public,
):
    # Before #83 this refused ("Install the App", "[direction] repo"): the lock needed an App-writable repo.
    await public.tick()
    assert public.deployed and public.lease()["run"] == public.runs[-1].name


@pytest.mark.parametrize("installed", [True, False])
async def test_an_up_to_date_head_makes_no_rest_call(public, installed):
    public.gh.installed = installed
    public.record(SHA)
    assert (await public.tick()).startswith("up to date")
    assert public.gh.requests == [] and public.direction_gh.requests == [] and public.anonymous == []


@pytest.mark.parametrize(
    ("statuses", "deploys"),
    [
        ([{"context": "ci", "state": "success"}], True),
        ([{"context": "ci", "state": "pending"}], False),
        ([{"context": "ci", "state": "failure"}], False),
        ([], False),
    ],
    ids=["ok", "pending", "failing", "none"],
)
async def test_only_a_commit_whose_ci_passed_deploys(world, statuses, deploys):
    world.gh.statuses, world.gh.check_runs = statuses, []
    message = await world.tick()
    assert world.deployed is deploys
    if not statuses:
        assert "no CI reported" in message


def test_the_deploy_reader_does_not_go_anonymous_on_an_error_other_than_not_installed():
    class App:
        def installation_token(self, repo, permissions=None):
            raise _github.GithubError("server error", status=500)

    with pytest.raises(_github.GithubError, match="server error"):
        _deployer._deploy_reader(cast(_github.GithubApp, App()), "acme/factory")


async def test_a_head_that_moves_while_waiting_for_the_lock_is_left_for_the_next_tick(world, monkeypatch):
    submitted = await _deployer.run_once(world.profile, "run-me", world.app, world.clock())
    assert submitted.startswith("submitted")
    run = world.runs[-1]
    heads = _deployer._heads
    calls = []

    def moved_after_the_first_look(profile, app):
        calls.append(1)
        repo, sha, direction_repo, direction_sha = heads(profile, app)
        return (repo, sha if len(calls) == 1 else OLD_SHA, direction_repo, direction_sha)

    monkeypatch.setattr(_deployer, "_heads", moved_after_the_first_look)
    assert await world.attempt(run) == f"{SHA} is no longer the head; leaving it for the next tick"
    assert len(calls) == 2 and not world.deployed
    assert run.output == {"deployed": False}


def _ls_remote(monkeypatch, run):
    monkeypatch.setattr(
        _deploy, "subprocess", SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
    )


@pytest.mark.parametrize(
    ("returncode", "stdout", "expected"),
    [
        (0, f"{SHA}\tHEAD\n", SHA),
        (128, f"{SHA}\tHEAD\n", ""),
        (0, "", ""),
        (0, "not-a-sha\tHEAD\n", ""),
    ],
    ids=["head", "git-failed", "empty", "garbled"],
)
def test_public_head_is_the_sha_git_ls_remote_prints(monkeypatch, returncode, stdout, expected):
    asked = []

    def run(argv, **kwargs):
        asked.append((argv, kwargs))
        return SimpleNamespace(returncode=returncode, stdout=stdout)

    _ls_remote(monkeypatch, run)
    assert _deploy.public_head("acme/factory") == expected
    argv, kwargs = asked[0]
    assert argv == ["git", "ls-remote", "https://github.com/acme/factory.git", "HEAD"]
    assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"


@pytest.mark.parametrize("error", [OSError("no git"), subprocess.TimeoutExpired("git", 60)])
def test_public_head_is_empty_when_git_cannot_run_or_hangs(monkeypatch, error):
    def run(argv, **kwargs):
        raise error

    _ls_remote(monkeypatch, run)
    assert _deploy.public_head("acme/factory") == ""


def _writes_contents(requests: list[dict[str, str]]) -> bool:
    return any(wanted.get("contents") == "write" for wanted in requests)


# --- requirement 4: an App that can only read code deploys ---------------------------------------------


async def test_an_app_with_only_contents_read_admits_and_deploys(public):
    # The failing install of #83: [direction] is the workspace, the deploy repo is not installed, and the App
    # is registered as the bootstrap registers it (`contents: read`).
    public.granted = _bootstrap_github.manifest_permissions()
    public.profile = make_direction_profile(f"file://{public.state}")
    public.ship_direction_profile()
    assert (await public.tick()).startswith(f"deployed {SHA}")
    assert public.deployed and public.lease()["run"] == public.runs[-1].name
    assert public.token_requests and not _writes_contents(public.token_requests)


def test_the_fake_refuses_what_the_old_lock_asked_for(public):
    # Without this the test above would pass on the old code too: the fake must answer GitHub's 422.
    public.granted = {"contents": "read"}
    with pytest.raises(_github.GithubError, match="not granted to this installation") as refused:
        public.app.installation_token("acme/direction", _github.CONTENTS_WRITE)
    assert refused.value.status == 422
    public.app.installation_token("acme/direction", _github.CONTENTS_READ)


async def test_a_fresh_bootstrap_profile_passes_every_lock_and_permission_precondition(
    public, tmp_path, monkeypatch
):
    settings = _bootstrap_base.Settings("h.example.test", "p", "acme/direction", backend="oss")
    text = _bootstrap_profile.render(settings, "12345").replace(
        _bootstrap_profile.ENGINE_REPO_URL, "git@github.com:acme/factory.git"
    )
    profile = _profile.parse(text, "bootstrap")
    assert profile.deploy.auto and profile.direction and profile.direction.repo.endswith("acme/direction.git")
    # The bootstrap's own manifest: no code write (and `_bootstrap_github` is unchanged by #83).
    public.granted = _bootstrap_github.manifest_permissions()
    assert public.granted["contents"] == "read"
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", profile.repo)  # the profile's workspace is the lease remote
    public.profile = profile
    (public.direction_tree / profile.direction.profile).write_text(text)
    _deployer._preflight_lease(profile)
    assert (await public.tick()).startswith(f"deployed {SHA}")
    assert not _writes_contents(public.token_requests)
    assert public.lease()["run"] == public.runs[-1].name
