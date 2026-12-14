"""The registry client says Present only for a manifest the registry returned (`_registry`)."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from flyte_agent_factory import _registry

URI = "registry.example.com/team/agent:abc123"
SECRET = "s3cret-token"


def _client(handler, tmp_path, **kw):
    return _registry.RegistryClient(
        httpx.MockTransport(handler), docker_config=kw.pop("docker_config", tmp_path / "none.json"), **kw
    )


def test_a_200_is_present_and_asks_for_every_manifest_type(tmp_path):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200)

    assert _client(handler, tmp_path).exists(URI) == _registry.Present()
    (request,) = seen
    assert request.method == "HEAD"
    assert str(request.url) == "https://registry.example.com/v2/team/agent/manifests/abc123"
    for kind in (
        "oci.image.index.v1",
        "oci.image.manifest.v1",
        "manifest.list.v2",
        "distribution.manifest.v2",
    ):
        assert kind in request.headers["accept"]


def test_a_404_is_absent(tmp_path):
    assert _client(lambda r: httpx.Response(404), tmp_path).exists(URI) == _registry.Absent()


def test_a_bearer_challenge_is_answered_with_an_anonymous_token(tmp_path):
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.host == "auth.example.com":
            assert "authorization" not in request.headers
            assert request.url.params["service"] == "registry.example.com"
            assert request.url.params["scope"] == "repository:team/agent:pull"
            return httpx.Response(200, json={"token": SECRET})
        if request.headers.get("authorization") == f"Bearer {SECRET}":
            return httpx.Response(200)
        challenge = (
            'Bearer realm="https://auth.example.com/token",service="registry.example.com",'
            'scope="repository:team/agent:pull"'
        )
        return httpx.Response(401, headers={"www-authenticate": challenge})

    assert _client(handler, tmp_path).exists(URI) == _registry.Present()
    assert [r.url.host for r in calls] == ["registry.example.com", "auth.example.com", "registry.example.com"]


def test_a_google_registry_is_asked_with_the_metadata_token(tmp_path):
    uri = "us-docker.pkg.dev/proj/repo/agent:abc"
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.host == "metadata.google.internal":
            assert request.headers["metadata-flavor"] == "Google"
            return httpx.Response(200, json={"access_token": SECRET})
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        return httpx.Response(200)

    assert _client(handler, tmp_path).exists(uri) == _registry.Present()
    assert [r.url.host for r in seen] == ["metadata.google.internal", "us-docker.pkg.dev"]


def test_a_google_registry_without_a_metadata_server_is_asked_without_a_token(tmp_path):
    def handler(request):
        if request.url.host == "metadata.google.internal":
            raise httpx.ConnectError("no metadata server")
        assert "authorization" not in request.headers
        return httpx.Response(404)

    assert _client(handler, tmp_path).exists("gcr.io/proj/agent:abc") == _registry.Absent()


def test_the_metadata_token_is_not_sent_to_other_hosts(tmp_path):
    def handler(request):
        assert request.url.host != "metadata.google.internal"
        return httpx.Response(200)

    assert _client(handler, tmp_path).exists(URI) == _registry.Present()


def test_the_docker_config_login_is_used_for_its_host(tmp_path):
    config = tmp_path / "config.json"
    login = base64.b64encode(b"user:pw").decode()
    config.write_text(json.dumps({"auths": {"registry.example.com": {"auth": login}}}))

    def handler(request):
        assert request.headers["authorization"] == f"Basic {login}"
        return httpx.Response(200)

    assert _client(handler, tmp_path, docker_config=config).exists(URI) == _registry.Present()


@pytest.mark.parametrize("status", [401, 403])
def test_a_refusal_after_authenticating_is_unknown_not_absent(tmp_path, status):
    answer = _client(lambda r: httpx.Response(status), tmp_path).exists(URI)
    assert isinstance(answer, _registry.Unknown)
    assert str(status) in answer.reason


def test_a_server_error_is_unknown(tmp_path):
    answer = _client(lambda r: httpx.Response(503), tmp_path).exists(URI)
    assert isinstance(answer, _registry.Unknown) and "503" in answer.reason


def test_a_network_error_is_unknown(tmp_path):
    def handler(request):
        raise httpx.ConnectError("name resolution failed")

    answer = _client(handler, tmp_path).exists(URI)
    assert isinstance(answer, _registry.Unknown) and "ConnectError" in answer.reason


def test_a_token_never_reaches_an_answer(tmp_path):
    def handler(request):
        if request.url.host == "metadata.google.internal":
            return httpx.Response(200, json={"access_token": SECRET})
        return httpx.Response(403)

    answer = _client(handler, tmp_path).exists("us-docker.pkg.dev/proj/repo/agent:abc")
    assert SECRET not in repr(answer)


@pytest.mark.parametrize(
    "uri", ["agent:abc", "library/agent:abc", "registry.example.com/agent", "x.io/a@sha256:ab"]
)
def test_a_uri_that_names_no_registry_and_tag_is_unknown(tmp_path, uri):
    answer = _client(lambda r: pytest.fail("no request"), tmp_path).exists(uri)
    assert isinstance(answer, _registry.Unknown)


def test_a_port_in_the_host_is_kept():
    assert _registry.split_uri("localhost:30000/agent:abc") == ("localhost:30000", "agent", "abc")
    assert _registry.split_uri("docker.io/team/agent:abc") == ("registry-1.docker.io", "team/agent", "abc")


def test_an_in_cluster_registry_without_tls_is_asked_over_http(tmp_path):
    asked = []

    def handler(request):
        asked.append(str(request.url))
        if request.url.scheme == "https":
            raise httpx.ConnectError("no TLS here", request=request)
        return httpx.Response(200)

    uri = "registry.flyte.svc.cluster.local:5000/images/agent-factory:abc"
    assert _client(handler, tmp_path).exists(uri) == _registry.Present()
    assert [url.split(":")[0] for url in asked] == ["https", "http"]


def test_a_public_registry_is_never_asked_over_http(tmp_path):
    asked = []

    def handler(request):
        asked.append(request.url.scheme)
        raise httpx.ConnectError("down", request=request)

    answer = _client(handler, tmp_path).exists("ghcr.io/example/agent-factory:abc")
    assert isinstance(answer, _registry.Unknown) and asked == ["https"]
