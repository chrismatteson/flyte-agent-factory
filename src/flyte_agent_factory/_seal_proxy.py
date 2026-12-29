"""The package-index, package-file and git-push policy of a sealed run, served through the relay.

`_seal_relay` owns the listening socket, the per-role key check and the log; it hands each `/index/`,
`/files/` and `/push/` request (the `/k/<key>` prefix already stripped) to `SealProxy.handle`. Allowed here,
and only here: a date-frozen read-only view of the PyPI index with the task project removed, the package
files it links to, and `git push` (never fetch) to the run's own workspace repo. Everything else gets a 403
naming the rule. `handle` returns what happened as an `Outcome`; the relay writes the log line.

Index pages are fetched with `urllib` (small, buffered, parsed). Package files and git traffic are
relayed over asyncio streams instead of `http.client` in a thread: a pack can be large, a git push body
is often chunked, and a stream relays both without buffering or a thread per request. Certificates are
verified (`ssl.create_default_context()`); the client's request is re-framed, never passed on raw, so a
second request cannot ride in a body past the checks. Every response closes the connection.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

from ._seal_shell import normalize_project
from ._seal_spec import SealSpec

logger = logging.getLogger(__name__)

PYPI_SIMPLE = "https://pypi.org/simple"
PYPI_FILES = "https://files.pythonhosted.org"
_JSON_TYPE = "application/vnd.pypi.simple.v1+json"
_HEAD_LIMIT = 1 << 16
_CHUNK = 1 << 16
_IDLE_SECONDS = 120
_UPSTREAM_SECONDS = 30
#: The longest the model may take to start answering a request.
_RESPONSE_SECONDS = 600
_HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-connection", "proxy-authorization", "proxy-authenticate",
    "te", "trailer", "upgrade", "expect", "host",
}  # fmt: skip
_PUSH_SERVICE = "service=git-receive-pack"
_NO_BODY_STATUS = {204, 304}


class _BadRequestError(Exception):
    """The client's request could not be parsed or framed."""


@dataclass(frozen=True)
class _Request:
    method: str
    target: str
    headers: tuple[tuple[str, str], ...]

    def header(self, name: str) -> str:
        for key, value in self.headers:
            if key == name:
                return value
        return ""


@dataclass(frozen=True)
class _Upstream:
    ssl_context: ssl.SSLContext | None
    host: str
    port: int
    base_path: str

    @classmethod
    def parse(cls, url: str, *, allow_http: bool) -> _Upstream:
        parts = urlsplit(url)
        if parts.scheme == "https":
            return cls(
                ssl.create_default_context(), parts.hostname or "", parts.port or 443, parts.path.rstrip("/")
            )
        if parts.scheme == "http" and allow_http:
            return cls(None, parts.hostname or "", parts.port or 80, parts.path.rstrip("/"))
        raise ValueError(f"seal proxy upstream must be an https URL, got {url!r}")


@dataclass(frozen=True)
class Outcome:
    """What one request came to: the relay turns it into a `proxy.jsonl` line."""

    route: str
    status: int
    #: The rule that refused the request; empty when it was served.
    refused: str = ""
    bytes_up: int = 0
    bytes_down: int = 0


def _project_of_filename(filename: str) -> str:
    """Return the normalised project a wheel, sdist or `.metadata` file name belongs to."""
    filename = filename.removesuffix(".metadata")
    if filename.endswith((".whl", ".egg")):
        return normalize_project(filename.split("-")[0])
    stem = re.sub(r"\.(tar\.gz|tar\.bz2|tar\.xz|tgz|zip)$", "", filename)
    return normalize_project(stem.rpartition("-")[0] or stem)


def _parse_head(raw: bytes) -> tuple[str, list[tuple[str, str]]]:
    lines = raw.decode("latin-1").split("\r\n")
    headers = []
    for line in lines:
        # A bare CR or LF would end the line for a lenient upstream parser and smuggle in a header.
        if "\n" in line or "\r" in line:
            raise _BadRequestError("bare line break in the message head")
    for line in lines[1:]:
        if not line:
            continue
        name, sep, value = line.partition(":")
        if not sep:
            raise _BadRequestError(f"malformed header line {line!r}")
        headers.append((name.strip().lower(), value.strip()))
    return lines[0], headers


async def _read_head(reader: asyncio.StreamReader, timeout: float = _IDLE_SECONDS) -> bytes:
    try:
        return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
    except (asyncio.LimitOverrunError, asyncio.IncompleteReadError):
        raise _BadRequestError("incomplete or oversized message head") from None


async def _copy_exact(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, count: int) -> int:
    total = count
    while count > 0:
        chunk = await reader.read(min(count, _CHUNK))
        if not chunk:
            raise asyncio.IncompleteReadError(b"", count)
        writer.write(chunk)
        await writer.drain()
        count -= len(chunk)
    return total


async def _copy_chunked(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> int:
    total = 0
    while True:
        line = await reader.readuntil(b"\r\n")
        writer.write(line)
        total += len(line)
        size = int(line.split(b";")[0], 16)
        if size == 0:
            while (trailer := await reader.readuntil(b"\r\n")) != b"\r\n":
                writer.write(trailer)
                total += len(trailer)
            writer.write(b"\r\n")
            await writer.drain()
            return total + 2
        total += await _copy_exact(reader, writer, size + 2)


async def _copy_body(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    headers: dict[str, str],
    *,
    until_eof: bool,
) -> int:
    """Relay one message body by its own framing and return its size.

    `until_eof` is for a response that declares none.
    """
    if "chunked" in headers.get("transfer-encoding", "").lower():
        return await _copy_chunked(reader, writer)
    if "content-length" in headers:
        try:
            length = int(headers["content-length"])
        except ValueError:
            raise _BadRequestError("bad content-length") from None
        return await _copy_exact(reader, writer, length)
    total = 0
    if until_eof:
        while chunk := await reader.read(_CHUNK):
            writer.write(chunk)
            await writer.drain()
            total += len(chunk)
    return total


def _forward_headers(headers: tuple[tuple[str, str], ...], drop: set[str]) -> bytes:
    return b"".join(f"{name}: {value}\r\n".encode("latin-1") for name, value in headers if name not in drop)


def write_response(
    writer: asyncio.StreamWriter,
    method: str,
    status: int,
    body: bytes,
    content_type: str = "text/plain; charset=utf-8",
) -> int:
    """Queue a complete response (closing the connection after it) and return the body bytes sent."""
    reason = {
        200: "OK",
        400: "Bad Request",
        403: "Forbidden",
        404: "Not Found",
        405: "Method Not Allowed",
        413: "Payload Too Large",
        502: "Bad Gateway",
    }.get(status, "Error")
    head = (
        f"HTTP/1.1 {status} {reason}\r\nContent-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    )
    sent = b"" if method == "HEAD" else body
    writer.write(head.encode() + sent)
    return len(sent)


async def stream_response(
    up_reader: asyncio.StreamReader, writer: asyncio.StreamWriter, method: str
) -> Outcome:
    """Send the upstream's response to the client byte for byte after its head; return status and size.

    The head is rewritten only to say `Connection: close`; a chunked or SSE body keeps its own framing. The
    returned `Outcome` has no route: the caller fills it in.
    """
    status_line, response_headers = _parse_head(await _read_head(up_reader, _RESPONSE_SECONDS))
    status = int(status_line.split(" ", 2)[1])
    writer.write(status_line.encode("latin-1") + b"\r\n")
    writer.write(_forward_headers(tuple(response_headers), _HOP_BY_HOP) + b"Connection: close\r\n\r\n")
    sent, truncated = 0, ""
    if method != "HEAD" and status >= 200 and status not in _NO_BODY_STATUS:
        # The head is out, so a failure now cannot become a 502: the client sees a short body.
        try:
            sent = await _copy_body(up_reader, writer, dict(response_headers), until_eof=True)
        except (_BadRequestError, ValueError, IndexError, asyncio.IncompleteReadError, OSError, TimeoutError):
            logger.warning("seal proxy: the upstream response ended early")
            truncated = "truncated"
    await writer.drain()
    return Outcome("", status, truncated, bytes_down=sent)


class SealProxy:
    """The index, files and push policy of one role; the relay calls `handle` for each such request."""

    def __init__(
        self,
        spec: SealSpec,
        *,
        pypi_simple: str = PYPI_SIMPLE,
        pypi_files: str = PYPI_FILES,
        push_remote: str | None = None,
        push_auth: Callable[[], str] | None = None,
        allow_http_upstreams_for_tests: bool = False,
    ) -> None:
        """Set up the policy for one role.

        `push_auth` returns the `Authorization` header value for the push route. The relay runs outside the
        role, so the push credential never enters it: the role's own `Authorization` header is dropped there
        and this one is added, and it is not logged. Without it the client's header passes through.

        `push_remote` of "" turns the push route off (the spec's remote is used when it is None).
        `allow_http_upstreams_for_tests` lets the three upstreams be plain http, for fake servers; the spec
        can never switch it on.
        """
        self._spec = spec
        self._cutoff = datetime.fromisoformat(spec.index_cutoff)
        self._simple = pypi_simple.rstrip("/")
        self._files = _Upstream.parse(pypi_files, allow_http=allow_http_upstreams_for_tests)
        self._files_base = pypi_files.rstrip("/")
        remote = spec.push_remote if push_remote is None else push_remote
        self._push = _Upstream.parse(remote, allow_http=allow_http_upstreams_for_tests) if remote else None
        self._push_auth = push_auth
        if not allow_http_upstreams_for_tests:
            _Upstream.parse(pypi_simple, allow_http=False)

    async def handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        request: _Request,
        path: str,
        query: str,
        base_url: str,
    ) -> Outcome:
        """Serve one request whose `path` (no key prefix, already checked for `..`) starts with the route.

        `base_url` is where the role reaches the relay for this role (`http://host:port/k/<key>`); package
        file links in the index are rebased onto it.
        """
        if path.startswith("/index/"):
            return await self._serve_index(writer, request, path, base_url)
        if path.startswith("/files/"):
            return await self._files_route(reader, writer, request, path, query)
        if path.startswith("/push/"):
            return await self._push_route(reader, writer, request, path, query)
        return self._deny(writer, request, "none", "unknown-route", 403)

    def _deny(
        self,
        writer: asyncio.StreamWriter,
        request: _Request,
        route: str,
        rule: str,
        status: int,
        detail: str = "",
    ) -> Outcome:
        body = f"denied by seal rule: {rule}\n{detail}".encode()
        return Outcome(route, status, rule, bytes_down=write_response(writer, request.method, status, body))

    def _respond(
        self,
        writer: asyncio.StreamWriter,
        request: _Request,
        route: str,
        status: int,
        body: bytes,
        content_type: str = "text/plain; charset=utf-8",
    ) -> Outcome:
        sent = write_response(writer, request.method, status, body, content_type)
        return Outcome(route, status, bytes_down=sent)

    # --- PyPI index ------------------------------------------------------------------------------

    async def _serve_index(
        self, writer: asyncio.StreamWriter, request: _Request, path: str, base_url: str
    ) -> Outcome:
        rest = path.removeprefix("/index/").removeprefix("simple/").strip("/")
        if request.method != "GET":
            return self._deny(writer, request, "index", "method", 405)
        if not self._spec.allow_index:
            return self._deny(writer, request, "index", "index-disabled", 403)
        # Decide on the name that is looked up, so `<task>%2F` and `<task>%23` are the task project too:
        # the literal-`/` check used to run before `unquote`, and the task-project check after it.
        name = re.split(r"[?#]", unquote(rest))[0].strip("/")
        if not name or "/" in name:
            return self._deny(writer, request, "index", "index-listing", 403)
        project = normalize_project(name)
        if project == self._spec.normalized_project():
            return self._deny(writer, request, "index", "task-project", 403)
        try:
            page = await asyncio.get_running_loop().run_in_executor(None, self._fetch_index, project)
        except urllib.error.HTTPError as error:
            return self._respond(writer, request, "index", error.code, b"upstream index error\n")
        except (OSError, ValueError):
            return self._respond(writer, request, "index", 502, b"upstream index unreachable\n")
        files = self._filter_visible_files(page["files"], project, base_url)
        if _JSON_TYPE in request.header("accept") or "vnd.pypi.simple.latest+json" in request.header(
            "accept"
        ):
            document = {"meta": {"api-version": "1.1"}, "name": page.get("name", project), "files": files}
            body, content_type = json.dumps(document).encode(), _JSON_TYPE
        else:
            body, content_type = (
                _html_page(page.get("name", project), files).encode(),
                "text/html; charset=utf-8",
            )
        return self._respond(writer, request, "index", 200, body, content_type)

    def _fetch_index(self, project: str) -> dict[str, Any]:
        url = f"{self._simple}/{project}/"
        # An empty ProxyHandler: this process may inherit proxy variables meant for the role, not for us.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(url, headers={"Accept": _JSON_TYPE})
        with opener.open(request, timeout=_UPSTREAM_SECONDS) as response:
            page = json.load(response)
        if not isinstance(page, dict) or not isinstance(page.get("files"), list):
            raise ValueError("upstream index page is not PEP 691 JSON")
        page["_url"] = url
        return page

    def _filter_visible_files(
        self, files: list[dict[str, Any]], project: str, base_url: str
    ) -> list[dict[str, Any]]:
        """Files uploaded by the cutoff, with URLs pointing at the relay; anything unclear is dropped."""
        visible = []
        base = f"{base_url}/files/"
        files_host = urlsplit(self._files_base).netloc
        for entry in files:
            try:
                uploaded = datetime.fromisoformat(entry["upload-time"])
                if uploaded.tzinfo is None:
                    uploaded = uploaded.replace(tzinfo=UTC)
                url = urlsplit(urljoin(f"{self._simple}/{project}/", entry["url"]))
                filename = entry["filename"]
            except (KeyError, ValueError, TypeError):
                continue  # no usable upload-time (or url): fail closed
            if uploaded > self._cutoff or url.netloc != files_host:
                continue
            if _project_of_filename(filename) == self._spec.normalized_project():
                continue
            prefix = urlsplit(self._files_base).path.rstrip("/")
            visible.append({**entry, "url": base + url.path.removeprefix(prefix).lstrip("/")})
        return visible

    # --- package files and git push: relayed ----------------------------------------------------

    async def _files_route(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        request: _Request,
        path: str,
        query: str,
    ) -> Outcome:
        if request.method not in ("GET", "HEAD"):
            return self._deny(writer, request, "files", "method", 405)
        if not self._spec.allow_index:
            return self._deny(writer, request, "files", "index-disabled", 403)
        if _project_of_filename(unquote(path.rsplit("/", 1)[-1])) == self._spec.normalized_project():
            return self._deny(writer, request, "files", "task-project", 403)
        rest = path.removeprefix("/files/")
        return await self._relay(
            reader, writer, request, self._files, rest, query, "files",
            drop=_HOP_BY_HOP | {"authorization", "cookie"},
        )  # fmt: skip

    async def _push_route(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        request: _Request,
        path: str,
        query: str,
    ) -> Outcome:
        rest = path.removeprefix("/push/")
        if "git-upload-pack" in path or "git-upload-pack" in query:
            return self._deny(writer, request, "push", "upload-pack", 403)
        if self._push is None:
            return self._deny(writer, request, "push", "push-disabled", 403)
        if not (
            (request.method == "GET" and rest == "info/refs" and query == _PUSH_SERVICE)
            or (request.method == "POST" and rest == "git-receive-pack" and not query)
        ):
            return self._deny(writer, request, "push", "push-only", 403)
        drop, extra = _HOP_BY_HOP, b""
        if self._push_auth is not None:
            # In a thread: the callable may read a token file that another task replaces.
            extra = f"Authorization: {await asyncio.to_thread(self._push_auth)}\r\n".encode("latin-1")
            drop = _HOP_BY_HOP | {"authorization"}
        return await self._relay(
            reader, writer, request, self._push, rest, query, "push", drop=drop, extra_headers=extra
        )

    async def _relay(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        request: _Request,
        upstream: _Upstream,
        rest: str,
        query: str,
        route: str,
        *,
        drop: set[str],
        extra_headers: bytes = b"",
    ) -> Outcome:
        """Send `request` to `upstream` re-framed, and stream the response back; close upstream afterwards."""
        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(
                    upstream.host, upstream.port, ssl=upstream.ssl_context, limit=_HEAD_LIMIT
                ),
                _UPSTREAM_SECONDS,
            )
        except (OSError, TimeoutError):
            return self._respond(writer, request, route, 502, b"upstream unreachable\n")
        sent_up = 0
        try:
            target = f"{upstream.base_path}/{rest}" + (f"?{query}" if query else "")
            host = upstream.host if upstream.port in (80, 443) else f"{upstream.host}:{upstream.port}"
            head = f"{request.method} {target} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n"
            up_writer.write(head.encode() + _forward_headers(request.headers, drop) + extra_headers + b"\r\n")
            await up_writer.drain()
            headers = dict(request.headers)
            if "expect" in headers:
                writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                await writer.drain()
            sent_up = await _copy_body(reader, up_writer, headers, until_eof=False)
            await up_writer.drain()
            outcome = await stream_response(up_reader, writer, request.method)
            return replace(outcome, route=route, bytes_up=sent_up)
        except (
            _BadRequestError,
            ValueError,
            IndexError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ):
            logger.warning("seal proxy: malformed message relaying %s %s", request.method, request.target)
        except (OSError, TimeoutError):
            logger.warning("seal proxy: connection lost relaying %s %s", request.method, request.target)
        finally:
            up_writer.close()
        return Outcome(route, 502, bytes_up=sent_up)


def _html_page(name: str, files: list[dict[str, Any]]) -> str:
    """Return a minimal PEP 503 page with the same links, hashes and `data-requires-python` as the JSON."""
    rows = []
    for entry in files:
        url = entry["url"]
        sha256 = entry.get("hashes", {}).get("sha256")
        attributes = [f'href="{html.escape(url + (f"#sha256={sha256}" if sha256 else ""))}"']
        if entry.get("requires-python"):
            attributes.append(f'data-requires-python="{html.escape(entry["requires-python"])}"')
        yanked = entry.get("yanked")
        if yanked:
            attributes.append(f'data-yanked="{html.escape(yanked if isinstance(yanked, str) else "")}"')
        metadata = entry.get("core-metadata") or entry.get("dist-info-metadata")
        if isinstance(metadata, dict) and metadata.get("sha256"):
            attributes.append(f'data-core-metadata="sha256={html.escape(metadata["sha256"])}"')
        elif metadata:
            attributes.append('data-core-metadata="true"')
        rows.append(f"<a {' '.join(attributes)}>{html.escape(entry['filename'])}</a><br/>")
    title = html.escape(f"Links for {name}")
    return (
        f'<!DOCTYPE html>\n<html><head><meta name="pypi:repository-version" content="1.1">'
        f"<title>{title}</title></head><body><h1>{title}</h1>\n" + "\n".join(rows) + "\n</body></html>\n"
    )
