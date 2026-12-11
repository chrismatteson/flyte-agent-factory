"""The browser check can reuse its unprivileged dependency cache."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "browser-test-deps.sh"


@pytest.mark.parametrize(
    "release, supported",
    [
        ('ID=debian\nVERSION_ID="12"\n', True),
        ('ID="debian"\nVERSION_ID=12\n', True),
        ("ID=other\nVERSION_ID=12\n", False),
        ('ID=debian\nVERSION_ID=12$(touch "$HOME/executed")\n', False),
    ],
)
def test_cached_browser_dependencies_are_exported(tmp_path, release, supported):
    browser = tmp_path / "browsers/chromium-1/chrome-linux64/chrome"
    browser.parent.mkdir(parents=True)
    browser.touch()
    cache = tmp_path / ".cache/lane-concurrency/browser-deps-bookworm-amd64"
    cache.mkdir(parents=True)
    (cache / ".complete").touch()
    commands = tmp_path / "bin"
    commands.mkdir()
    ldd = commands / "ldd"
    ldd.write_text("#!/bin/sh\necho 'libmissing.so => not found'\n")
    ldd.chmod(0o755)
    for name, body in {
        "uname": "echo Linux",
        "dpkg": "echo amd64",
    }.items():
        command = commands / name
        command.write_text(f"#!/bin/sh\n{body}\n")
        command.chmod(0o755)
    os_release = tmp_path / "os-release"
    os_release.write_text(release)
    grep = commands / "grep"
    grep.write_text(
        f'#!/bin/bash\nif [ "${{@: -1}}" = /etc/os-release ]; then\n'
        f'  exec "{shutil.which("grep")}" "$1" "$2" "$OS_RELEASE"\nfi\n'
        f'exec "{shutil.which("grep")}" "$@"\n'
    )
    grep.chmod(0o755)
    env = dict(os.environ, OS_RELEASE=str(os_release), HOME=str(tmp_path))
    env["PATH"] = f"{commands}:{env['PATH']}"
    env.pop("LD_LIBRARY_PATH", None)
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1" "$2"; printf "%s\\n%s\\n" "$LD_LIBRARY_PATH" "$FONTCONFIG_FILE"',
            "_",
            str(SCRIPT),
            str(browser),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert not (tmp_path / "executed").exists()
    if not supported:
        assert result.returncode != 0
        assert "Chromium libraries or fonts are missing" in result.stderr
        return
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"{cache}/usr/lib/x86_64-linux-gnu:{cache}/lib/x86_64-linux-gnu",
        f"{cache}/fonts.conf",
    ]
