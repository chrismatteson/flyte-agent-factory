"""The local browser setup must pass its paths to the test's child processes."""

import os
import subprocess
from pathlib import Path


def test_browser_environment_is_inherited(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/browser-test/env.sh"
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; env', "bash", str(script)],
        env={**os.environ, "HOME": str(tmp_path), "LD_LIBRARY_PATH": "/existing"},
        capture_output=True,
        text=True,
        check=True,
    )
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    browser = values["PLAYWRIGHT_BROWSERS_PATH"]
    libraries = values["LD_LIBRARY_PATH"]
    fonts = values["FONTCONFIG_FILE"]
    assert browser == str(tmp_path / ".cache/factory-browser/browsers")
    assert libraries.endswith(":/existing")
    assert str(tmp_path / ".cache/factory-browser/root/usr/lib/x86_64-linux-gnu") in libraries
    assert fonts == str(tmp_path / ".cache/factory-browser/fonts.conf")
