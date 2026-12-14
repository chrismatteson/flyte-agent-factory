"""Is this image in its registry? An OCI distribution `HEAD` of the manifest, answered as proven or not.

Flyte's own checkers cannot answer this where the deployer runs on OSS Flyte in a pod: they shell out to the
docker or podman CLI, which a pod does not have, and their HTTP checker covers docker.io only. When none of
them can answer, the SDK assumes the image exists (`ImageBuildEngine._check_image`), which is the one answer
this module must never copy: `exists` says `Present` only for a manifest the registry returned, `Absent` only
for a 404 and `Unknown` (with why) for everything else.

Credentials: a GCE metadata token for Google registries, the bearer challenge's anonymous token otherwise,
and the basic auth of `~/.docker/config.json` when it has an entry for the host. Nothing here logs or returns
a token; an `Unknown` reason is a status code or an exception class.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import httpx

#: Every manifest type a registry may hold a tag as; without these some answer 404 to a tag they have.
MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
_GOOGLE_HOSTS = re.compile(r"(^|\.)(pkg\.dev|gcr\.io)$")
_DOCKER_HUB = "registry-1.docker.io"
#: Hosts a registry may serve over plain HTTP: in-cluster services and private addresses, which commonly run
#: without TLS (an in-cluster builder's registry). HTTPS first; HTTP only when HTTPS cannot connect.
_PLAIN_HTTP_HOST = re.compile(
    r"^(localhost|127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)"
    r"|(\.svc|\.local|\.internal)(:\d+)?$|\.svc\.|^[^.]+(:\d+)?$"
)
_CHALLENGE_PARAM = re.compile(r'(\w+)="([^"]*)"')


@dataclass(frozen=True)
class Present:
    pass


@dataclass(frozen=True)
class Absent:
    pass


@dataclass(frozen=True)
class Unknown:
    reason: str


Answer = Present | Absent | Unknown


def split_uri(uri: str) -> tuple[str, str, str] | None:
    """Return (host, repository, tag) of an image URI, None when it names no registry or no tag."""
    name, _, tag = uri.rpartition(":")
    if not name or "/" in tag or "@" in uri:
        return None
    first, _, rest = name.partition("/")
    if not rest:
        return None
    if "." not in first and ":" not in first and first != "localhost":
        return None  # `library/x` or `user/x`: Docker Hub's own short form, not a registry we are told of
    host = _DOCKER_HUB if first in ("docker.io", "index.docker.io") else first
    return host, rest, tag


def _docker_basic_auth(host: str, config: Path) -> str:
    """Return the `Authorization` value `config` holds for `host`, "" for none (helpers are not run)."""
    try:
        entries = json.loads(config.read_text()).get("auths", {})
        encoded = entries.get(host, {}).get("auth", "")
    except (OSError, ValueError, AttributeError):
        return ""
    return f"Basic {encoded}" if isinstance(encoded, str) and encoded else ""


class RegistryClient:
    """Asks registries about manifests. `transport` replaces the network (tests: `httpx.MockTransport`)."""

    def __init__(
        self,
        transport: httpx.BaseTransport | None = None,
        *,
        timeout: float = 10.0,
        docker_config: Path | None = None,
    ) -> None:
        self._client = httpx.Client(transport=transport, timeout=timeout)
        self._metadata_timeout = min(timeout, 2.0)  # off GCE it fails at once, and is not worth the wait
        self._docker_config = (
            docker_config if docker_config is not None else Path.home() / ".docker/config.json"
        )

    def exists(self, uri: str) -> Answer:
        parts = split_uri(uri)
        if parts is None:
            return Unknown(f"{uri} names no registry: set [backend] image_registry in the profile")
        host, repository, tag = parts
        path = f"/v2/{repository}/manifests/{tag}"
        try:
            return self._ask(host, repository, f"https://{host}{path}")
        except httpx.ConnectError as exc:
            if not _PLAIN_HTTP_HOST.search(host):
                return Unknown(f"{host} could not be reached ({type(exc).__name__})")
        except httpx.HTTPError as exc:
            return Unknown(f"{host} could not be reached ({type(exc).__name__})")
        try:
            return self._ask(host, repository, f"http://{host}{path}")
        except httpx.HTTPError as exc:
            return Unknown(f"{host} could not be reached over HTTPS or HTTP ({type(exc).__name__})")

    def _ask(self, host: str, repository: str, url: str) -> Answer:
        auth = self._first_authorization(host)
        response = self._head(url, auth)
        if response.status_code == 401:
            token = self._challenge_token(response.headers.get("www-authenticate", ""), repository, auth)
            if token:
                response = self._head(url, f"Bearer {token}")
        if response.status_code == 200:
            return Present()
        if response.status_code == 404:
            return Absent()
        if response.status_code in (401, 403):
            return Unknown(f"{host} refused the lookup (HTTP {response.status_code})")
        return Unknown(f"{host} answered HTTP {response.status_code}")

    def _head(self, url: str, authorization: str) -> httpx.Response:
        headers = {"Accept": MANIFEST_TYPES}
        if authorization:
            headers["Authorization"] = authorization
        return self._client.head(url, headers=headers)

    def _first_authorization(self, host: str) -> str:
        if _GOOGLE_HOSTS.search(host):
            token = self._metadata_token()
            if token:
                return f"Bearer {token}"
        return _docker_basic_auth(host, self._docker_config)

    def _metadata_token(self) -> str:
        """Return the node's service-account access token, "" when there is no metadata server."""
        try:
            response = self._client.get(
                METADATA_TOKEN_URL, headers={"Metadata-Flavor": "Google"}, timeout=self._metadata_timeout
            )
            return str(response.json()["access_token"]) if response.status_code == 200 else ""
        except (httpx.HTTPError, ValueError, KeyError):
            return ""

    def _challenge_token(self, challenge: str, repository: str, basic: str) -> str:
        """Return the token a `Bearer realm=...` challenge hands out; anonymous unless `basic` is given."""
        scheme, _, rest = challenge.partition(" ")
        params = dict(_CHALLENGE_PARAM.findall(rest))
        realm = params.get("realm", "")
        if scheme.lower() != "bearer" or not realm.startswith("https://"):
            return ""
        query = {
            "service": params.get("service", ""),
            "scope": params.get("scope") or f"repository:{repository}:pull",
        }
        headers = {"Authorization": basic} if basic.startswith("Basic ") else {}
        try:
            response = self._client.get(realm, params=query, headers=headers)
            body = response.json()
        except (httpx.HTTPError, ValueError):
            return ""
        if response.status_code != 200 or not isinstance(body, dict):
            return ""
        return str(body.get("token") or body.get("access_token") or "")
