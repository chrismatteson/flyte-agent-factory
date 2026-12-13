# Local browser test prerequisites

On Debian 12 amd64, the slow browser gate test can run without root. Install Node.js, npm, Python, uv, apt-get and dpkg-deb first, and make sure the machine's APT package indexes include bookworm and bookworm-security. From the project root:

```bash
bash scripts/browser-test/setup.sh
source scripts/browser-test/env.sh
AGENT_FACTORY_RUN_SLOW=1 bash checks.sh
```

The setup downloads the versions and SHA-256 hashes in `scripts/browser-test/debian-bookworm-amd64.lock`, extracts them under `~/.cache/factory-browser`, installs Playwright MCP 0.0.83 there, and downloads its Chromium. It does not install system packages. The environment file must be sourced in every shell running the tests: the browser cache, shared libraries, and Fontconfig file need to reach the MCP and Chromium subprocesses. The setup needs network access and writable space in the home directory. APT must still offer the pinned versions; if a mirror has removed one, use a Debian snapshot containing that version in the APT sources. A checksum mismatch stops the setup.

To run just the real browser test:

```bash
source scripts/browser-test/env.sh
PYTHONPATH=src uv run pytest -n 0 -m slow tests/test_browser_gate.py::test_real_playwright_mcp_through_the_gate
```

The full slow lane has other prerequisites, including Terraform and tini; see `.github/workflows/checks.yml` for CI's installations. The cache can be removed with `rm -rf ~/.cache/factory-browser`.
