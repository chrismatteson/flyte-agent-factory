"""GitHub App access: installation tokens, a repo's default-branch head and its commit health.

The deployer uses this to read statuses and fetch source without holding a deploy key; pull-request
work builds on the same token. HTTP is httpx and the JWT is PyJWT: both already in the lock.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, TypeVar
from urllib.parse import quote

import httpx

API = "https://api.github.com"
#: A decoded GitHub REST object. GitHub's schema is large and mostly unread here, so values stay `Any`;
#: the fields the code relies on are checked where they are read (`_field`).
Json = dict[str, Any]
_T = TypeVar("_T")
_TokenKey = tuple[str, frozenset[tuple[str, str]]]
#: Refresh a cached installation token this long before GitHub says it expires.
TOKEN_MARGIN = 5 * 60
#: GitHub allows an App JWT up to 10 minutes; `iat` is set back a minute for clock skew.
_JWT_BACK, _JWT_AHEAD = 60, 9 * 60
_REPO_URL = re.compile(
    r"(?:git@github\.com:|ssh://git@github\.com/|https://(?:[^@/]+@)?github\.com/)([^/]+)/(.+?)(?:\.git)?/?"
)
_FAILING_STATUS = {"failure", "error"}
_NO_PERMISSION = "Resource not accessible by integration"
# A check that needs a human (`action_required`) is not passing. A `stale` one never finished and
# will not on its own: pending, not failing.
_FAILING_CHECK = {"failure", "timed_out", "cancelled", "action_required"}
PER_PAGE = 100
#: A rate-limited call is tried this many times, never waiting longer than `MAX_RATE_WAIT` seconds between
#: tries: a tick that cannot get through in that time fails with the reset time and the next one tries again.
RATE_ATTEMPTS = 3
MAX_RATE_WAIT = 60.0
#: How GitHub words a primary or a secondary rate limit in a 403 body.
RATE_LIMIT_TEXT = re.compile(r"rate limit|abuse detection", re.I)

# Installation-token scopes: each caller mints the least it needs, always for one repository. GitHub adds
# `metadata: read` itself. There is no token with everything the installation was granted (#179):
# `installation_token` refuses missing or empty permissions, and an app made without them can call nothing.
CI_READ: Mapping[str, str] = MappingProxyType({"checks": "read", "statuses": "read", "actions": "read"})
#: Only proves the App is installed on a repository; every installation holds it.
METADATA_READ: Mapping[str, str] = MappingProxyType({"metadata": "read"})
CONTENTS_READ: Mapping[str, str] = MappingProxyType({"contents": "read"})
#: A git push, or a git ref or commit written through the API.
CONTENTS_WRITE: Mapping[str, str] = MappingProxyType({"contents": "write"})
ISSUES_READ: Mapping[str, str] = MappingProxyType({"issues": "read"})
ISSUES_WRITE: Mapping[str, str] = MappingProxyType({"issues": "write"})
PR_WRITE: Mapping[str, str] = MappingProxyType({"pull_requests": "write", "contents": "read"})
VERIFIER: Mapping[str, str] = MappingProxyType({"statuses": "write"})


def session_push_scope(workflows: bool) -> Mapping[str, str]:
    """Return what a session's push token may do; `workflows: write` only when `[github] workflows` is set."""
    return MappingProxyType({"contents": "write", **({"workflows": "write"} if workflows else {})})


def _running(suite: Json) -> bool:
    """Whether a check suite is still running: Actions' always, another App's only once it has runs."""
    if suite["status"] == "completed":
        return False
    actions = (suite.get("app") or {}).get("slug") == "github-actions"
    return actions or suite["latest_check_runs_count"] > 0


def _suite_detail(suite: Json) -> str:
    slug = (suite.get("app") or {}).get("slug")
    return f"{slug + ' ' if slug else ''}check suite {suite['status']}"


def missing_permission(exc: GithubError) -> bool:
    """Whether `exc` is the 403 for an App lacking a permission; a rate limit is a 403 too."""
    return exc.status == 403 and _NO_PERMISSION in str(exc)


class GithubError(RuntimeError):
    """A GitHub call failed. The text never contains a token. `status` is the HTTP status (0 if none)."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class AppNotInstalled(GithubError):
    """The GitHub App has no installation on the repository: no token can reach it, however scoped."""


def _error_detail(response: httpx.Response) -> str:
    """GitHub's `message` plus each `errors[]` entry.

    A 422's `message` alone ("Validation Failed") hides the cause.
    """
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    parts = [str(body.get("message", ""))]
    for error in body.get("errors") or []:
        parts.append(str(error.get("message", "")) if isinstance(error, dict) else str(error))
    return "; ".join(part for part in parts if part)


def _field(body: object, name: str, kind: type[_T], what: str) -> _T:
    """`body[name]` if the 2xx body is an object holding a non-empty `kind` there, else GithubError.

    `_request` cannot require an object (listings such as `GET /pulls` are JSON arrays), so the
    callers that read a field check it here. The message names the field, never the body: a token
    response holds the token.
    """
    value = body.get(name) if isinstance(body, dict) else None
    # bool is an int subclass; `"id": true` is not an installation id.
    if not isinstance(value, kind) or isinstance(value, bool) or value == "":
        raise GithubError(f"github {what}: no usable `{name}` in the response")
    return value  # narrowed to `kind` by the isinstance check above


def parse_repo(url: str) -> str:
    """`owner/repo` from an ssh (`git@github.com:o/r.git`) or https clone URL."""
    match = _REPO_URL.fullmatch(url.strip())
    if not match:
        raise GithubError(f"not a github.com repository URL: {url!r}")
    return f"{match[1]}/{match[2]}"


def require_owner_repo(url: str) -> str:
    """`owner/repo` of a github.com URL, or `GithubError` unless it names exactly one repository."""
    parsed = parse_repo(url)
    # The URL pattern lets a path or spaces through (`.../org/engine/tree/main`): only `owner/repo` reads.
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", parsed):
        raise GithubError(f"not one owner/repo: {url!r}")
    return parsed


def clone_url(repo: str, token: str) -> str:
    """Return the HTTPS URL git authenticates to with an installation token. Secret: never log it."""
    return f"https://x-access-token:{token}@github.com/{repo}.git"


def _retry_wait(response: httpx.Response, error: GithubError, attempt: int, now: float) -> float | None:
    """Seconds to wait before trying again if `response` is a rate limit, None if it is any other failure.

    GitHub says how long in `Retry-After` (seconds), else when the window resets in `x-ratelimit-reset`
    (epoch seconds, meaningful once `x-ratelimit-remaining` is 0); with neither, back off exponentially.
    """
    headers = response.headers
    exhausted = headers.get("x-ratelimit-remaining") == "0"
    if response.status_code == 403:
        # A 403 is a rate limit only when GitHub says so; the missing-permission one must not be retried.
        if missing_permission(error) or not (
            exhausted or "retry-after" in headers or RATE_LIMIT_TEXT.search(str(error))
        ):
            return None
    elif response.status_code != 429:
        return None
    try:
        if "retry-after" in headers:
            return max(float(headers["retry-after"]), 0.0)
        if exhausted:
            return max(float(headers["x-ratelimit-reset"]) - now, 0.0)
    except (KeyError, ValueError):
        pass  # a date-form Retry-After or a mangled header: back off on our own
    return float(2 ** (attempt - 1))


def _reset_at(response: httpx.Response) -> str:
    try:
        reset = datetime.fromtimestamp(float(response.headers["x-ratelimit-reset"]), timezone.utc)
    except (KeyError, ValueError, OverflowError, OSError):
        return "no reset time given"
    return f"resets at {reset:%Y-%m-%dT%H:%M:%SZ}"


class _GithubReader:
    """The read calls the deployer makes, over whichever `_call` the subclass authenticates with."""

    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._http = client or httpx.Client(base_url=API, timeout=30)
        # Injectable so a test of a rate limit takes no real time.
        self._sleep = sleep
        self._clock = clock

    def redact(self, text: str) -> str:
        """`text` with any secret this client holds replaced, for error output."""
        return text

    def _call(self, repo: str, method: str, path: str, **kwargs: Any) -> Any:
        raise NotImplementedError

    def _response(
        self, method: str, path: str, bearer: str, *, headers: dict[str, str] | None = None, **kwargs: Any
    ) -> httpx.Response:
        """Return the response to one call, which is not an error (a 304 is not one).

        A rate limit (429, or a 403 that says so) is waited out and tried again, within `RATE_ATTEMPTS` and
        `MAX_RATE_WAIT`; past them it fails as "rate limited", which is not a credential problem.
        """
        for attempt in range(1, RATE_ATTEMPTS + 1):
            try:
                response = self._http.request(
                    method,
                    path,
                    headers={
                        # No bearer: an anonymous read of a public repository.
                        **({"Authorization": f"Bearer {bearer}"} if bearer else {}),
                        "Accept": "application/vnd.github+json",
                        **(headers or {}),
                    },
                    follow_redirects=True,  # a renamed repo answers 301 (307 for writes) to its new name
                    **kwargs,
                )
            except httpx.HTTPError as exc:
                # A timeout or reset has no status; callers log GithubError, never a raw httpx one.
                raise GithubError(f"github {method} {path}: {type(exc).__name__}") from exc
            if response.status_code < 400:
                return response
            detail = f"github {method} {path}: HTTP {response.status_code} {_error_detail(response)}".strip()
            error = GithubError(self.redact(detail), response.status_code)
            wait = _retry_wait(response, error, attempt, self._clock())
            if wait is None:
                raise error
            if attempt == RATE_ATTEMPTS or wait > MAX_RATE_WAIT:
                limited = f"rate limited (HTTP {response.status_code}), {_reset_at(response)}"
                raise GithubError(f"github {method} {path}: {limited}", response.status_code)
            self._sleep(wait)
        raise AssertionError("unreachable: the last attempt returns or raises")  # pragma: no cover

    def _request(self, method: str, path: str, bearer: str, **kwargs: Any) -> Any:
        """Return the decoded body: an object, or an array for the listing endpoints (`_get_list`)."""
        response = self._response(method, path, bearer, **kwargs)
        if response.status_code == 204:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            # A 2xx that is not JSON (a proxy or captive portal's HTML page) is a failed call like any
            # other, so every caller's GithubError handling covers it.
            raise GithubError(
                f"github {method} {path}: HTTP {response.status_code} body is not JSON", response.status_code
            ) from exc

    def _get(self, repo: str, path: str, **kwargs: Any) -> Json:
        body: Json = self._call(repo, "GET", path, **kwargs)
        return body

    def _get_list(self, repo: str, path: str, **kwargs: Any) -> list[Json]:
        """`_get` for the endpoints that answer a bare JSON array."""
        body: list[Json] = self._call(repo, "GET", path, **kwargs)
        return body

    def _get_all(self, repo: str, path: str, key: str) -> list[Json]:
        """Every item under `key` of a paginated listing: pages of `PER_PAGE` until one is short."""
        items: list[Json] = []
        page = 1
        while True:
            got = self._get(repo, path, params={"per_page": PER_PAGE, "page": page})[key]
            items += got
            if len(got) < PER_PAGE:
                return items
            page += 1

    def _get_pages(self, repo: str, path: str, *, max_pages: int | None = None, **params: Any) -> list[Json]:
        """Every item of a listing that is a bare JSON array (`_get_all` needs an object holding one)."""
        items: list[Json] = []
        page = 1
        while True:
            got = self._get_list(repo, path, params={**params, "per_page": PER_PAGE, "page": page})
            items += got
            if len(got) < PER_PAGE:
                return items
            if max_pages is not None and page >= max_pages:
                logging.getLogger(__name__).warning(
                    "GitHub listing %s truncated at %s pages", path, max_pages
                )
                return items
            page += 1

    def default_branch(self, repo: str) -> str:
        return _field(self._get(repo, f"/repos/{repo}"), "default_branch", str, f"repo {repo}")

    def default_branch_sha(self, repo: str, ref: str = "") -> tuple[str, str]:
        """`(branch, sha)` of the head of branch `ref`, or of the repo's default branch when it is empty."""
        branch = ref or self.default_branch(repo)
        head = self._get(repo, f"/repos/{repo}/commits/{branch}")
        return branch, _field(head, "sha", str, f"head of {repo} {branch}")

    def commit_health(self, repo: str, sha: str) -> tuple[str, str]:
        """`("ok"|"pending"|"failing"|"none", detail)` from the commit's statuses and check-runs.

        Failing wins over pending. The detail names the context that decided it. "none" means
        nothing reported at all. An App without the
        "Checks: read" permission gets 403 on check-runs; health then rests on statuses alone and
        the detail says so, rather than every tick failing.

        A check suite still running also holds the commit pending: Actions creates a dependent job's
        check-run only once its `needs:` finish, and a just-pushed commit's first runs only once its
        jobs are queued, so the runs alone look done (or absent) in between. Another App's suite with
        no runs is ignored (an App that never posts one stays queued forever); an Actions suite counts
        either way. A suites listing the App may not read is ignored too.

        "ok" needs at least one success (a status or a check-run): skipped and neutral runs alongside
        one do not hold it back, but alone they are "none".
        """
        statuses = self._get_all(repo, f"/repos/{repo}/commits/{sha}/status", "statuses")
        try:
            runs = self._get_all(repo, f"/repos/{repo}/commits/{sha}/check-runs", "check_runs")
        except GithubError as exc:
            # Only the missing-permission 403; a rate limit is a 403 too and must fail the tick.
            if not missing_permission(exc):
                raise
            health, detail = _status_health(statuses)
            return health, f"{detail}; check-runs unreadable (the App lacks Checks: read)"
        try:
            suites = self._get_all(repo, f"/repos/{repo}/commits/{sha}/check-suites", "check_suites")
        except GithubError as exc:
            if not missing_permission(exc):
                raise
            suites = []
        running = next((suite for suite in suites if _running(suite)), None)
        if not statuses and not runs:
            if running is not None:
                return "pending", _suite_detail(running)
            return "none", "no statuses or check-runs"
        for status in statuses:
            if status["state"] in _FAILING_STATUS:
                return "failing", f"{status['context']} failing"
        for run in runs:
            if run["status"] == "completed" and run["conclusion"] in _FAILING_CHECK:
                return "failing", f"{run['name']} failing"
        for status in statuses:
            if status["state"] == "pending":
                return "pending", f"{status['context']} pending"
        for run in runs:
            if run["status"] != "completed" or run["conclusion"] == "stale":
                return "pending", f"{run['name']} pending"
        if running is not None:
            return "pending", _suite_detail(running)
        # A skipped or neutral run ran nothing: only a success is evidence the tests passed, so a commit
        # whose every check was skipped (a `paths:` filter, a draft guard) is "none", not "ok".
        passing = len(statuses) + sum(run["conclusion"] == "success" for run in runs)
        if not passing:
            return "none", "no successful check (only skipped or neutral results)"
        return "ok", f"{passing} passing"


class PublicGithub(_GithubReader):
    """Anonymous reads of a public repository: what the deployer has when the App is not installed on it.

    GitHub allows 60 unauthenticated requests an hour per address, so callers read heads some other way
    (`git ls-remote`) and ask for `commit_health` only for a head they mean to deploy.
    """

    def _call(self, repo: str, method: str, path: str, **kwargs: Any) -> Any:
        return self._request(method, path, "", **kwargs)


class AppPublicReader(PublicGithub):
    """Reads of a public repository the App is not installed on, as any installation of the App.

    An installation token authenticates REST reads of a public repo at the authenticated rate limit
    (5000 an hour), not the anonymous 60. `GithubApp.public_reader` makes one.
    """

    def __init__(self, app: GithubApp) -> None:
        super().__init__(app._http, sleep=app._sleep, clock=app._clock)
        self._app = app

    def redact(self, text: str) -> str:
        return self._app.redact(text)

    def _call(self, repo: str, method: str, path: str, **kwargs: Any) -> Any:
        try:
            return self._request(method, path, self._app.public_read_token(), **kwargs)
        except GithubError as exc:
            if missing_permission(exc):
                # GitHub may hold an endpoint (checks, statuses) to the installation's own repositories even
                # for a public one: that call is read anonymously, as before; the others stay authenticated.
                logging.getLogger(__name__).warning(
                    "%s: not readable as an installation; read anonymously", path
                )
                return self._request(method, path, "", **kwargs)
            if exc.status != 401:
                raise
        # The cached token was revoked or expired early: mint another, once.
        return self._request(method, path, self._app.public_read_token(fresh=True), **kwargs)


class GithubApp(_GithubReader):
    """One GitHub App's identity, with an installation token cached per repo and permission set.

    Every call it makes as the installation uses a token limited to `permissions` and to the one repository.
    Without `permissions` only `installation_token` (which names its own) and `scoped` views can reach GitHub.
    """

    def __init__(
        self,
        app_id: str,
        private_key: str,
        *,
        permissions: Mapping[str, str] | None = None,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._app_id = app_id
        self._key = private_key
        super().__init__(client, sleep=sleep, clock=clock)
        #: (repo, permissions) -> (token, expiry epoch). Shared with every `scoped` view of this app.
        self._tokens: dict[_TokenKey, tuple[str, float]] = {}
        #: What `_token` asks for; `scoped` views set their own, so every call through one mints that scope.
        self._permissions: Mapping[str, str] | None = permissions
        #: URL with its query -> (ETag, the body it tagged), for conditional GETs (`issue_comments_since`).
        self._etags: dict[str, tuple[str, list[Json]]] = {}

    def app_jwt(self) -> str:
        now = int(self._clock())
        claims = {"iss": self._app_id, "iat": now - _JWT_BACK, "exp": now + _JWT_AHEAD}
        # Imported here: `_profile` imports this module for `parse_repo`, and images built before the
        # deployer carry no jwt.
        import jwt

        try:
            return jwt.encode(claims, self._key, algorithm="RS256")
        except (jwt.PyJWTError, ValueError) as exc:
            # A malformed key: the class only, as for any other GitHub failure, never key material.
            raise GithubError(f"github app key unusable: {type(exc).__name__}") from exc

    def redact(self, text: str) -> str:
        """`text` with every token this app has handed out replaced, for error output."""
        for token, _ in self._tokens.values():
            text = text.replace(token, "***")
        return text

    def scoped(self, permissions: Mapping[str, str]) -> GithubApp:
        """Return a view of this app whose every call uses a token limited to `permissions` (and to the repo).

        The view reads all its state (HTTP client, key, token cache) live from this app, so `redact` knows
        every token and nothing drifts if the app's client is replaced.
        """
        return _ScopedApp(self, permissions)

    def _token(self, repo: str) -> str:
        if self._permissions is None:
            raise ValueError(
                "this GithubApp names no permissions: make it with `permissions=` or use `scoped`"
            )
        return self.installation_token(repo, self._permissions)

    def installation_token(self, repo: str, permissions: Mapping[str, str], *, fresh: bool = False) -> str:
        """Return a token for `repo` alone, limited to `permissions`, which must name at least one.

        `fresh` skips the cache: the push-token refresh must replace a token that is still valid.
        """
        if not permissions:
            # GitHub reads a request without `permissions` as "everything the installation has" (#179).
            raise ValueError(f"an installation token for {repo} must name its permissions")
        key = (repo, frozenset(permissions.items()))
        cached = self._tokens.get(key)
        if cached and not fresh and self._clock() < cached[1] - TOKEN_MARGIN:
            return cached[0]
        app = self.app_jwt()
        try:
            installation = self._request("GET", f"/repos/{repo}/installation", app)
        except GithubError as exc:
            if "HTTP 404" in str(exc):
                raise AppNotInstalled(
                    f"the GitHub App (id {self._app_id}) is not installed on {repo}", 404
                ) from exc
            raise
        installation_id = _field(installation, "id", int, f"installation of {repo}")
        scope: Json = {"repositories": [repo.split("/", 1)[-1]], "permissions": dict(permissions)}
        issued = self._request("POST", f"/app/installations/{installation_id}/access_tokens", app, json=scope)
        return self._remember(key, issued)

    def _remember(self, key: _TokenKey, issued: object) -> str:
        what = "issued an unusable installation token"
        token = _field(issued, "token", str, what)
        expires_at = _field(issued, "expires_at", str, what)
        try:
            expires = datetime.fromisoformat(expires_at.replace("Z", "+00:00")).timestamp()
        except ValueError as exc:
            # The class only: the body holds the token.
            raise GithubError(
                f"github {what}: `expires_at` is not a timestamp ({type(exc).__name__})"
            ) from exc
        self._tokens[key] = (token, expires)
        return token

    def public_reader(self) -> AppPublicReader | None:
        """Return a reader of public repositories as one of this App's installations, None if it has none."""
        return AppPublicReader(self) if self.public_read_token() else None

    def public_read_token(self, *, fresh: bool = False) -> str:
        """Return a metadata-read token of the installation with the lowest id, "" if the App has none.

        For reading a public repo the App is not installed on: any installation will do, so the choice is
        the lowest id, which does not change from one tick to the next. The token names no repository, so
        one serves every repo read. It is cached like any other (`_tokens`) and adds no secret.
        """
        key = ("", frozenset(METADATA_READ.items()))
        cached = self._tokens.get(key)
        if cached and not fresh and self._clock() < cached[1] - TOKEN_MARGIN:
            return cached[0]
        app = self.app_jwt()
        listed = self._request("GET", "/app/installations", app, params={"per_page": PER_PAGE})
        ids = [i["id"] for i in listed if isinstance(i, dict) and isinstance(i.get("id"), int)]
        if not ids:
            return ""
        issued = self._request(
            "POST",
            f"/app/installations/{min(ids)}/access_tokens",
            app,
            json={"permissions": dict(METADATA_READ)},
        )
        return self._remember(key, issued)

    def _call(self, repo: str, method: str, path: str, **kwargs: Any) -> Any:
        """Make one call as the installation.

        On a 401 the cached token is gone (revoked or expired early): drop it and retry once with a
        fresh one.
        """
        try:
            return self._request(method, path, self._token(repo), **kwargs)
        except GithubError as exc:
            if exc.status != 401:
                raise
        self._forget(repo)
        return self._request(method, path, self._token(repo), **kwargs)

    def _forget(self, repo: str) -> None:
        self._tokens.pop((repo, frozenset((self._permissions or {}).items())), None)

    def workflow_runs(self, repo: str, sha: str, limit: int = 20) -> list[Json]:
        """Return the newest GitHub Actions runs on commit `sha` (needs "Actions: read")."""
        body = self._get(repo, f"/repos/{repo}/actions/runs", params={"head_sha": sha, "per_page": limit})
        return list(body["workflow_runs"])

    def check_runs(self, repo: str, sha: str) -> list[Json]:
        """Every check-run on `sha` (needs "Checks: read"). An Actions job's id is its check-run's id."""
        return self._get_all(repo, f"/repos/{repo}/commits/{sha}/check-runs", "check_runs")

    def job_log(self, repo: str, job_id: int) -> str:
        """Return the log of one Actions job (needs "Actions: read").

        GitHub answers 302 to a short-lived signed URL; `_response` follows it, and httpx drops the
        Authorization header on the cross-host hop.
        """
        path = f"/repos/{repo}/actions/jobs/{job_id}/logs"
        return self._response("GET", path, self._token(repo)).text

    # --- pull requests --------------------------------------------------------------------------

    def _send(self, repo: str, method: str, path: str, **kwargs: Any) -> Json:
        body: Json = self._call(repo, method, path, **kwargs)
        return body

    def app_login(self) -> str:
        body = self._request("GET", "/app", self.app_jwt())
        return _field(body, "slug", str, "App identity") + "[bot]"

    def pull(self, repo: str, number: int) -> Json:
        return self._get(repo, f"/repos/{repo}/pulls/{number}")

    def pull_files(self, repo: str, number: int) -> list[Json]:
        return self._get_pages(repo, f"/repos/{repo}/pulls/{number}/files")

    def merge_pull(self, repo: str, number: int, sha: str) -> Json:
        # GitHub checks the head atomically; a push after our last read must not merge new code.
        return self._send(repo, "PUT", f"/repos/{repo}/pulls/{number}/merge", json={"sha": sha})

    def close_pull(self, repo: str, number: int) -> Json:
        return self._send(repo, "PATCH", f"/repos/{repo}/pulls/{number}", json={"state": "closed"})

    def add_labels(self, repo: str, number: int, labels: list[str]) -> None:
        self._send(repo, "POST", f"/repos/{repo}/issues/{number}/labels", json={"labels": labels})

    def status_at(self, repo: str, sha: str, context: str) -> str:
        # Combined statuses contain only the latest state of each context, unlike /statuses.
        statuses = self._get_all(repo, f"/repos/{repo}/commits/{sha}/status", "statuses")
        state: str = next((s["state"] for s in statuses if s["context"] == context), "pending")
        return state

    def labelled_issues(self, repo: str, label: str) -> list[Json]:
        # A removed label or an unauthorized close must not hide a switch the owner has not reset.
        found = {
            issue["number"]: issue
            for issue in self._get_pages(repo, f"/repos/{repo}/issues", labels=label, state="all")
        }
        for event in self._get_pages(repo, f"/repos/{repo}/issues/events"):
            if event["event"] == "labeled" and (event.get("label") or {}).get("name") == label:
                issue = event["issue"]
                found.setdefault(issue["number"], issue)
        return list(found.values())

    def create_issue(self, repo: str, title: str, body: str, labels: list[str] | None = None) -> Json:
        payload = {"title": title, "body": body, **({"labels": labels} if labels else {})}
        return self._send(repo, "POST", f"/repos/{repo}/issues", json=payload)

    def repo_issues(self, repo: str, *, max_pages: int | None = None) -> list[Json]:
        return [
            issue
            for issue in self._get_pages(repo, f"/repos/{repo}/issues", state="all", max_pages=max_pages)
            if "pull_request" not in issue
        ]

    def open_issues(self, repo: str, label: str) -> list[Json]:
        return [
            issue
            for issue in self._get_pages(repo, f"/repos/{repo}/issues", labels=label, state="open")
            if "pull_request" not in issue
        ]

    def search_issues(self, repo: str, marker: str) -> list[Json]:
        """Search open and closed issues, then check the literal marker (search ignores punctuation)."""
        items: list[Json] = []
        page = 1
        while True:
            response = self._get(
                repo,
                "/search/issues",
                params={
                    "q": f'repo:{repo} is:issue in:body "{marker}"',
                    "per_page": PER_PAGE,
                    "page": page,
                },
            )
            if response.get("incomplete_results"):
                raise GithubError("issue marker search returned incomplete results")
            found = response["items"]
            items.extend(issue for issue in found if marker in (issue.get("body") or ""))
            if len(found) < PER_PAGE:
                return items
            if page * PER_PAGE >= 1000:
                raise GithubError("issue marker search exceeds GitHub's result limit")
            page += 1

    def read_file(self, repo: str, path: str, ref: str = "") -> str:
        """Return the text of `path` in `repo` on its default branch, or at `ref` (a commit or branch)."""
        import base64

        body = self._get(repo, f"/repos/{repo}/contents/{path}", **({"params": {"ref": ref}} if ref else {}))
        if body.get("encoding") != "base64":
            raise GithubError("repository text file is not base64 encoded")
        return base64.b64decode(body["content"]).decode("utf-8")

    def issue(self, repo: str, number: int) -> Json:
        return self._get(repo, f"/repos/{repo}/issues/{number}")

    def commit(self, repo: str, sha: str) -> Json:
        return self._get(repo, f"/repos/{repo}/commits/{sha}")

    def close_issue(self, repo: str, number: int) -> None:
        self._send(repo, "PATCH", f"/repos/{repo}/issues/{number}", json={"state": "closed"})

    def commit_is_on_default_branch(self, repo: str, sha: str) -> bool:
        """Check reachability against the current default branch, not a webhook snapshot."""
        branch = self.default_branch(repo)
        try:
            comparison = self._get(repo, f"/repos/{repo}/compare/{quote(branch, safe='')}...{sha}")
        except GithubError as exc:
            # A force rewrite can make the delivered commit unavailable to compare.
            if exc.status == 404:
                return False
            raise
        return comparison.get("status") in ("identical", "behind")

    def main_commits(self, repo: str) -> list[Json]:
        """Return the last 100 default-branch commits; drift must not walk unbounded history."""
        return self._get_list(
            repo, f"/repos/{repo}/commits", params={"sha": self.default_branch(repo), "per_page": 100}
        )

    def repo_pulls(self, repo: str) -> list[Json]:
        return self._get_pages(repo, f"/repos/{repo}/pulls", state="open")

    def branch_heads(self, repo: str, names: list[str]) -> list[Json]:
        """Return the head commit of each named branch, one call each; a branch that is gone is left out.

        Never list the repository's branches: that is a page per hundred branches plus a commit read each.
        """
        found: list[Json] = []
        for name in names:
            try:
                head = self._get(repo, f"/repos/{repo}/branches/{quote(name, safe='/')}")
            except GithubError as exc:
                if exc.status == 404:
                    continue
                raise
            found.append({"name": name, "commit": head["commit"]["commit"]})
        return found

    def commit_statuses(self, repo: str, sha: str) -> list[Json]:
        """Return the latest status of each context on `sha`."""
        return self._get_all(repo, f"/repos/{repo}/commits/{sha}/status", "statuses")

    def issue_events(self, repo: str, number: int) -> list[Json]:
        return self._get_pages(repo, f"/repos/{repo}/issues/{number}/events")

    def find_pull(self, repo: str, branch: str) -> Json | None:
        """Return the open pull request whose head is `branch` in `repo` itself, if any."""
        owner = repo.split("/")[0]
        found = self._get_list(
            repo, f"/repos/{repo}/pulls", params={"head": f"{owner}:{branch}", "state": "open"}
        )
        return found[0] if found else None

    def open_pulls(self, repo: str) -> list[Json]:
        """Every open pull request of `repo` with its changed files: what the planner treats as occupied."""
        found: list[Json] = []
        for pull in self._get_pages(repo, f"/repos/{repo}/pulls", state="open"):
            files = self._get_pages(repo, f"/repos/{repo}/pulls/{pull['number']}/files")
            found.append(
                {
                    "repo": repo,
                    "number": pull["number"],
                    "url": pull["html_url"],
                    "changed_files": [f["filename"] for f in files],
                }
            )
        return found

    def tracked_paths(self, repo: str) -> set[str]:
        """Return the files of the default branch, from its git tree (the same set `git ls-files` lists)."""
        branch = self.default_branch(repo)
        tree = self._get(repo, f"/repos/{repo}/git/trees/{branch}", params={"recursive": "1"})
        if tree.get("truncated"):
            # A partial list would quietly under-detect mentioned files, so say so instead.
            raise GithubError(f"git tree of {repo} {branch} is truncated; too many files to list")
        return {entry["path"] for entry in tree["tree"] if entry["type"] == "blob"}

    def compare_commits(self, repo: str, base: str, head: str) -> Json:
        """Compare `base...head`: its `status` and the first page (at most `PER_PAGE`) of its `files`."""
        return self._get(
            repo, f"/repos/{repo}/compare/{base}...{head}", params={"per_page": PER_PAGE, "page": 1}
        )

    def list_tree_entries(self, repo: str, sha: str) -> list[Json]:
        """Entries (`path`, `mode`, `type`, `sha`) of one directory of a tree or commit, not its subtrees."""
        body = self._get(repo, f"/repos/{repo}/git/trees/{sha}")
        if body.get("truncated") or not isinstance(body.get("tree"), list):
            raise GithubError(f"git tree {sha} of {repo} is incomplete")
        return list(body["tree"])

    def get_recursive_tree(self, repo: str, sha: str) -> Json:
        """Return a commit's or tree's whole git tree; `truncated` is set when GitHub cut it short."""
        return self._get(repo, f"/repos/{repo}/git/trees/{sha}", params={"recursive": "1"})

    def create_pull(self, repo: str, head: str, base: str, title: str, body: str, *, draft: bool) -> Json:
        payload = {"head": head, "base": base, "title": title, "body": body, "draft": draft}
        return self._send(repo, "POST", f"/repos/{repo}/pulls", json=payload)

    def update_pull(self, repo: str, number: int, title: str, body: str) -> Json:
        return self._send(repo, "PATCH", f"/repos/{repo}/pulls/{number}", json={"title": title, "body": body})

    def mark_ready(self, repo: str, node_id: str) -> None:
        """Take a pull request out of draft. REST cannot; only GraphQL can."""
        query = (
            "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) "
            "{ pullRequest { isDraft } } }"
        )
        result = self._send(repo, "POST", "/graphql", json={"query": query, "variables": {"id": node_id}})
        # GraphQL reports failures as HTTP 200 with an `errors` list.
        if result.get("errors"):
            messages = "; ".join(str(e.get("message", "")) for e in result["errors"])
            raise GithubError(self.redact(f"github POST /graphql: {messages}"), 200)

    def comment(self, repo: str, number: int, body: str) -> Json:
        return self._send(repo, "POST", f"/repos/{repo}/issues/{number}/comments", json={"body": body})

    def update_comment(self, repo: str, comment_id: int, body: str) -> None:
        self._send(repo, "PATCH", f"/repos/{repo}/issues/comments/{comment_id}", json={"body": body})

    def delete_comment(self, repo: str, comment_id: int) -> None:
        """Delete a milestone duplicate created by this App."""
        self._send(repo, "DELETE", f"/repos/{repo}/issues/comments/{comment_id}")

    def comments(self, repo: str, number: int) -> list[Json]:
        comments: list[Json] = []
        page = 1
        while True:
            found = self._get_list(
                repo, f"/repos/{repo}/issues/{number}/comments", params={"per_page": PER_PAGE, "page": page}
            )
            comments.extend(found)
            if len(found) < PER_PAGE:
                return comments
            page += 1

    def issue_comments_since(self, repo: str, number: int, since: str = "") -> list[Json]:
        """Return the issue's comments updated at or after `since` (ISO 8601; "" for all), oldest first.

        Each page is a conditional GET against the ETag this instance last saw for it: GitHub answers
        an unchanged page 304, which does not count against the App's rate limit. So a supervisor
        that asks every minute for the life of a run costs almost nothing while its issue is quiet.
        """
        path = f"/repos/{repo}/issues/{number}/comments"
        comments: list[Json] = []
        page = 1
        while True:
            params: dict[str, Any] = {
                "per_page": PER_PAGE,
                "page": page,
                **({"since": since} if since else {}),
            }
            key = f"{path}?{sorted(params.items())}"
            etag, cached = self._etags.get(key, ("", []))

            def get(etag: str = etag, params: dict[str, Any] = params) -> httpx.Response:
                headers = {"If-None-Match": etag} if etag else {}
                return self._response("GET", path, self._token(repo), headers=headers, params=params)

            try:
                response = get()
            except GithubError as exc:  # as `_call`: a revoked or early-expired token is retried once
                if exc.status != 401:
                    raise
                self._forget(repo)
                response = get()
            if response.status_code == 304:
                found = cached
            else:
                try:
                    found = response.json()
                except ValueError as exc:
                    raise GithubError(
                        f"github GET {path}: HTTP {response.status_code} body is not JSON"
                    ) from exc
                if not isinstance(found, list):
                    raise GithubError(f"github GET {path}: the comment listing is not a list")
                if response.headers.get("etag"):
                    self._etags[key] = (response.headers["etag"], found)
            comments.extend(found)
            if len(found) < PER_PAGE:
                return comments
            page += 1

    def set_status(
        self, repo: str, sha: str, context: str, state: str, description: str, target_url: str
    ) -> None:
        payload: dict[str, str] = {"state": state, "context": context, "description": description[:140]}
        if target_url:
            payload["target_url"] = target_url
        self._send(repo, "POST", f"/repos/{repo}/statuses/{sha}", json=payload)


class _ScopedApp(GithubApp):
    """`GithubApp` for one permission set. Skips `__init__`: every attribute it lacks comes from `parent`."""

    def __init__(self, parent: GithubApp, permissions: Mapping[str, str]) -> None:
        self._parent = parent
        self._permissions = permissions

    def __getattr__(self, name: str) -> Any:  # only reached for state this view does not hold itself
        return getattr(self._parent, name)


def _status_health(statuses: list[Json]) -> tuple[str, str]:
    """Health from commit statuses alone, ranked as `commit_health` ranks them."""
    if not statuses:
        return "none", "no statuses"
    for status in statuses:
        if status["state"] in _FAILING_STATUS:
            return "failing", f"{status['context']} failing"
    for status in statuses:
        if status["state"] == "pending":
            return "pending", f"{status['context']} pending"
    return "ok", f"{len(statuses)} passing"
