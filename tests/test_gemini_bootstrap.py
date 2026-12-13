import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_gemini_token.py"
TOKEN = Path(".gemini/antigravity-cli/antigravity-oauth-token")


def run_check(home, *args):
    return subprocess.run([sys.executable, str(SCRIPT), str(home), *args], capture_output=True, text=True)


def make_token(home, content=b"fake-token"):
    home.mkdir(mode=0o700)
    (home / ".gemini").mkdir(mode=0o700)
    (home / ".gemini/antigravity-cli").mkdir(mode=0o700)
    path = home / TOKEN
    path.write_bytes(content)
    path.chmod(0o600)
    return path


def test_offline_check_accepts_private_opaque_token_without_disclosure(tmp_path):
    home = tmp_path / "home"
    token = make_token(home, b"fake-token\x00opaque")
    before = token.stat().st_mode
    result = run_check(home)
    assert result.returncode == 0
    assert "offline" in result.stdout.lower()
    assert "fake-token" not in result.stdout + result.stderr
    assert token.read_bytes() == b"fake-token\x00opaque"
    assert token.stat().st_mode == before


@pytest.mark.parametrize("part", ["", ".gemini", ".gemini/antigravity-cli", str(TOKEN)])
def test_refuses_nonprivate_modes(tmp_path, part):
    home = tmp_path / "home"
    make_token(home)
    (home / part).chmod(0o755 if part != str(TOKEN) else 0o644)
    assert run_check(home).returncode != 0


@pytest.mark.parametrize("part", [".gemini", ".gemini/antigravity-cli", str(TOKEN)])
def test_refuses_symlinks(tmp_path, part):
    home = tmp_path / "home"
    make_token(home)
    path = home / part
    moved = tmp_path / "moved"
    path.rename(moved)
    path.symlink_to(moved)
    assert run_check(home).returncode != 0


def test_refuses_hardlink_empty_oversized_and_provisioning(tmp_path):
    home = tmp_path / "home"
    token = make_token(home, b"")
    assert run_check(home).returncode != 0
    token.write_bytes(b"x" * (1024 * 1024 + 1))
    assert run_check(home).returncode != 0
    token.write_bytes(b"fake-token")
    os.link(token, tmp_path / "link")
    assert run_check(home).returncode != 0
    assert run_check(home, "--provision").returncode != 0


DOC = SCRIPT.parents[1] / "docs/engines.md"
BROWSER_VARS = {
    "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "BROWSER",
    "LANG", "LC_ALL", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
}  # fmt: skip
BASE_VARS = {"HOME", "PATH", "TERM", "AGY_CLI_FORCE_FILE_TOKEN_STORAGE"}


def bootstrap_command():
    # Select by content, not position, so reordering the doc cannot silently pick another block.
    section = DOC.read_text().split("### Owner-local bootstrap", 1)[1]
    blocks = [b.split("```", 1)[0] for b in section.split("```sh\n")[1:]]
    # The sign-in block is the one that creates the home; the smoke test block only uses it.
    (command,) = [b for b in blocks if ".agy-owner-home" in b and "env -i" in b and 'mkdir "$AGY_HOME"' in b]
    return command


def smoke_command():
    section = DOC.read_text().split("#### Local smoke test", 1)[1].split("\n#### ", 1)[0]
    (command,) = [b.split("```", 1)[0] for b in section.split("```sh\n")[1:]]
    return command


def install_fake_agy(tmp_path):
    out = tmp_path / "agy-env.txt"
    cli = tmp_path / "bin" / "agy"
    cli.parent.mkdir()
    # sh itself adds PWD/SHLVL/_/OLDPWD; filter them so the file shows only what the doc command passed.
    cli.write_text(f"#!/bin/sh\n/usr/bin/env | grep -v -E '^(PWD|OLDPWD|SHLVL|_)=' > {out}\n")
    cli.chmod(0o755)
    return cli, out


def run_bootstrap(tmp_path, extra_env=None, path=None, install=True):
    if install:
        cli, out = install_fake_agy(tmp_path)
    else:
        cli, out = tmp_path / "bin" / "agy", tmp_path / "agy-env.txt"
    outer = tmp_path / "outer"
    outer.mkdir(exist_ok=True)
    env = {
        "HOME": str(outer),
        "PATH": path if path is not None else f"{cli.parent}:{os.defpath}",
        "TERM": "xterm",
        "GEMINI_API_KEY": "fake",
        "SSH_AUTH_SOCK": "outside-home",
        "XDG_CONFIG_HOME": "outside-home",
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "0",
        **(extra_env or {}),
    }
    result = subprocess.run(["sh", "-c", bootstrap_command()], env=env, capture_output=True, text=True)
    return result, out, outer


def test_documented_bootstrap_environment_is_exactly_the_allowlist(tmp_path):
    result, out, outer = run_bootstrap(tmp_path)
    assert result.returncode == 0, result.stderr
    seen = dict(line.split("=", 1) for line in out.read_text().splitlines())
    assert set(seen) == BASE_VARS
    home = outer / ".agy-owner-home"
    assert seen["HOME"] == str(home) != str(outer)
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert seen["PATH"] == "/usr/local/bin:/usr/bin:/bin"
    assert seen["TERM"] == "xterm"
    assert seen["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"


def test_documented_bootstrap_passes_only_set_browser_variables(tmp_path):
    extra = {"DISPLAY": ":0", "HTTPS_PROXY": "http://p:1"}
    # The session bus is the keyring's channel; passing it could keep the token out of the file.
    result, out, _ = run_bootstrap(tmp_path, {**extra, "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x"})
    assert result.returncode == 0, result.stderr
    seen = dict(line.split("=", 1) for line in out.read_text().splitlines())
    assert set(seen) == BASE_VARS | set(extra)
    assert {k: seen[k] for k in extra} == extra
    assert set(extra) <= BROWSER_VARS


@pytest.mark.parametrize("bad", [".", "", "relative/bin"])
def test_documented_bootstrap_refuses_untrusted_path(tmp_path, bad):
    result, out, outer = run_bootstrap(tmp_path, path=f"{bad}:{tmp_path / 'bin'}:{os.defpath}")
    assert result.returncode != 0
    assert not out.exists()
    assert not (outer / ".agy-owner-home").exists()


def test_documented_bootstrap_refuses_writable_agy(tmp_path):
    cli, out = install_fake_agy(tmp_path)
    cli.chmod(0o777)
    result, _, _ = run_bootstrap(tmp_path, install=False)
    assert result.returncode != 0
    assert not out.exists()


def test_documented_bootstrap_refuses_existing_home(tmp_path):
    (tmp_path / "outer/.agy-owner-home").mkdir(parents=True)
    result, out, _ = run_bootstrap(tmp_path)
    assert result.returncode != 0
    assert not out.exists()


def test_docs_cover_revocation_and_stale_home_cleanup():
    text = DOC.read_text()
    section = text.split("### Owner-local bootstrap", 1)[1].split("## Choosing the engine", 1)[0]
    assert "revoke" in section.lower()
    assert 'rm -rf -- "$HOME/.agy-owner-home"' in section
    assert "agy-home.*" in section
    assert "Alternate auth routes" in section
    assert "AGY_ADC_AUTH" in section and "unverified" in section


def load_helper():
    spec = importlib.util.spec_from_file_location("check_gemini_token", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_main(monkeypatch, module, home):
    monkeypatch.setattr(sys, "argv", ["check_gemini_token.py", str(home)])
    return module.main()


def test_helper_refuses_non_posix(monkeypatch, tmp_path, capsys):
    home = tmp_path / "home"
    make_token(home)
    module = load_helper()
    monkeypatch.setattr(os, "name", "nt")
    assert run_main(monkeypatch, module, home) == 2
    assert "POSIX" in capsys.readouterr().err


def test_helper_accepts_mode_0400(monkeypatch, tmp_path):
    home = tmp_path / "home"
    make_token(home).chmod(0o400)
    assert run_main(monkeypatch, load_helper(), home) == 0


def test_helper_rejects_executable_token(monkeypatch, tmp_path):
    home = tmp_path / "home"
    make_token(home).chmod(0o700)
    assert run_main(monkeypatch, load_helper(), home) == 1


def test_helper_rejects_symlinked_home(monkeypatch, tmp_path):
    real = tmp_path / "real"
    make_token(real)
    link = tmp_path / "link"
    link.symlink_to(real)
    assert run_main(monkeypatch, load_helper(), link) == 1


def test_helper_rejects_home_owned_by_another_user(monkeypatch, tmp_path, capsys):
    home = tmp_path / "home"
    make_token(home)
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(home).st_uid + 1)
    assert run_main(monkeypatch, load_helper(), home) == 1
    assert "keyring" in capsys.readouterr().err


def run_smoke(tmp_path, extra_env=None, path=None, make_home=True, mode=0o755, reply="echo OK"):
    out = tmp_path / "agy-calls.txt"
    cli = tmp_path / "bin" / "agy"
    cli.parent.mkdir(exist_ok=True)
    # Each call records its argv and environment; --version answers like a CLI, -p like a model.
    cli.write_text(
        "#!/bin/sh\n"
        f"{{ echo \"ARGV $*\"; /usr/bin/env | grep -v -E '^(PWD|OLDPWD|SHLVL|_)='; }} >> {out}\n"
        f'case "$1" in --version) echo "agy 1.5.16";; -p) {reply};; esac\n'
    )
    cli.chmod(mode)
    outer = tmp_path / "outer"
    outer.mkdir(exist_ok=True)
    if make_home:
        (outer / ".agy-owner-home").mkdir(mode=0o700, exist_ok=True)
    env = {
        "HOME": str(outer),
        "PATH": path if path is not None else f"{cli.parent}:{os.defpath}",
        "TERM": "xterm",
        "GEMINI_API_KEY": "fake",
        "DISPLAY": ":0",
        "BROWSER": "firefox",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x",
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "0",
        **(extra_env or {}),
    }
    result = subprocess.run(["sh", "-c", smoke_command()], env=env, capture_output=True, text=True)
    return result, out, outer


def smoke_calls(out):
    calls: list[tuple[str, dict[str, str]]] = []
    for line in out.read_text().splitlines():
        if line.startswith("ARGV "):
            calls.append((line[5:], {}))
        else:
            key, _, value = line.partition("=")
            calls[-1][1][key] = value
    return calls


def test_documented_smoke_test_matches_the_sign_in_environment(tmp_path):
    result, out, outer = run_smoke(tmp_path, {"HTTPS_PROXY": "http://p:1", "LANG": "C.UTF-8"})
    assert result.returncode == 0, result.stderr
    assert "agy 1.5.16" in result.stdout and "OK" in result.stdout
    assert "smoke test exit status: 0" in result.stdout
    calls = smoke_calls(out)
    assert [argv for argv, _ in calls] == ["--version", "-p Reply with the single word OK"]
    for _, seen in calls:
        # No display, browser or session bus: a missing token file fails rather than logging in again.
        assert set(seen) == BASE_VARS | {"HTTPS_PROXY", "LANG"}
        assert seen["HOME"] == str(outer / ".agy-owner-home")
        assert seen["PATH"] == "/usr/local/bin:/usr/bin:/bin"
        assert seen["TERM"] == "xterm"
        assert seen["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"


def test_documented_smoke_test_reports_a_failing_prompt(tmp_path):
    result, _, _ = run_smoke(tmp_path, reply="exit 3")
    assert result.returncode == 0, result.stderr
    assert "smoke test exit status: 3" in result.stdout and "OK" not in result.stdout


@pytest.mark.parametrize("bad", [".", "", "relative/bin"])
def test_documented_smoke_test_refuses_untrusted_path(tmp_path, bad):
    result, out, _ = run_smoke(tmp_path, path=f"{bad}:{tmp_path / 'bin'}:{os.defpath}")
    assert result.returncode != 0
    assert not out.exists()


def test_documented_smoke_test_refuses_writable_agy(tmp_path):
    result, out, _ = run_smoke(tmp_path, mode=0o777)
    assert result.returncode != 0
    assert not out.exists()


def test_documented_smoke_test_needs_the_signed_in_home(tmp_path):
    result, out, outer = run_smoke(tmp_path, make_home=False)
    assert result.returncode != 0 and "sign-in block first" in result.stderr
    assert not out.exists()
    assert not (outer / ".agy-owner-home").exists()
    (outer / "elsewhere").mkdir(mode=0o700)
    (outer / ".agy-owner-home").symlink_to(outer / "elsewhere")
    result, out, _ = run_smoke(tmp_path, make_home=False)
    assert result.returncode != 0
    assert not out.exists()
