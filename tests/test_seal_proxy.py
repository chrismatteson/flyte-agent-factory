import http.client
import json
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from flyte_agent_factory import _seal_proxy, _seal_relay
from flyte_agent_factory._seal_spec import SealSpec
from tests._seal_relay_thread import RelayHandle, RelayThread, make_role

JSON_TYPE = "application/vnd.pypi.simple.v1+json"
BIG = os.urandom(3 * 1024 * 1024)
GIT_BACKEND = (
    Path(subprocess.run(["git", "--exec-path"], capture_output=True, text=True).stdout.strip())
    / "git-http-backend"
)

SPEC = SealSpec.from_mapping(
    {
        "task_repo": "https://example.com/task.git",
        "base_sha": "a" * 40,
        "task_project": "Task_Project",
        "index_cutoff": "2025-03-01",
        "push_remote": "https://example.com/workspace.git",
    }
)


def _entry(host, filename, uploaded, **extra):
    return {
        "filename": filename,
        "url": f"http://{host}/packages/ab/cd/{filename}",
        "hashes": {"sha256": "ff" * 32},
        "requires-python": ">=3.8",
        "upload-time": uploaded,
        **extra,
    }


class _Fake(ThreadingHTTPServer):
    """A local server standing in for an outer service; records what it was sent."""

    daemon_threads = True

    def __init__(self, handler):
        super().__init__(("127.0.0.1", 0), handler)
        self.seen: list[tuple[Any, ...]] = []
        self.responses: dict[str, Any] = {}
        self.pages: dict[str, Any] = {}
        self.root = ""

    @property
    def host(self):
        return f"127.0.0.1:{self.server_address[1]}"

    @property
    def url(self):
        return f"http://{self.host}"


def _serve(handler):
    server = _Fake(handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class _PyPI(BaseHTTPRequestHandler):
    server: _Fake

    def do_GET(self):
        self.server.seen.append((self.path, self.headers.get("Accept")))
        project = self.path.strip("/").split("/")[-1]
        page = self.server.pages.get(project)
        if page is None:
            self.send_error(404)
            return
        body = json.dumps(page).encode()
        self.send_response(200)
        self.send_header("Content-Type", JSON_TYPE)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _Files(BaseHTTPRequestHandler):
    server: _Fake

    def do_GET(self):
        self.server.seen.append((self.path, self.headers.get("Authorization")))
        self.send_response(200)
        self.send_header("Content-Length", str(len(BIG)))
        self.end_headers()
        self.wfile.write(BIG)

    def log_message(self, *args):
        pass


class _Git(BaseHTTPRequestHandler):
    server: _Fake

    def _record(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        if "chunked" in (self.headers.get("Transfer-Encoding") or ""):
            body = b""
            while size := int(self.rfile.readline().split(b";")[0], 16):
                body += self.rfile.read(size)
                self.rfile.readline()
            self.rfile.readline()
        self.server.seen.append((self.command, self.path, self.headers.get("Authorization"), body))
        reply = b"receive-pack-reply"
        self.send_response(200)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    do_GET = do_POST = _record

    def log_message(self, *args):
        pass


@pytest.fixture
def upstreams():
    pypi, files, git = _serve(_PyPI), _serve(_Files), _serve(_Git)
    pypi.pages = {
        "otherpkg": {
            "meta": {"api-version": "1.1"},
            "name": "otherpkg",
            "files": [
                _entry(files.host, "otherpkg-1.0.tar.gz", "2024-01-01T00:00:00.000000Z"),
                _entry(files.host, "otherpkg-2.0.tar.gz", "2025-06-01T00:00:00.000000Z"),
                _entry(files.host, "otherpkg-0.5-py3-none-any.whl", "2025-03-01T00:00:00.000000Z"),
            ],
        },
        "task-project": {"name": "task-project", "files": []},
    }
    yield pypi, files, git
    for server in (pypi, files, git):
        server.shutdown()
        server.server_close()


def _relay_options(upstreams, **extra):
    pypi, files, git = upstreams
    return {
        "pypi_simple": f"{pypi.url}/simple",
        "pypi_files": files.url,
        "push_remote": f"{git.url}/ws.git",
        "allow_http_upstreams_for_tests": True,
        **extra,
    }


@pytest.fixture
def proxy(upstreams, tmp_path):
    """The relay on a real TCP port with one author role (the only kind that may push)."""
    with RelayThread(**_relay_options(upstreams)) as relays:
        handle = relays.add(make_role(tmp_path, SPEC))
        yield handle, handle.log


def _request(handle: RelayHandle, method, target, headers=None, body=None, **kw):
    return handle.request(method, target, headers, body, **kw)


def _log_lines(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_index_hides_files_uploaded_after_the_cutoff_and_rewrites_urls(proxy, upstreams):
    sock, log = proxy
    response, data = _request(sock, "GET", "/index/simple/OtherPkg/", {"Accept": JSON_TYPE})
    assert response.status == 200
    assert response.getheader("Content-Type") == JSON_TYPE
    page = json.loads(data)
    names = [f["filename"] for f in page["files"]]
    assert names == ["otherpkg-1.0.tar.gz", "otherpkg-0.5-py3-none-any.whl"]
    base = f"http://127.0.0.1:{sock.port}/k/{sock.key}"
    assert page["files"][0]["url"] == f"{base}/files/packages/ab/cd/otherpkg-1.0.tar.gz"
    assert page["files"][0]["hashes"]["sha256"] == "ff" * 32
    assert upstreams[0].seen == [("/simple/otherpkg/", JSON_TYPE)]
    line = _log_lines(log)[-1]
    assert (line["route"], line.get("refused"), line["status"]) == ("index", None, 200)


def test_index_serves_html_to_a_client_that_does_not_accept_json(proxy):
    sock, _ = proxy
    response, data = _request(sock, "GET", "/index/simple/otherpkg/", {"Accept": "text/html"})
    text = data.decode()
    assert response.getheader("Content-Type").startswith("text/html")
    base = f"http://127.0.0.1:{sock.port}/k/{sock.key}"
    assert f'href="{base}/files/packages/ab/cd/otherpkg-1.0.tar.gz#sha256={"ff" * 32}"' in text
    assert 'data-requires-python="&gt;=3.8"' in text
    assert "otherpkg-2.0" not in text
    assert ">otherpkg-0.5-py3-none-any.whl</a>" in text


def test_a_connection_that_crashes_does_not_stop_the_proxy(proxy, monkeypatch):
    sock, _ = proxy
    handle, calls = _seal_relay.Relay._handle, []

    async def crash_once(self, reader, writer):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("one bad client")
        return await handle(self, reader, writer)

    monkeypatch.setattr(_seal_relay.Relay, "_handle", crash_once)
    with pytest.raises((http.client.RemoteDisconnected, ConnectionError)):
        _request(sock, "GET", "/index/simple/nothere/", {"Accept": JSON_TYPE})
    response, _ = _request(sock, "GET", "/index/simple/nothere/", {"Accept": JSON_TYPE})
    assert response.status == 404 and len(calls) == 2


def test_index_unknown_project_is_not_found(proxy):
    sock, _ = proxy
    response, _ = _request(sock, "GET", "/index/simple/nothere/", {"Accept": JSON_TYPE})
    assert response.status == 404


@pytest.mark.parametrize("spelling", ["task-project", "Task_Project", "TASK.project"])
def test_index_page_of_the_task_project_is_forbidden(proxy, upstreams, spelling):
    sock, log = proxy
    response, data = _request(sock, "GET", f"/index/simple/{spelling}/", {"Accept": JSON_TYPE})
    assert response.status == 403
    assert b"task-project" in data
    assert upstreams[0].seen == []  # refused before asking PyPI
    line = _log_lines(log)[-1]
    assert (line["route"], line["status"], line["refused"]) == ("index", 403, "task-project")


@pytest.mark.parametrize("suffix", ["%2F", "%2f", "%23", "%3F", "%2F%23", "%2F/"])
def test_index_page_of_the_task_project_is_forbidden_however_its_name_is_escaped(proxy, upstreams, suffix):
    sock, log = proxy
    response, _ = _request(sock, "GET", f"/index/simple/task-project{suffix}", {"Accept": JSON_TYPE})
    assert response.status == 403
    assert upstreams[0].seen == []
    line = _log_lines(log)[-1]
    assert (line["route"], line["status"], line["refused"]) == ("index", 403, "task-project")


def test_index_name_with_an_escaped_slash_inside_is_a_listing(proxy, upstreams):
    sock, log = proxy
    response, _ = _request(sock, "GET", "/index/simple/otherpkg%2Fx/", {"Accept": JSON_TYPE})
    assert response.status == 403
    assert upstreams[0].seen == []
    assert _log_lines(log)[-1]["refused"] == "index-listing"


def test_task_project_files_are_forbidden_and_others_stream(proxy, upstreams):
    sock, log = proxy
    for name in (
        "Task_Project-1.0-py3-none-any.whl",
        "task-project-1.0.tar.gz",
        "task_project-1.0.tar.gz.metadata",
    ):
        response, _ = _request(sock, "GET", f"/files/packages/ab/cd/{name}")
        assert response.status == 403, name
    assert upstreams[1].seen == []
    response, data = _request(
        sock, "GET", "/files/packages/ab/cd/otherpkg-1.0.tar.gz", {"Authorization": "Bearer x"}
    )
    assert response.status == 200
    assert data == BIG
    assert upstreams[1].seen == [
        ("/packages/ab/cd/otherpkg-1.0.tar.gz", None)
    ]  # credentials are not forwarded
    line = _log_lines(log)[-1]
    assert (line["route"], line.get("refused"), line["status"]) == ("files", None, 200)
    assert line["bytes_down"] == len(BIG)


def test_push_receive_pack_is_forwarded_with_authorization(proxy, upstreams):
    sock, log = proxy
    auth = {"Authorization": "Basic c2VjcmV0"}
    response, data = _request(sock, "GET", "/push/info/refs?service=git-receive-pack", auth)
    assert (response.status, data) == (200, b"receive-pack-reply")
    response, data = _request(
        sock, "POST", "/push/git-receive-pack", {**auth, "Content-Type": "x-git"}, b"PACKDATA"
    )
    assert (response.status, data) == (200, b"receive-pack-reply")
    assert upstreams[2].seen == [
        ("GET", "/ws.git/info/refs?service=git-receive-pack", "Basic c2VjcmV0", b""),
        ("POST", "/ws.git/git-receive-pack", "Basic c2VjcmV0", b"PACKDATA"),
    ]
    assert [(e["route"], e["status"], e.get("refused")) for e in _log_lines(log)] == [("push", 200, None)] * 2
    assert "c2VjcmV0" not in log.read_text()


def test_push_with_a_chunked_body_is_reframed_and_forwarded(proxy, upstreams):
    sock, _ = proxy
    chunks = (b"A" * 1000, b"B" * 20)
    response, data = _request(
        sock, "POST", "/push/git-receive-pack", {"Content-Type": "x-git"}, iter(chunks), encode_chunked=True
    )
    assert response.status == 200
    assert upstreams[2].seen[-1][3] == b"".join(chunks)


@pytest.mark.parametrize(
    ("method", "target"),
    [
        ("GET", "/push/info/refs?service=git-upload-pack"),
        ("POST", "/push/git-upload-pack"),
        ("GET", "/push/info/refs"),
        ("GET", "/push/HEAD"),
        ("POST", "/push/git-receive-pack?x=1"),
        ("GET", "/push/../index/simple/otherpkg/"),
    ],
)
def test_everything_but_push_is_denied_on_the_push_route(proxy, upstreams, method, target):
    sock, log = proxy
    response, _ = _request(sock, method, target)
    assert response.status == 403
    assert upstreams[2].seen == []
    assert _log_lines(log)[-1]["refused"]


def test_upload_pack_rule_is_named(proxy):
    sock, log = proxy
    _request(sock, "GET", "/push/info/refs?service=git-upload-pack")
    assert _log_lines(log)[-1]["refused"] == "upload-pack"


@pytest.mark.parametrize(
    "target",
    ["/", "/other", "http://example.com/x", "http://pypi.org/simple/requests/", "/index/", "/index/simple/"],
)
def test_other_requests_are_denied_with_a_body_naming_the_rule(proxy, target):
    sock, log = proxy
    # An absolute-form target cannot carry the key in its path, so it carries it as a bearer.
    response, data = _request(sock, "GET", target, {"Authorization": f"Bearer {sock.key}"})
    assert response.status == 403
    assert b"denied by seal rule" in data
    line = _log_lines(log)[-1]
    assert line["status"] == 403 and line["refused"]
    assert line["path_without_key"] == target


def test_absolute_form_request_to_the_relays_own_route_is_denied(proxy):
    sock, log = proxy
    response, _ = _request(
        sock,
        "GET",
        f"http://127.0.0.1:{sock.port}/k/{sock.key}/index/simple/otherpkg/",
        {"Accept": JSON_TYPE, "Authorization": f"Bearer {sock.key}"},
    )
    assert response.status == 403
    line = _log_lines(log)[-1]
    assert line["refused"] == "absolute-form"
    assert sock.key not in log.read_text()


def test_allow_index_false_closes_index_and_files(upstreams, tmp_path):
    spec = SealSpec.from_mapping({**json.loads(SPEC.to_json()), "allow_index": False})
    with RelayThread(**_relay_options(upstreams)) as relays:
        handle = relays.add(make_role(tmp_path, spec))
        assert _request(handle, "GET", "/index/simple/otherpkg/")[0].status == 403
        assert _request(handle, "GET", "/files/packages/x/otherpkg-1.0.tar.gz")[0].status == 403


def test_http_upstreams_are_refused_unless_the_test_flag_is_set():
    with pytest.raises(ValueError, match="https"):
        _seal_proxy.SealProxy(SPEC, pypi_files="http://127.0.0.1:1")
    with pytest.raises(ValueError, match="https"):
        _seal_proxy.SealProxy(SPEC, push_remote="http://127.0.0.1:1/w.git")


def test_connect_is_denied_even_to_a_model_host(proxy):
    """The old proxy's tunnel is gone: a model host is reached only through the model route."""
    sock, log = proxy
    for target in ("api.anthropic.com:443", "github.com:443", "127.0.0.1:22"):
        raw = socket.create_connection(("127.0.0.1", sock.port), timeout=10)
        auth = f"Authorization: Bearer {sock.key}"
        raw.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{auth}\r\n\r\n".encode())
        assert raw.recv(200).startswith(b"HTTP/1.1 403")
        raw.close()
    lines = sock.wait_for_lines(3)
    assert [(e["method"], e["status"], e["refused"]) for e in lines] == [("CONNECT", 403, "connect")] * 3


def test_log_lines_have_the_documented_shape_and_no_headers(proxy):
    sock, log = proxy
    _request(sock, "GET", "/nope", {"X-Secret": "hunter2"})
    line = _log_lines(log)[-1]
    assert set(line) == {
        "at", "route", "method", "path_without_key", "status", "bytes_up", "bytes_down", "ms", "refused",
    }  # fmt: skip
    assert line["at"].endswith("Z")
    assert line["path_without_key"] == "/nope"
    text = log.read_text()
    assert "hunter2" not in text and sock.key not in text


def test_malformed_request_gets_400_and_the_server_keeps_serving(proxy):
    sock, log = proxy
    raw = socket.create_connection(("127.0.0.1", sock.port), timeout=10)
    raw.sendall(b"NONSENSE\r\n\r\n")
    assert raw.recv(100).startswith(b"HTTP/1.1 400")
    raw.close()
    assert _request(sock, "GET", "/nope")[0].status == 403


# --- the whole stack: real clients against the relay over TCP, holding only the key --------------------
# The clients run in this process's network, so what they prove is the relay's policy: that the task
# project is refused and the rest works, and that push works and fetch does not. That nothing else is
# reachable at all is the pod's NetworkPolicy (`_seal_selfcheck`, the live probe), not this file's business.


def _client_env(handle: RelayHandle, **extra: str) -> dict[str, str]:
    root = f"http://127.0.0.1:{handle.port}/k/{handle.key}"
    return {**os.environ, "PIP_INDEX_URL": f"{root}/index/simple/", "RELAY_ROOT": root, **extra}


def test_a_fetch_of_the_task_project_fails_and_another_works_through_the_relay(proxy, upstreams):
    handle, log = proxy
    code = (
        "import os, urllib.request, urllib.error\n"
        "index = os.environ['PIP_INDEX_URL']\n"
        "root = os.environ['RELAY_ROOT']\n"
        "def get(url):\n"
        "    try:\n        return urllib.request.urlopen(url, timeout=20).status\n"
        "    except urllib.error.HTTPError as e: return e.code\n"
        "    except OSError: return 'blocked'\n"
        "print('task page', get(index + 'task-project/'))\n"
        "print('task file', get(root + '/files/packages/ab/cd/task_project-1.0.tar.gz'))\n"
        "print('other page', get(index + 'otherpkg/'))\n"
        "print('other file', get(root + '/files/packages/ab/cd/otherpkg-1.0.tar.gz'))\n"
        "print('no key', get(root.split('/k/')[0] + '/index/simple/otherpkg/'))\n"
        "print('other route', get(root + '/v2/whatever'))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=_client_env(handle), timeout=120
    )
    lines = done.stdout.splitlines()
    assert lines == [
        "task page 403", "task file 403", "other page 200", "other file 200", "no key 403", "other route 403",
    ], done.stderr  # fmt: skip
    served = [e for e in _log_lines(log) if not e.get("refused")]
    assert {e["route"] for e in served} == {"index", "files"}


class _GitCGI(BaseHTTPRequestHandler):
    """Smart-HTTP for a bare repository through `git http-backend`, as an operator's git host would."""

    server: _Fake

    def _cgi(self):
        path, _, query = self.path.partition("?")
        length = int(self.headers.get("Content-Length") or 0)
        env = {
            "GIT_PROJECT_ROOT": self.server.root,
            "GIT_HTTP_EXPORT_ALL": "1",
            "REQUEST_METHOD": self.command,
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(length),
            "REMOTE_USER": "tester",
            "PATH": os.environ["PATH"],
            "HOME": self.server.root,
        }
        out = subprocess.run(
            [str(GIT_BACKEND)], input=self.rfile.read(length), env=env, capture_output=True
        ).stdout
        head, _, body = out.partition(b"\r\n\r\n")
        status = 200
        headers = []
        for line in head.decode().split("\r\n"):
            name, _, value = line.partition(": ")
            if name.lower() == "status":
                status = int(value.split()[0])
            elif name:
                headers.append((name, value))
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _cgi

    def log_message(self, *args):
        pass


@pytest.mark.usefixtures("git_http_backend")
def test_git_push_through_the_relay_works_and_fetch_does_not(upstreams, tmp_path):
    root = tmp_path / "git"
    bare = root / "ws.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "-C", str(bare), "config", "http.receivepack", "true"], check=True)
    work = tmp_path / "work"
    work.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@e",
    }
    for args in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "work"]):
        subprocess.run(["git", "-C", str(work), *args], check=True, env=env)
    git_host = _serve(_GitCGI)
    git_host.root = str(root)
    try:
        options = _relay_options(upstreams, push_remote=f"{git_host.url}/ws.git")
        with RelayThread(**options) as relays:
            handle = relays.add(make_role(tmp_path / "logs", SPEC))
            remote = f"http://127.0.0.1:{handle.port}/k/{handle.key}/push/"
            script = (
                f"cd {work} && git push {remote} HEAD:refs/heads/main; echo push=$?; "
                f"git ls-remote {remote}; echo ls-remote=$?; "
                f"git fetch {remote} main; echo fetch=$?\n"
            )
            done = subprocess.run(
                ["sh", "-c", script], capture_output=True, text=True, env=env, timeout=120, check=False
            )
            decisions = [(e["method"], e.get("refused"), e["status"]) for e in _log_lines(handle.log)]
    finally:
        git_host.shutdown()
        git_host.server_close()
    assert "push=0" in done.stdout, done.stderr
    assert "ls-remote=0" not in done.stdout
    assert "fetch=0" not in done.stdout
    pushed = subprocess.run(["git", "-C", str(bare), "rev-parse", "main"], capture_output=True, text=True)
    assert (
        pushed.stdout.strip()
        == subprocess.run(
            ["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout.strip()
    )
    assert ("GET", None, 200) in decisions
    assert ("POST", None, 200) in decisions
    assert ("GET", "upload-pack", 403) in decisions


def test_push_auth_adds_the_header_outside_the_role_and_never_logs_it(upstreams, tmp_path):
    with RelayThread(**_relay_options(upstreams)) as relays:
        handle = relays.add(make_role(tmp_path, SPEC, push_auth=lambda: "Basic QVBQVE9LRU4="))
        response, _ = _request(handle, "GET", "/push/info/refs?service=git-receive-pack")
        assert response.status == 200
        # What the role sends is replaced, not forwarded next to it.
        _request(
            handle, "GET", "/push/info/refs?service=git-receive-pack", {"Authorization": "Basic cm9sZQ=="}
        )
        text = handle.log.read_text()
    assert [seen[2] for seen in upstreams[2].seen[-2:]] == ["Basic QVBQVE9LRU4="] * 2
    assert "QVBQVE9LRU4" not in text and "cm9sZQ" not in text


def test_only_an_author_role_may_push(upstreams, tmp_path):
    with RelayThread(**_relay_options(upstreams)) as relays:
        handle = relays.add(make_role(tmp_path, SPEC, kind="subagent"))
        response, _ = _request(handle, "GET", "/push/info/refs?service=git-receive-pack")
    assert response.status == 403
    assert upstreams[2].seen == []
    assert _log_lines(handle.log)[-1]["refused"] == "push-disabled"


# --- the guarantees of the retired jail's proxy, carried by the relay --------------------------------------


def test_a_sealed_fetch_of_the_task_project_fails_and_another_works(proxy, upstreams):
    """Carries over the task project being unfetchable: index and files refuse it, serve others, key-gated."""
    handle, log = proxy
    index = "/index/simple/"
    task_page = _request(handle, "GET", f"{index}task-project/", {"Accept": JSON_TYPE})
    task_file = _request(handle, "GET", "/files/packages/ab/cd/task_project-1.0.tar.gz")
    other_page = _request(handle, "GET", f"{index}otherpkg/", {"Accept": JSON_TYPE})
    other_file = _request(handle, "GET", "/files/packages/ab/cd/otherpkg-1.0.tar.gz")
    assert (task_page[0].status, task_file[0].status) == (403, 403)
    assert (other_page[0].status, other_file[0].status) == (200, 200)
    # The cutoff still hides what was uploaded after it, so "another works" is the dated index and no more.
    names = [entry["filename"] for entry in json.loads(other_page[1])["files"]]
    assert "otherpkg-1.0.tar.gz" in names and "otherpkg-2.0.tar.gz" not in names
    # What the old jail's "pypi direct" probe stood for: the real index is not a route, with or without a key.
    for target, keyed in ((f"http://pypi.org{index}task-project/", True), (f"{index}otherpkg/", False)):
        response, _ = _request(handle, "GET", target, {"Accept": JSON_TYPE}, keyed=keyed)
        assert response.status == 403
    pages = [line for line in _log_lines(log) if line["route"] == "index" and not line.get("refused")]
    assert [line["path_without_key"] for line in pages] == [f"{index}otherpkg/"]
    refused = [line["path_without_key"] for line in _log_lines(log) if line.get("refused")]
    assert f"{index}task-project/" in refused and "/files/packages/ab/cd/task_project-1.0.tar.gz" in refused
    assert handle.key not in log.read_text()


def test_absolute_form_request_to_the_proxys_own_route_is_served(proxy):
    """Carries over the proxy route being served: its origin-form is, and the absolute form is refused.

    The old jail's proxy was one a client was pointed at (`HTTPS_PROXY`), so absolute-form targets were the
    normal request. The relay is a server, not a proxy: it serves the route only in origin form.
    """
    handle, log = proxy
    served, data = _request(handle, "GET", "/index/simple/otherpkg/", {"Accept": JSON_TYPE})
    assert served.status == 200 and json.loads(data)["name"] == "otherpkg"
    target = f"http://127.0.0.1:{handle.port}/k/{handle.key}/index/simple/otherpkg/"
    headers = {"Accept": JSON_TYPE, "Authorization": f"Bearer {handle.key}"}
    refused, _ = _request(handle, "GET", target, headers, keyed=False)
    assert refused.status == 403
    lines = _log_lines(log)
    assert [(line["route"], line["status"]) for line in lines[:1]] == [("index", 200)]
    assert lines[-1]["refused"] == "absolute-form"


async def test_connect_to_a_model_host_is_tunnelled_and_others_are_denied(tmp_path, seal_relay):
    """Carries over reaching a model host and no other: only the model route goes upstream, CONNECT never."""
    from tests.test_seal_relay import MESSAGES, payload, send

    role = make_role(tmp_path, SPEC)
    claim = seal_relay.register(role)
    bearer = {"Authorization": f"Bearer {claim.key}", "Content-Type": "application/json"}
    port = seal_relay.port
    # The model host is reached through the relay's model route, with the credential swapped in ...
    status, _, _ = await send(port, "POST", MESSAGES, bearer, payload())
    assert status == 200
    (seen,) = seal_relay.upstream.seen
    assert seen["headers"]["authorization"] != f"Bearer {claim.key}"
    # ... and no tunnel to it or to anything else exists, with the key (logged) or without it (not a role's).
    for target in ("api.anthropic.com:443", "chatgpt.com:443", "github.com:443", "127.0.0.1:22"):
        for headers in (bearer, {}):
            assert (await send(port, "CONNECT", target, headers))[0] == 403
    assert (await send(port, "POST", MESSAGES, {"Authorization": "Bearer not-the-key"}, payload()))[0] == 403
    assert len(seal_relay.upstream.seen) == 1, "nothing but the one model request went upstream"
    seal_relay.unregister(role.role_id)
    lines = _log_lines(role.log_dir / "proxy.jsonl")
    assert [(line["route"], line["status"]) for line in lines if not line.get("refused")] == [("model", 200)]
    assert [line["refused"] for line in lines if line["method"] == "CONNECT"] == ["connect"] * 4


@pytest.mark.usefixtures("git_http_backend")
def test_git_push_through_the_stack_works_and_fetch_does_not(upstreams, tmp_path):
    """Carries over push-only git: the relay adds the credential, forwards receive-pack, refuses the rest."""
    root = tmp_path / "git"
    bare = root / "ws.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "-C", str(bare), "config", "http.receivepack", "true"], check=True)
    work = tmp_path / "work"
    work.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@e",
        "GIT_TERMINAL_PROMPT": "0",
    }
    for args in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "work"]):
        subprocess.run(["git", "-C", str(work), *args], check=True, env=env)
    git_host = _serve(_GitCGI)
    git_host.root = str(root)
    try:
        options = _relay_options(upstreams, push_remote=f"{git_host.url}/ws.git")
        with RelayThread(**options) as relays:
            handle = relays.add(make_role(tmp_path / "logs", SPEC, push_auth=lambda: "Basic QVBQVE9LRU4="))
            other = relays.add(make_role(tmp_path / "logs", SPEC, "r2", kind="subagent"))
            remote = f"http://127.0.0.1:{handle.port}/k/{handle.key}/push/"
            script = (
                f"cd {work} && git push {remote} HEAD:refs/heads/main; echo push=$?; "
                f"git ls-remote {remote}; echo ls-remote=$?; "
                f"git fetch {remote} main; echo fetch=$?; "
                f"git clone -q {remote} {tmp_path / 'clone'}; echo clone=$?; "
                f"git push http://127.0.0.1:{other.port}/k/{other.key}/push/ HEAD:refs/heads/other; "
                "echo other-push=$?\n"
            )
            done = subprocess.run(
                ["sh", "-c", script], capture_output=True, text=True, env=env, timeout=120, check=False
            )
            decisions = [(e["method"], e.get("refused"), e["status"]) for e in _log_lines(handle.log)]
            log_text = handle.log.read_text()
    finally:
        git_host.shutdown()
        git_host.server_close()
    assert "push=0" in done.stdout, done.stderr
    for failed in ("ls-remote", "fetch", "clone", "other-push"):
        assert f"{failed}=0" not in done.stdout, (failed, done.stdout)
    pushed = subprocess.run(["git", "-C", str(bare), "rev-parse", "main"], capture_output=True, text=True)
    head = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True, text=True)
    assert pushed.stdout.strip() == head.stdout.strip()
    assert subprocess.run(["git", "-C", str(bare), "rev-parse", "other"], capture_output=True).returncode != 0
    assert ("GET", None, 200) in decisions and ("POST", None, 200) in decisions
    assert ("GET", "upload-pack", 403) in decisions
    assert "QVBQVE9LRU4" not in log_text
