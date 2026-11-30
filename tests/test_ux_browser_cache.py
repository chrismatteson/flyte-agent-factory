"""The render probe and render must see the same Chromium despite gate cache isolation."""

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("layout", ["default", "xdg", "explicit"])
def test_render_uses_browser_seen_by_probe(tmp_path: Path, layout: str) -> None:
    # Reuse the installed browser in a synthetic home without copying its binaries.
    installed = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "/ms-playwright"))
    if not installed.is_dir():
        installed = Path.home() / ".cache" / "ms-playwright"
    home = tmp_path / "home"
    cache = home / ".cache" if layout != "xdg" else tmp_path / "original-cache"
    cache.mkdir(parents=True)
    (cache / "ms-playwright").symlink_to(installed, target_is_directory=True)
    # Hide only the slot-specific fallback; the renderer and Chromium run normally.
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "sitecustomize.py").write_text(
        "from pathlib import Path\n"
        "original = Path.is_dir\n"
        "def is_dir(self):\n"
        "    return False if str(self) == '/ms-playwright' else original(self)\n"
        "Path.is_dir = is_dir\n"
    )
    env = os.environ.copy()
    env.update(HOME=str(home), PYTHONPATH=os.pathsep.join([str(shim), env.get("PYTHONPATH", "")]))
    env.pop("PLAYWRIGHT_BROWSERS_PATH", None)
    env.pop("XDG_CACHE_HOME", None)
    if layout == "xdg":
        env["XDG_CACHE_HOME"] = str(cache)
    if layout == "explicit":
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(installed)
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-n",
            "0",
            "--basetemp",
            str(tmp_path / "nested-pytest"),
            "tests/test_ux_checks_render.py::test_a_good_page_passes_at_the_default_viewports_and_leaves_evidence",
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=os.name == "posix",
    )
    try:
        stdout, stderr = process.communicate(timeout=450)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # The process group has already exited.
        else:
            process.kill()
        stdout, stderr = process.communicate()
        pytest.fail(f"nested browser test timed out\n{stdout}{stderr}")
    assert process.returncode == 0, stdout + stderr
