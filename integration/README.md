# Local Kubernetes API integration test

This opt-in test starts disposable `etcd` and `kube-apiserver` processes, with temporary data and no kubeconfig or cluster credentials. It uses `etcd` and `kube-apiserver` from `PATH` when both are there; otherwise it downloads the pinned Kubernetes envtest release (v1.31.0, checked against its SHA-256) once into `$XDG_CACHE_HOME/envtest` (default `~/.cache/envtest`). From the project root run:

```sh
PYTHONPATH=src uv run python -m pytest -n 0 -o addopts= integration/test_secret_account_lease_apiserver.py
```

The server uses an ephemeral local token and a self-signed certificate solely on loopback. Run on a trusted host: other local processes can access the disposable server while it is running. The test fails if the binaries cannot be found or fetched, the digest does not match, or the server cannot start; startup logs are kept in pytest's temporary directory. No production registration is changed. This test is separate from the normal offline suite and must be run explicitly.
