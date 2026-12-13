"""Run explicitly with local kube-apiserver and etcd binaries on PATH; see integration/README.md."""

import base64
import contextlib
import hashlib
import io
import os
import secrets
import shutil
import socket
import subprocess
import tarfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import urllib3
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from kubernetes import client
from kubernetes.client.exceptions import ApiException
from urllib3.exceptions import InsecureRequestWarning

from flyte_agent_factory._secret_account_lease import LeaseError, SecretAccountLease


def encoded(value):
    return base64.b64encode(value.encode()).decode()


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# The Kubernetes envtest release (etcd and kube-apiserver), pinned by digest, for hosts without them on PATH.
ENVTEST_URL = (
    "https://github.com/kubernetes-sigs/controller-tools/releases/download/"
    "envtest-v1.31.0/envtest-v1.31.0-linux-amd64.tar.gz"
)
ENVTEST_SHA256 = "b72c0c764c797e6b2cfd6d417abdad7b25d4fbc9f8475edeb44c8dd598999b76"
SERVER_BINARIES = ("etcd", "kube-apiserver")


def server_binaries():
    """Binaries on PATH, else the pinned envtest release, downloaded once and checked against its digest."""
    found = {name: shutil.which(name) for name in SERVER_BINARIES}
    if all(found.values()):
        return found
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "envtest" / ENVTEST_SHA256
    paths = {name: cache / name for name in SERVER_BINARIES}
    if all(path.is_file() for path in paths.values()):
        return {name: str(path) for name, path in paths.items()}
    with urllib.request.urlopen(ENVTEST_URL, timeout=120) as response:
        archive = response.read()
    digest = hashlib.sha256(archive).hexdigest()
    if digest != ENVTEST_SHA256:
        pytest.fail(f"envtest archive digest {digest} does not match the pinned {ENVTEST_SHA256}")
    cache.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for name, path in paths.items():
            source = tar.extractfile(f"controller-tools/envtest/{name}")
            assert source is not None, name
            partial = path.with_suffix(".partial")
            partial.write_bytes(source.read())
            partial.chmod(0o755)
            partial.replace(path)
    return {name: str(path) for name, path in paths.items()}


@pytest.fixture(scope="module")
def api(tmp_path_factory):
    binaries = server_binaries()
    root = tmp_path_factory.mktemp("apiserver")
    etcd_port, peer_port, api_port = port(), port(), port()
    etcd_url = f"http://127.0.0.1:{etcd_port}"
    peer_url = f"http://127.0.0.1:{peer_port}"
    token = secrets.token_hex(32)
    (root / "tokens.csv").write_text(f"{token},test,test,system:masters\n")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (root / "service-account.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    config = client.Configuration()
    config.host = f"https://127.0.0.1:{api_port}"
    config.verify_ssl = False  # The disposable server generates its own certificate and binds only loopback.
    config.proxy = ""
    config.api_key["authorization"] = "Bearer " + token
    urllib3.disable_warnings(InsecureRequestWarning)
    api_client = client.ApiClient(config)
    core = client.CoreV1Api(api_client)
    with contextlib.ExitStack() as stack:
        log = stack.enter_context((root / "server.log").open("w+"))
        for command in (
            [
                binaries["etcd"],
                "--data-dir",
                str(root / "etcd"),
                "--listen-client-urls",
                etcd_url,
                "--advertise-client-urls",
                etcd_url,
                "--listen-peer-urls",
                peer_url,
                "--initial-advertise-peer-urls",
                peer_url,
                "--initial-cluster",
                f"default={peer_url}",
            ],
            [
                binaries["kube-apiserver"],
                "--etcd-servers",
                etcd_url,
                "--bind-address",
                "127.0.0.1",
                "--advertise-address",
                "127.0.0.1",
                "--secure-port",
                str(api_port),
                "--cert-dir",
                str(root),
                "--service-cluster-ip-range",
                "10.96.0.0/24",
                "--authorization-mode",
                "RBAC",
                "--anonymous-auth=false",
                "--token-auth-file",
                str(root / "tokens.csv"),
                "--service-account-issuer",
                "https://127.0.0.1",
                "--service-account-key-file",
                str(root / "service-account.key"),
                "--service-account-signing-key-file",
                str(root / "service-account.key"),
            ],
        ):
            process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
            stack.callback(process.wait, timeout=10)
            stack.callback(process.terminate)
        stack.callback(api_client.close)
        deadline = time.monotonic() + 45
        while True:
            try:
                core.list_namespace(_request_timeout=2)
                break
            except (ApiException, OSError, urllib3.exceptions.HTTPError):
                if time.monotonic() >= deadline:
                    log.flush()
                    pytest.fail(f"Local API server did not start; see {root / 'server.log'}")
                time.sleep(0.2)
        core.create_namespace(client.V1Namespace(metadata=client.V1ObjectMeta(name="lease-test")))
        yield core


@pytest.fixture
def secret(api):
    name = "lease-" + secrets.token_hex(8)
    body = client.V1Secret(
        metadata=client.V1ObjectMeta(name=name),
        data={
            "state": encoded("free"),
            "holder": encoded(""),
            "operation": encoded(""),
            "credential": encoded("initial"),
            "other": encoded("untouched"),
        },
    )
    created = api.create_namespaced_secret("lease-test", body)
    yield name, created.metadata.uid
    api.delete_namespaced_secret(name, "lease-test")


def test_preconditions_are_atomic_and_preserve_unrelated_data(api, secret):
    name, uid = secret
    before = api.read_namespaced_secret(name, "lease-test")
    for path, value in (("/metadata/uid", "wrong-uid"), ("/metadata/resourceVersion", "wrong-version")):
        patch = [
            {"op": "replace", "path": "/data/credential", "value": encoded("partial")},
            {"op": "test", "path": path, "value": value},
            {"op": "replace", "path": "/data/state", "value": encoded("held")},
        ]
        with pytest.raises(ApiException) as error:
            api.patch_namespaced_secret(
                name, "lease-test", patch, _content_type="application/json-patch+json"
            )
        assert 400 <= error.value.status < 500
        after = api.read_namespaced_secret(name, "lease-test")
        assert after.data == before.data
        assert after.metadata.resource_version == before.metadata.resource_version
    machine = SecretAccountLease(api, "lease-test", name, uid)
    held = machine.acquire(machine.read(), secrets.token_hex(32))
    assert held.state == "held"
    assert api.read_namespaced_secret(name, "lease-test").data["other"] == encoded("untouched")


def test_concurrent_stale_writes_and_client_errors(api, secret):
    name, uid = secret
    machine = SecretAccountLease(api, "lease-test", name, uid)
    free = machine.read()

    def acquire():
        operation = secrets.token_hex(32)
        try:
            return machine.acquire(free, operation)
        except LeaseError as error:
            assert error.operation == operation
            assert str(error) == "Secret update failed; outcome may be unknown"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: acquire(), range(2)))
    assert sum(result is not None for result in results) == 1
    held = machine.read()
    assert held.state == "held"
    recovering = machine.fence(held, secrets.token_hex(32))
    with pytest.raises(LeaseError, match="outcome may be unknown") as error:
        machine.write(held, held.holder, b"stale", secrets.token_hex(32))
    assert error.value.operation is not None
    assert machine.read() == recovering
    assert api.read_namespaced_secret(name, "lease-test").data["other"] == encoded("untouched")
