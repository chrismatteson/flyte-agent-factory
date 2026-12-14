"""The standards bundle travels as a file named by a digest, never inside the profile's environment variable.

One environment string is capped at 128 KiB by Linux, and a workspace's standards can be several hundred KB
(unionai-oss/flyte-agent-factory#128).
"""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import json
import os
import random
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import flyte
import pytest
from flyte._code_bundle import build_code_bundle

from flyte_agent_factory import _deploy, _profile, _standards, _standards_bundle
from tests._standards import TEMPLATE

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
WORK = ROOT / "tests/profiles/work.toml"
#: One environment string: `MAX_ARG_STRLEN` is 32 pages.
ENV_STRING_LIMIT = 128 * 1024


def standards_dir(tmp_path: Path, megabytes_of_hex: float = 1.2) -> Path:
    """The template's engineering and security, each with a rule whose body is random hex."""
    directory = tmp_path / "standards"
    directory.mkdir()
    for name in ("engineering", "security"):
        text = (TEMPLATE / f"{name}.md").read_text()
        filler = secrets.token_hex(int(megabytes_of_hex * 1_000_000 / 2))
        rule = f"\n## FILLER-{name.upper()} SHOULD\nWhy: bulk.\nCheck: none.\nEnforced: judgement\n{filler}\n"
        (directory / f"{name}.md").write_text(text + rule)
    return directory


def profile_for(directory: Path) -> _profile.Profile:
    return _profile.parse(WORK.read_text() + f'\n[standards]\ndir = "{directory}"\n', str(WORK))


@pytest.fixture
def big(tmp_path):
    directory = standards_dir(tmp_path)
    profile = profile_for(directory)
    original = _standards.capture(profile.standards, profile.source_dir)
    assert sum(len(t) for t in original.values()) >= 1024 * 1024
    return profile, original


def test_a_large_set_is_a_digest_line_in_the_profile_text(big):
    profile, original = big
    text = profile.deployment_text()
    assert len(text.encode()) < 16 * 1024
    first = text.splitlines()[0]
    assert first == f'standards_digest = "{profile.resolve_bundle_digest()}"'
    assert (
        profile.resolve_bundle_digest().startswith("sha256:")
        and len(profile.resolve_bundle_digest()) == len("sha256:") + 64
    )
    assert "standards_payload" not in text
    assert _profile.parse(text, _profile.TOML_ENV).captured_standards() == original
    # The compressed bundle is what no environment string could carry.
    assert len(_standards.encode(original)) > ENV_STRING_LIMIT


def test_every_env_string_of_a_large_set_fits_and_a_real_exec_reaches_the_standards(big, monkeypatch):
    profile, original = big
    monkeypatch.setattr(_profile, "current", lambda: profile)
    pod = _profile.pod_env()
    child = _profile.child_env(profile, {})
    for env in (pod, child):
        for name, value in env.items():
            assert len(f"{name}={value}".encode()) + 1 < ENV_STRING_LIMIT, name
    code = (
        "import json, sys\n"
        "from flyte_agent_factory import _profile\n"
        "json.dump(_profile.current().captured_standards(), sys.stdout)\n"
    )
    run = subprocess.run(
        [sys.executable, "-c", code],
        env={**_profile.child_env(profile, dict(os.environ)), "PYTHONPATH": str(SRC)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    assert json.loads(run.stdout) == original


def test_the_embedded_payload_this_replaces_cannot_be_exec_d(big):
    """The old transport: over Linux's one-string limit, and macOS's whole-environment one (1 MiB) too."""
    _, original = big
    payload = _standards.encode(original)
    text = f'standards_payload = "{payload}"\n' + WORK.read_text()
    assert len(text.encode()) > max(ENV_STRING_LIMIT, 1024 * 1024)
    env = {**os.environ, _profile.TOML_ENV: text}
    with pytest.raises(OSError) as raised:
        subprocess.run([sys.executable, "-c", "pass"], env=env, check=False, timeout=120)
    assert raised.value.errno == errno.E2BIG


def new_tree(tmp_path: Path) -> Path:
    """A `src` that has `_standards_bundle` (an engine of this release), whatever else it lacks."""
    src = tmp_path / "src"
    (src / "flyte_agent_factory").mkdir(parents=True)
    (src / "flyte_agent_factory" / "_standards_bundle.py").write_text("")
    return src


def stage_tree(tmp_path: Path, profile: _profile.Profile) -> tuple[Path, Path]:
    """A copy of the engine's `src` in a git repository that ignores the staging directory, bundle staged."""
    tree = tmp_path / "tree"
    # Not the checkout's own `_standards_bundles`: a developer who ran `flyte run` here legitimately has one.
    shutil.copytree(
        SRC, tree / "src", ignore=shutil.ignore_patterns("__pycache__", "*.pyc", _standards_bundle.BUNDLE_DIR)
    )
    (tree / ".gitignore").write_text("src/flyte_agent_factory/_standards_bundles/\n")
    subprocess.run(["git", "init", "-q", str(tree)], check=True, timeout=120)
    staged = _standards_bundle.find_staging_dir(tree / "src") / (
        profile.resolve_bundle_digest().removeprefix("sha256:") + ".bundle"
    )
    staged.parent.mkdir()
    staged.write_text(_standards_bundle.read(profile.resolve_bundle_digest()))
    return tree / "src", staged


def extract(tgz: str, into: Path) -> None:
    with tarfile.open(tgz) as archive:
        archive.extractall(into, filter="data")


def test_flytes_code_bundle_includes_the_staged_file_despite_gitignore(big, tmp_path):
    profile, _ = big
    src, staged = stage_tree(tmp_path, profile)
    assert subprocess.run(["git", "check-ignore", "-q", str(staged)], cwd=src, timeout=120).returncode == 0
    bundle = asyncio.run(
        build_code_bundle(src, dryrun=True, copy_style="all", additional_files=(str(staged),))
    )
    assert bundle.tgz
    names = tarfile.open(bundle.tgz).getnames()
    assert staged.relative_to(src).as_posix() in names


def test_a_pod_reaches_every_captured_file_from_the_extracted_code_bundle(big, tmp_path):
    profile, original = big
    src, staged = stage_tree(tmp_path, profile)
    bundle = asyncio.run(
        build_code_bundle(src, dryrun=True, copy_style="all", additional_files=(str(staged),))
    )
    assert bundle.tgz
    pod = tmp_path / "pod"
    pod.mkdir()
    extract(bundle.tgz, pod)
    assert (pod / staged.relative_to(src)).is_file()
    empty = tmp_path / "empty"
    empty.mkdir()
    code = (
        "import json, sys\n"
        "from flyte_agent_factory import _profile\n"
        "json.dump(_profile.current().captured_standards(), sys.stdout)\n"
    )
    run = subprocess.run(
        [sys.executable, "-c", code],
        # No local cache and no workspace `standards/`: only the file from the code bundle can answer.
        env={
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(pod),
            "HOME": str(empty),
            "XDG_CACHE_HOME": str(empty),
            "TMPDIR": str(empty),
            _profile.TOML_ENV: profile.deployment_text(),
        },
        cwd=pod,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    assert json.loads(run.stdout) == original


def test_environments_get_the_staged_file_in_their_include(big, tmp_path, monkeypatch):
    # As in a deploy child: the profile comes from the text, so it has its digest.
    monkeypatch.delenv(_standards_bundle.NO_STAGING_ENV)
    profile = _profile.parse(big[0].deployment_text(), _profile.TOML_ENV)
    monkeypatch.setattr(_profile, "current", lambda: profile)
    monkeypatch.setattr(_standards_bundle, "find_staging_dir", lambda _src: tmp_path / "staged")
    staged = tmp_path / "staged" / (profile.resolve_bundle_digest().removeprefix("sha256:") + ".bundle")
    staged.parent.mkdir()
    staged.write_text(_standards_bundle.read(profile.standards_digest))
    leaf = flyte.TaskEnvironment(name="transport-leaf")
    top = flyte.TaskEnvironment(name="transport-top", depends_on=[leaf], include=("other.py",))
    _standards_bundle.add_to_environments(top, top)
    assert top.include == ("other.py", str(staged))
    assert leaf.include == (str(staged),)


def test_the_deploy_children_add_the_bundle_to_what_they_deploy():
    assert "add_to_environments(*envs, strict=True)" in _deploy.SLOTS_CHILD
    assert "add_to_environments(*envs, strict=True)" in _deploy.FACTORY_CHILD


@pytest.mark.parametrize("code", [0, 3])
def test_a_deploy_child_sees_the_staged_file_and_it_is_gone_after(big, tmp_path, code):
    profile, _ = big
    src = new_tree(tmp_path)
    seen = tmp_path / "seen"
    script = (
        "import sys, pathlib\n"
        "found = list(pathlib.Path('flyte_agent_factory/_standards_bundles').glob('*.bundle'))\n"
        f"pathlib.Path({str(seen)!r}).write_text(','.join(p.name for p in found))\n"
        f"sys.exit({code})\n"
    )
    result = _deploy._run_child(profile, script, src, dict(os.environ), dry_run=True)
    assert result == code
    assert seen.read_text() == profile.resolve_bundle_digest().removeprefix("sha256:") + ".bundle"
    assert not _standards_bundle.find_staging_dir(src).exists()


def test_a_deploy_child_that_cannot_start_still_unstages(big, tmp_path, monkeypatch):
    profile, _ = big
    src = new_tree(tmp_path)

    def broken(*_a, **_kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "run", broken)
    with pytest.raises(KeyboardInterrupt):
        _deploy._run_child(profile, "pass", src, {}, dry_run=True)
    assert not _standards_bundle.find_staging_dir(src).exists()


def test_a_missing_bundle_is_an_error_naming_the_digest_not_no_standards(tmp_path):
    digest = "sha256:" + "0" * 64
    profile = _profile.parse(f'standards_digest = "{digest}"\n' + WORK.read_text(), _profile.TOML_ENV)
    assert profile.standards_digest == digest  # parsing needs no file
    with pytest.raises(ValueError, match=rf"^\[standards\] bundle {digest} not found.*redeploy"):
        profile.captured_standards()


def test_a_bundle_that_does_not_match_its_digest_is_refused(tmp_path):
    encoded = _standards.encode({"engineering.md": "# real\n"})
    digest = _standards_bundle.save(encoded)
    cached = _standards_bundle._list_cache_dirs()[0] / (digest.removeprefix("sha256:") + ".bundle")
    cached.write_text(_standards.encode({"engineering.md": "# tampered\n"}))
    profile = _profile.parse(f'standards_digest = "{digest}"\n' + WORK.read_text(), _profile.TOML_ENV)
    with pytest.raises(
        ValueError, match=rf"^\[standards\] bundle {digest} not found.*does not match.*redeploy"
    ):
        profile.captured_standards()


@pytest.mark.parametrize("digest", ["sha256:abc", "md5:" + "0" * 32, "sha256:" + "G" * 64, ""])
def test_a_malformed_digest_is_a_profile_error_unless_absent(digest):
    text = f'standards_digest = "{digest}"\n' + WORK.read_text()
    if digest:
        with pytest.raises(_profile.ProfileError, match="standards_digest"):
            _profile.parse(text, _profile.TOML_ENV)
    else:
        assert _profile.parse(text, _profile.TOML_ENV).standards_digest == ""


def test_a_profile_cannot_carry_both_a_digest_and_a_payload():
    payload = _standards.encode({"engineering.md": "# x\n"})
    text = (
        f'standards_digest = "{_standards_bundle.compute_digest(payload)}"\nstandards_payload = "{payload}"\n'
    )
    with pytest.raises(_profile.ProfileError, match="not both"):
        _profile.parse(text + WORK.read_text(), _profile.TOML_ENV)


def test_a_legacy_payload_profile_still_parses_and_is_redeployed_as_a_digest():
    files = {"engineering.md": "# legacy rules\n", "security.md": "# s\n"}
    payload = _standards.encode(files)
    legacy = _profile.parse(f'standards_payload = "{payload}"\n' + WORK.read_text(), _profile.TOML_ENV)
    assert legacy.captured_standards() == files
    assert legacy.standards_digest == _standards_bundle.compute_digest(payload)
    text = legacy.deployment_text()
    assert text.startswith(f'standards_digest = "{legacy.standards_digest}"\n')
    assert "standards_payload" not in text
    assert _profile.parse(text, _profile.TOML_ENV).captured_standards() == files


def test_a_set_over_the_limit_fails_at_capture_with_its_size_the_limit_and_the_fix(tmp_path, monkeypatch):
    monkeypatch.setattr(_standards, "MAX_FILES", 100_000)
    profile = profile_for(standards_dir(tmp_path, 0.2))
    with pytest.raises(
        ValueError, match=r"total [\d,]+ bytes uncompressed, over the 100,000-byte limit; remove files"
    ):
        profile.deployment_text()
    with pytest.raises(_profile.ProfileError, match="over the 100,000-byte limit"):
        _profile.shipped(
            WORK.read_text() + f'\n[standards]\ndir = "{profile.standards.dir}"\n', "w", tmp_path
        )


def test_check_in_tree_refuses_a_set_over_the_real_limit_before_any_deploy(tmp_path):
    tree = tmp_path / "engine"
    tree.mkdir()
    standards_dir(tree, 4.5)
    text = WORK.read_text() + '\n[standards]\ndir = "standards"\n'
    with pytest.raises(
        _deploy.DeployError, match=r"total [\d,]+ bytes uncompressed, over the 8,388,608-byte limit"
    ):
        _deploy.check_in_tree(SRC, text, "the profile", tree=tree, base_env={})


def test_the_limit_is_decode_s_zip_bomb_guard_too(monkeypatch):
    encoded = _standards.encode({"a.md": "x" * 1000})
    monkeypatch.setattr(_standards, "MAX_FILES", 500)
    with pytest.raises(ValueError, match="invalid or oversized"):
        _standards.decode(encoded)


def test_digest_is_of_the_encoded_bytes():
    encoded = _standards.encode({"a.md": "b"})
    assert (
        _standards_bundle.compute_digest(encoded) == "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()
    )


def test_a_text_from_a_pod_is_shared_with_the_engine_tree_children_through_the_cache(tmp_path, monkeypatch):
    encoded = _standards.encode({"engineering.md": "# from a pod\n"})
    digest = _standards_bundle.compute_digest(encoded)
    beside_the_code = tmp_path / "package"
    beside_the_code.mkdir()
    (beside_the_code / (digest.removeprefix("sha256:") + ".bundle")).write_text(encoded)
    monkeypatch.setattr(
        _standards_bundle, "_list_candidates", lambda d: [beside_the_code / f"{d[7:]}.bundle"]
    )
    cached = _standards_bundle._list_cache_dirs()[0] / (digest.removeprefix("sha256:") + ".bundle")
    assert not cached.exists()
    _standards_bundle.share(f'standards_digest = "{digest}"\n' + WORK.read_text())
    assert cached.read_text() == encoded
    _standards_bundle.share(WORK.read_text())  # no digest: nothing to do
    with pytest.raises(_deploy.DeployError, match="not found"):
        _deploy._run_in_tree(
            tmp_path,
            [],
            text='standards_digest = "sha256:' + "1" * 64 + '"\n',
            base_env={},
            timeout=5,
            capture=True,
        )


# --- engine trees from before the digest: they get the legacy line, and their children tolerate no module ---


def small_profile(tmp_path: Path) -> _profile.Profile:
    return profile_for(standards_dir(tmp_path, 0.01))


def old_tree(tmp_path: Path, child: str = "") -> Path:
    """A `src` of an engine from before `_standards_bundle`, whose `_deploy_child` is `child`."""
    src = tmp_path / "old" / "src"
    (src / "flyte_agent_factory").mkdir(parents=True, exist_ok=True)
    (src / "flyte_agent_factory" / "__init__.py").write_text("")
    (src / "flyte_agent_factory" / "_deploy_child.py").write_text(child)
    return src


def test_an_older_tree_gets_the_legacy_payload_line_a_newer_one_the_digest(tmp_path):
    profile = small_profile(tmp_path)
    text = profile.deployment_text()
    assert _standards_bundle.convert_text_for_tree(text, SRC) == text
    legacy = _standards_bundle.convert_text_for_tree(text, old_tree(tmp_path))
    assert legacy.startswith('standards_payload = "') and "standards_digest" not in legacy
    assert legacy.endswith(profile.text)
    parsed = _profile.parse(legacy, _profile.TOML_ENV)
    assert parsed.standards_digest == profile.resolve_bundle_digest()
    assert parsed.captured_standards() == profile.captured_standards()
    assert (
        _standards_bundle.convert_text_for_tree(profile.text, old_tree(tmp_path)) == profile.text
    )  # no line


def test_a_set_too_large_for_an_older_engine_is_refused_clearly(big, tmp_path):
    with pytest.raises(ValueError, match=r"older engine at .* cannot take a set this large.*96,000"):
        _standards_bundle.convert_text_for_tree(big[0].deployment_text(), old_tree(tmp_path))


def test_run_in_tree_hands_an_older_tree_the_legacy_line(tmp_path):
    profile = small_profile(tmp_path)
    src = old_tree(tmp_path, "import sys\nsys.stdout.write(sys.stdin.read())\n")
    code, out, err = _deploy._run_in_tree(
        src, ["check"], text=profile.deployment_text(), base_env=os.environ, timeout=60, capture=True
    )
    assert code == 0, err
    assert out.startswith('standards_payload = "') and "standards_digest" not in out
    assert _profile.parse(out, _profile.TOML_ENV).captured_standards() == profile.captured_standards()


def test_run_in_tree_refuses_a_set_too_large_for_an_older_tree_before_running_it(big, tmp_path):
    marker = tmp_path / "ran"
    src = old_tree(tmp_path, f"import pathlib\npathlib.Path({str(marker)!r}).write_text('x')\n")
    with pytest.raises(_deploy.DeployError, match="older engine at .* cannot take a set this large"):
        _deploy._run_in_tree(
            src, ["check"], text=big[0].deployment_text(), base_env=os.environ, timeout=60, capture=True
        )
    assert not marker.exists()


def test_run_child_hands_an_older_tree_the_legacy_line_and_stages_nothing(tmp_path):
    profile = small_profile(tmp_path)
    src = old_tree(tmp_path)
    seen = tmp_path / "seen"
    script = (
        "import os, pathlib\n"
        f"pathlib.Path({str(seen)!r}).write_text(os.environ[{_profile.TOML_ENV!r}])\n"
        "assert not pathlib.Path('flyte_agent_factory/_standards_bundles').exists()\n"
    )
    assert _deploy._run_child(profile, script, src, dict(os.environ), dry_run=True) == 0
    assert seen.read_text().startswith('standards_payload = "')
    assert _profile.parse(seen.read_text(), _profile.TOML_ENV).captured_standards() == (
        profile.captured_standards()
    )


def test_run_child_refuses_a_set_too_large_for_an_older_tree_before_running_the_child(big, tmp_path):
    src = old_tree(tmp_path)
    marker = tmp_path / "ran"
    script = f"import pathlib\npathlib.Path({str(marker)!r}).write_text('x')\n"
    with pytest.raises(_deploy.DeployError, match="older engine at .* cannot take a set this large"):
        _deploy._run_child(big[0], script, src, dict(os.environ), dry_run=True)
    assert not marker.exists()


def test_the_deploy_children_run_against_a_tree_without_the_bundle_module(tmp_path):
    src = old_tree(tmp_path)
    (src / "flyte_agent_factory" / "_profile.py").write_text("def set_deployer_env(values):\n    pass\n")
    (src / "flyte_agent_factory" / "_profile_oss.py").write_text("")
    use = "add_to_environments(strict=True)\nprint('ok')\n"
    script = "import os, sys\n" + _deploy._TAKE_DEPLOYER_ENV + use
    run = subprocess.run(
        [sys.executable, "-c", script],
        env={"PATH": os.environ["PATH"], "PYTHONPATH": str(src)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0 and run.stdout.strip() == "ok", run.stderr[-2000:]


def test_the_deploy_children_init_an_older_tree_without_the_image_preflight(tmp_path):
    """An engine tree from before `_image_reuse` initialises with the profile's builder, as it did then."""
    src = old_tree(tmp_path)
    package = src / "flyte_agent_factory"
    (package / "_profile.py").write_text(
        "import types\n"
        "def set_deployer_env(values):\n    pass\n"
        "def require():\n    return types.SimpleNamespace(backend='oss')\n"
    )
    (package / "_profile_oss.py").write_text("def builder(backend):\n    return 'builder-of-' + backend\n")
    (package / "_union_identity.py").write_text(
        "class IdentityMissing(Exception):\n    pass\n"
        "def init_for_script(profile, **kwargs):\n    print(kwargs['image_builder'])\n"
    )
    script = "import os, sys\nroot = '.'\n" + _deploy._INIT
    run = subprocess.run(
        [sys.executable, "-c", script, "", "", "project", "domain"],
        env={"PATH": os.environ["PATH"], "PYTHONPATH": str(src)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0 and run.stdout.strip() == "builder-of-oss", run.stderr[-2000:]


# --- `flyte run` from a checkout: no deploy child stages the file, so importing the environments does ---


def digest_profile(tmp_path: Path) -> _profile.Profile:
    return _profile.parse(small_profile(tmp_path).deployment_text(), _profile.TOML_ENV)


def test_include_stages_a_cached_bundle_and_returns_it(tmp_path, monkeypatch):
    monkeypatch.delenv(_standards_bundle.NO_STAGING_ENV)
    profile = digest_profile(tmp_path)
    monkeypatch.setattr(_profile, "current", lambda: profile)
    monkeypatch.setattr(_standards_bundle, "find_staging_dir", lambda _src: tmp_path / "staged")
    (path,) = _standards_bundle.include()
    assert Path(path).read_text() == _standards_bundle.read(profile.standards_digest)
    assert _standards_bundle.include() == (path,)  # in a pod the file is already there


def test_include_is_empty_not_an_error_without_a_bundle_unless_strict(tmp_path, monkeypatch):
    monkeypatch.delenv(_standards_bundle.NO_STAGING_ENV)
    digest = "sha256:" + "0" * 64
    profile = _profile.parse(f'standards_digest = "{digest}"\n' + WORK.read_text(), _profile.TOML_ENV)
    monkeypatch.setattr(_profile, "current", lambda: profile)
    monkeypatch.setattr(_standards_bundle, "find_staging_dir", lambda _src: tmp_path / "staged")
    assert _standards_bundle.include() == ()
    with pytest.raises(ValueError, match=f"cannot include the bundle {digest}"):
        _standards_bundle.include(strict=True)
    flyte_env = flyte.TaskEnvironment(name="transport-strict")
    with pytest.raises(ValueError, match="cannot include the bundle"):
        _standards_bundle.add_to_environments(flyte_env, strict=True)
    # No profile: nothing to include, strict or not.
    monkeypatch.setattr(_profile, "current", lambda: None)
    assert _standards_bundle.include(strict=True) == ()


def test_importing_agent_gives_its_environments_the_cached_bundle(tmp_path):
    # `flyte run` from a checkout: the switch conftest sets for the test run is not set there.
    profile = digest_profile(tmp_path)
    tree = tmp_path / "checkout" / "src"
    # Not the checkout's own `_standards_bundles`: a developer who ran `flyte run` here legitimately has one.
    shutil.copytree(
        SRC, tree, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", _standards_bundle.BUNDLE_DIR)
    )
    shutil.rmtree(_standards_bundle.find_staging_dir(tree), ignore_errors=True)
    code = (
        "import json\n"
        "from flyte_agent_factory import agent\n"
        "print(json.dumps([list(e.include) for e in (agent.env, agent.subagent_env, agent.setup_env)]))\n"
    )
    run = subprocess.run(
        [sys.executable, "-c", code],
        env={
            **{
                k: v
                for k, v in os.environ.items()
                if k not in (_profile.PROFILE_ENV, _standards_bundle.NO_STAGING_ENV)
            },
            "PYTHONPATH": str(tree),
            _profile.TOML_ENV: profile.deployment_text(),
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    expected = str(
        _standards_bundle.find_staging_dir(tree)
        / (profile.standards_digest.removeprefix("sha256:") + ".bundle")
    )
    included = json.loads(run.stdout.strip().splitlines()[-1])
    assert all(expected in names for names in included), (expected, included)
    assert Path(expected).is_file()


# --- parsing is pure ---


def test_parsing_a_legacy_payload_writes_no_file(tmp_path, monkeypatch):
    files = {"engineering.md": "# legacy rules\n"}
    payload = _standards.encode(files)
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("a file, so nothing can be created under it")
    for variable in ("HOME", "TMPDIR", "XDG_CACHE_HOME", "AGENT_FACTORY_STANDARDS_CACHE"):
        monkeypatch.setenv(variable, str(blocked))
    monkeypatch.setattr("tempfile.tempdir", str(blocked))
    monkeypatch.setattr(_standards_bundle, "save", lambda _p: pytest.fail("parse must not save"))
    legacy = _profile.parse(f'standards_payload = "{payload}"\n' + WORK.read_text(), _profile.TOML_ENV)
    assert legacy.standards_digest == _standards_bundle.compute_digest(payload)
    assert legacy.captured_standards() == files
    assert not list(tmp_path.glob("**/*.bundle"))


# --- one verified, atomic writer: a truncated file is replaced, a failed write leaves nothing behind ---


def stage_name(digest: str) -> str:
    return digest.removeprefix("sha256:") + ".bundle"


def isolate_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every directory `save` may use is under `tmp_path`."""
    monkeypatch.setenv("AGENT_FACTORY_STANDARDS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "tmp"))


def test_a_save_whose_rename_fails_is_an_error_and_leaves_no_temp_file(tmp_path, monkeypatch):
    isolate_caches(tmp_path, monkeypatch)

    def no_space(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", no_space)
    with pytest.raises(ValueError, match=r"^\[standards\] cannot save the bundle"):
        _standards_bundle.save(_standards.encode({"engineering.md": "# rules\n"}))
    assert list(tmp_path.rglob("*.tmp")) == []
    assert list(tmp_path.rglob("*.bundle")) == []


def test_a_save_whose_write_fails_is_an_error_and_leaves_no_temp_file(tmp_path, monkeypatch):
    isolate_caches(tmp_path, monkeypatch)
    real = tempfile.NamedTemporaryFile

    def failing_write(_text):
        raise OSError(errno.ENOSPC, "No space left on device")

    def temp_file_that_cannot_be_written(*args, **kwargs):
        handle = real(*args, **kwargs)
        monkeypatch.setattr(handle, "write", failing_write)
        return handle

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", temp_file_that_cannot_be_written)
    with pytest.raises(ValueError, match=r"^\[standards\] cannot save the bundle"):
        _standards_bundle.save(_standards.encode({"engineering.md": "# rules\n"}))
    assert list(tmp_path.rglob("*.tmp")) == []
    assert list(tmp_path.rglob("*.bundle")) == []


def test_a_save_replaces_a_truncated_cached_file(tmp_path, monkeypatch):
    isolate_caches(tmp_path, monkeypatch)
    encoded = _standards.encode({"engineering.md": "# rules\n" * 100})
    digest = _standards_bundle.compute_digest(encoded)
    cached = tmp_path / "cache" / stage_name(digest)
    cached.parent.mkdir()
    cached.write_text(encoded[:20])
    assert _standards_bundle.save(encoded) == digest
    assert cached.read_text() == encoded


def seed_truncated_and_stray(directory: Path, digest: str, encoded: str) -> Path:
    """A truncated file at the path `digest` is staged at, and another bundle's file beside it."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / stage_name(digest)).write_text(encoded[:20])
    stray = directory / ("f" * 64 + ".bundle")
    stray.write_text("not this bundle")
    return stray


def test_include_replaces_a_truncated_staged_file_and_returns_one_path(tmp_path, monkeypatch):
    monkeypatch.delenv(_standards_bundle.NO_STAGING_ENV)
    profile = digest_profile(tmp_path)
    digest = profile.standards_digest
    monkeypatch.setattr(_profile, "current", lambda: profile)
    monkeypatch.setattr(_standards_bundle, "find_staging_dir", lambda _src: tmp_path / "staged")
    seed_truncated_and_stray(tmp_path / "staged", digest, _standards_bundle.read(digest))
    paths = _standards_bundle.include()
    assert paths == (str(tmp_path / "staged" / stage_name(digest)),)
    assert _standards_bundle.compute_digest(Path(paths[0]).read_text()) == digest


def test_a_deploy_child_finds_the_staged_file_whole_and_only_the_stray_remains(tmp_path):
    profile = digest_profile(tmp_path)
    digest = profile.standards_digest
    src = new_tree(tmp_path)
    stray = seed_truncated_and_stray(
        _standards_bundle.find_staging_dir(src), digest, _standards_bundle.read(digest)
    )
    seen = tmp_path / "seen"
    script = (
        "import hashlib, pathlib\n"
        f"staged = pathlib.Path('flyte_agent_factory/_standards_bundles/{stage_name(digest)}')\n"
        "found = hashlib.sha256(staged.read_bytes()).hexdigest()\n"
        f"pathlib.Path({str(seen)!r}).write_text('sha256:' + found)\n"
    )
    assert _deploy._run_child(profile, script, src, dict(os.environ), dry_run=True) == 0
    assert seen.read_text() == digest
    assert list(_standards_bundle.find_staging_dir(src).iterdir()) == [stray]


# --- processes that build no code bundle stage nothing ---


def test_the_switch_makes_include_stage_nothing_even_with_a_cached_bundle(tmp_path, monkeypatch):
    profile = digest_profile(tmp_path)
    _standards_bundle.read(profile.standards_digest)  # it is cached: the switch alone keeps it unstaged
    monkeypatch.setattr(_profile, "current", lambda: profile)
    monkeypatch.setattr(_standards_bundle, "find_staging_dir", lambda _src: tmp_path / "staged")
    monkeypatch.setenv(_standards_bundle.NO_STAGING_ENV, "1")
    assert _standards_bundle.include() == ()
    assert _standards_bundle.include(strict=True) == ()
    assert not (tmp_path / "staged").exists()


def test_a_pod_without_a_cached_bundle_does_not_touch_the_staged_file(tmp_path, monkeypatch):
    monkeypatch.delenv(_standards_bundle.NO_STAGING_ENV)
    isolate_caches(tmp_path, monkeypatch)
    digest = _standards_bundle.compute_digest(_standards.encode({"engineering.md": "# rules\n"}))
    profile = _profile.parse(f'standards_digest = "{digest}"\n' + WORK.read_text(), _profile.TOML_ENV)
    monkeypatch.setattr(_profile, "current", lambda: profile)
    monkeypatch.setattr(_standards_bundle, "find_staging_dir", lambda _src: tmp_path / "staged")
    (tmp_path / "staged").mkdir()
    staged = tmp_path / "staged" / stage_name(digest)
    staged.write_text("truncated")
    assert _standards_bundle.include() == ()
    assert staged.read_text() == "truncated"


def test_the_deploy_check_imports_stage_nothing_in_the_tree(tmp_path):
    from flyte_agent_factory import _deploy_child

    profile = profile_for(standards_dir(tmp_path, 0.01))
    tree = tmp_path / "checkout" / "src"
    shutil.copytree(
        SRC, tree, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", _standards_bundle.BUNDLE_DIR)
    )
    env = {k: v for k, v in os.environ.items() if k != _standards_bundle.NO_STAGING_ENV}
    _deploy_child.collect_planned_secrets(profile, tree, env)
    assert not _standards_bundle.find_staging_dir(tree).exists()


def test_a_deploy_child_does_not_see_the_switch_the_parent_has(tmp_path):
    profile = digest_profile(tmp_path)
    src = new_tree(tmp_path)
    seen = tmp_path / "seen"
    script = (
        "import os, pathlib\n"
        f"pathlib.Path({str(seen)!r}).write_text(repr({_standards_bundle.NO_STAGING_ENV!r} in os.environ))\n"
    )
    parent = {**os.environ, _standards_bundle.NO_STAGING_ENV: "1"}
    assert _deploy._run_child(profile, script, src, parent, dry_run=True) == 0
    assert seen.read_text() == "False"


# --- the real environments: every one the children deploy lists the bundle in its include ---

BOARD = """
[board]
owner = "example"
owner_type = "user"
number = 1
pat_secret = "github_board_pat"
"""
BENCH = """
[bench]
token_concurrency = 2
max_usd = 100
repo = "git@github.com:example-org/factory-bench.git"
repo_key = "bench_repo_key"
"""
LOOP = """
[loop]
enabled = true
repo = "acme/factory"
"""


def include_listing_child(tmp_path: Path, name: str, script: str) -> tuple[str, Path]:
    """`script` with `flyte.deploy` replaced by one that lists each planned environment's resolved include."""
    from tests.test_board import FACTORY_CHILD_STUB

    out = tmp_path / f"{name}.json"
    stub = FACTORY_CHILD_STUB.replace(
        "flyte.deploy = lambda *envs, dry_run: [Deployment(envs)]",
        f"""
from flyte._code_bundle._includes import collect_env_include_files
from flyte._deploy import plan_deploy
includes = {{}}


def deploy(*envs, dry_run):
    for plan in plan_deploy(*envs):
        for env in plan.envs.values():
            includes[env.name] = list(collect_env_include_files([env]))
    return [Deployment(envs)]


flyte.deploy = deploy
atexit.register(lambda: open({str(out)!r}, "w").write(json.dumps(includes)))
""",
    )
    assert stub != FACTORY_CHILD_STUB
    return stub + script, out


def test_every_environment_the_children_deploy_lists_the_staged_bundle(tmp_path):
    from tests.test_deployer import make_profile

    text = make_profile(tmp_path.as_uri()).text + 'webhook_secret = "hook"\nmaintainers = ["owner"]\n'
    text += BOARD + BENCH + LOOP + f'\n[standards]\ndir = "{standards_dir(tmp_path, 0.01)}"\n'
    profile = _profile.parse(text, "work+deployer")
    tree = tmp_path / "copy" / "src"
    shutil.copytree(
        SRC, tree, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", _standards_bundle.BUNDLE_DIR)
    )
    staged = str(_standards_bundle.find_staging_dir(tree) / stage_name(profile.resolve_bundle_digest()))
    slot = profile.slots[0]
    slots_script, slots_out = include_listing_child(tmp_path, "slots", _deploy.SLOTS_CHILD)
    factory_script, factory_out = include_listing_child(tmp_path, "factory", _deploy.FACTORY_CHILD)
    names = ",".join(sorted({slot.env, slot.subagent_env, _deploy.SETUP_ENV}))
    env = _deploy.recipe_env(profile, slot.env, dict(os.environ))
    assert _deploy._run_child(profile, slots_script, tree, env, "p", "d", names, dry_run=True) == 0
    assert _deploy._run_child(profile, factory_script, tree, dict(os.environ), "p", "d", dry_run=True) == 0
    includes = json.loads(slots_out.read_text()) | json.loads(factory_out.read_text())
    assert set(includes) >= {
        slot.env,
        slot.subagent_env,
        _deploy.SETUP_ENV,
        "factory",
        "factory-mcp",
        "factory-deployer",
        "factory-reconcile",
        "factory-webhook",
        "factory-bench",
        "factory-loop",
    }, sorted(includes)
    for name, listed in includes.items():
        beside_the_code = [path for path in listed if _standards_bundle.BUNDLE_DIR in path]
        assert beside_the_code == [staged], (name, listed)


def test_an_unreadable_bundle_is_reported_as_unreadable_not_as_missing(tmp_path, monkeypatch):
    isolate_caches(tmp_path, monkeypatch)
    digest = _standards_bundle.compute_digest(_standards.encode({"engineering.md": "# rules\n"}))
    locked = tmp_path / "locked.bundle"
    locked.write_text("whatever")
    monkeypatch.setattr(_standards_bundle, "_list_candidates", lambda _digest: [locked])
    real_read_text = Path.read_text

    def deny(self, *args, **kwargs):
        if self == locked:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny)
    with pytest.raises(ValueError, match=rf"bundle {digest} not found.*cannot read {locked}.*redeploy"):
        _standards_bundle.read(digest)


# --- `flyte run` with the profile chosen by name or file: this process mints the digest and must ship it ---

RUN_FROM_CHECKOUT = """
import asyncio, json, pathlib, sys
from flyte._code_bundle import build_code_bundle
from flyte._code_bundle._includes import collect_env_include_files
from flyte_agent_factory import _bench_flow, _profile, agent
envs = (agent.env, agent.subagent_env, agent.setup_env, _bench_flow.env)
listed = {e.name: [p for p in collect_env_include_files([e]) if "_standards_bundles" in str(p)] for e in envs}
files = tuple(dict.fromkeys(str(p) for paths in listed.values() for p in paths))
bundle = asyncio.run(build_code_bundle(
    pathlib.Path(sys.argv[1]), dryrun=True, copy_style="loaded_modules", additional_files=files))
json.dump({"listed": {k: [str(p) for p in v] for k, v in listed.items()},
           "texts": {e.name: e.env_vars.get(_profile.TOML_ENV, "") for e in envs},
           "tgz": str(bundle.tgz)}, sys.stdout)
"""


def checkout_with_profile(tmp_path: Path, how: str) -> tuple[Path, dict[str, str], dict[str, str]]:
    """A copy of `src` whose profile is chosen as `how` says; (src, the selecting environment, the files)."""
    tree = tmp_path / "checkout"
    shutil.copytree(
        SRC, tree / "src", ignore=shutil.ignore_patterns("__pycache__", "*.pyc", _standards_bundle.BUNDLE_DIR)
    )
    from tests.test_deployer import make_profile

    text = make_profile(tmp_path.as_uri()).text + 'webhook_secret = "hook"\nmaintainers = ["owner"]\n'
    text += BOARD + BENCH
    original: dict[str, str] = {}
    if how != "no standards":
        directory = standards_dir(tmp_path, 0.4)
        text += f'\n[standards]\ndir = "{directory}"\n'
        original = {p.name: p.read_text() for p in directory.iterdir()}
    (tree / "profiles").mkdir()
    (tree / "profiles" / "mine.toml").write_text(text)
    if how == "default file":
        (tree / "profiles" / ".default").write_text("mine\n")
        return tree / "src", {}, original
    return tree / "src", {_profile.PROFILE_ENV: str(tree / "profiles" / "mine.toml")}, original


@pytest.mark.parametrize("how", ["path", "default file", "no standards"])
def test_a_flyte_run_with_a_profile_chosen_by_name_ships_the_bundle_its_pods_are_told_of(tmp_path, how):
    src, selection, original = checkout_with_profile(tmp_path, how)
    home = tmp_path / "home"
    home.mkdir()
    base = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            _profile.PROFILE_ENV,
            _profile.TOML_ENV,
            _standards_bundle.NO_STAGING_ENV,
            "AGENT_FACTORY_STANDARDS_CACHE",
        )
    }
    run = subprocess.run(
        [sys.executable, "-c", RUN_FROM_CHECKOUT, str(src)],
        env={**base, **selection, "PYTHONPATH": str(src), "HOME": str(home), "XDG_CACHE_HOME": str(home)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    seen = json.loads(run.stdout.strip().splitlines()[-1])
    digests = {_standards_bundle.find_digest_line(t) for t in seen["texts"].values() if t}
    assert len(digests) == 1 and "" not in digests, digests
    (digest,) = digests
    staged = str(_standards_bundle.find_staging_dir(src) / stage_name(digest))
    assert all(paths == [staged] for paths in seen["listed"].values()), seen["listed"]
    pod, empty = tmp_path / "pod", tmp_path / "empty"
    pod.mkdir()
    empty.mkdir()
    extract(seen["tgz"], pod)
    code = (
        "import json, sys\n"
        "from flyte_agent_factory import _profile\n"
        "json.dump(_profile.current().captured_standards(), sys.stdout)\n"
    )
    reader = subprocess.run(
        [sys.executable, "-c", code],
        env={
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(pod),
            "HOME": str(empty),
            "XDG_CACHE_HOME": str(empty),
            "TMPDIR": str(empty),
            _profile.TOML_ENV: seen["texts"]["factory-bench"],
        },
        cwd=pod,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert reader.returncode == 0, reader.stderr[-2000:]
    assert json.loads(reader.stdout) == original


# --- a failed staging is reported, not silent ---


def test_a_cached_bundle_that_cannot_be_staged_is_reported_with_the_digest_and_the_cause(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.delenv(_standards_bundle.NO_STAGING_ENV)
    isolate_caches(tmp_path, monkeypatch)
    encoded = _standards.encode({"engineering.md": "# rules\n"})
    digest = _standards_bundle.compute_digest(encoded)
    cached = tmp_path / "cache" / stage_name(digest)
    cached.parent.mkdir()
    cached.write_text("garbage")
    profile = _profile.parse(f'standards_digest = "{digest}"\n' + WORK.read_text(), _profile.TOML_ENV)
    monkeypatch.setattr(_profile, "current", lambda: profile)
    monkeypatch.setattr(_standards_bundle, "find_staging_dir", lambda _src: tmp_path / "staged")
    assert _standards_bundle.include() == ()
    err = capsys.readouterr().err
    assert err.startswith("[standards]") and digest in err
    assert "does not match it" in err and "fail at session start" in err


def test_a_checkout_that_is_not_writable_is_reported_with_the_digest_and_the_cause(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.delenv(_standards_bundle.NO_STAGING_ENV)
    isolate_caches(tmp_path, monkeypatch)
    profile = _profile.parse(small_profile(tmp_path).deployment_text(), _profile.TOML_ENV)
    blocked = tmp_path / "a-file"
    blocked.write_text("not a directory")
    monkeypatch.setattr(_profile, "current", lambda: profile)
    monkeypatch.setattr(_standards_bundle, "find_staging_dir", lambda _src: blocked / "staged")
    assert _standards_bundle.include() == ()
    err = capsys.readouterr().err
    assert err.startswith("[standards]") and profile.standards_digest in err
    assert str(blocked / "staged") in err and "Not a directory" in err and "redeploy" not in err


# --- contract tests: the limit, the real-limit round trip, the cache fallbacks, a pod that never captures ---


def read_standards_in_fresh_process(pod: Path, empty: Path, profile_text: str) -> dict[str, str]:
    """What a pod with only the extracted code bundle, an empty HOME and cache reads as the standards."""
    code = (
        "import json, sys\n"
        "from flyte_agent_factory import _profile\n"
        "json.dump(_profile.current().captured_standards(), sys.stdout)\n"
    )
    run = subprocess.run(
        [sys.executable, "-c", code],
        env={
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(pod),
            "HOME": str(empty),
            "XDG_CACHE_HOME": str(empty),
            "TMPDIR": str(empty),
            _profile.TOML_ENV: profile_text,
        },
        cwd=pod,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    found: dict[str, str] = json.loads(run.stdout)
    return found


def assert_over_limit_message(message: str, files: dict[str, str]) -> None:
    """The size actually found, the real limit, and what to do about it."""
    assert f"total {len(json.dumps(files)):,} bytes uncompressed" in message
    assert f"over the {_standards.MAX_FILES:,}-byte limit" in message
    assert "remove files from the standards directory or narrow [standards] include" in message
    assert "include and languages" not in message
    assert "All language packs and support files travel together" in message


def test_c7_a_set_over_the_real_limit_is_refused_with_size_limit_and_fix_on_both_paths(tmp_path, monkeypatch):
    engine = tmp_path / "engine"
    engine.mkdir()
    directory = standards_dir(engine, 4.5)
    files = {p.name: p.read_text() for p in directory.iterdir()}
    assert len(json.dumps(files)) > _standards.MAX_FILES
    text = WORK.read_text() + '\n[standards]\ndir = "standards"\n'
    with pytest.raises(_profile.ProfileError) as loaded:
        _profile.shipped(text, "w", engine)
    assert_over_limit_message(str(loaded.value), files)

    # The check is itself a child (it reads the profile in the engine's own code); no deploy child starts.
    started: list[list[str]] = []
    real_popen = subprocess.Popen

    def record_start(argv, *args, **kwargs):
        started.append(argv)
        return real_popen(argv, *args, **kwargs)

    def refuse_to_deploy(*_args, **_kwargs):
        raise AssertionError("a deploy child was started")

    monkeypatch.setattr(subprocess, "Popen", record_start)
    monkeypatch.setattr(subprocess, "run", refuse_to_deploy)
    monkeypatch.setattr(_deploy, "_run_child", refuse_to_deploy)
    with pytest.raises(_deploy.DeployError) as checked:
        _deploy.check_in_tree(SRC, text, "the profile", tree=engine, base_env={})
    assert [argv[3] for argv in started] == ["check"]
    assert_over_limit_message(str(checked.value), files)


def test_c8_a_set_just_under_the_real_limit_reaches_a_pod_byte_for_byte(tmp_path):
    directory = tmp_path / "standards"
    directory.mkdir()
    templates = {n: (TEMPLATE / f"{n}.md").read_text() for n in ("engineering", "security")}
    # Base64 of random bytes does not compress: the bundle is nearly as large as its files.
    each = int(_standards.MAX_FILES * 0.97) // 2 - max(len(t) for t in templates.values()) - 1000
    for name, text in templates.items():
        filler = base64.b64encode(os.urandom(each * 3 // 4)).decode()
        rule = f"\n## FILLER-{name.upper()} SHOULD\nWhy: bulk.\nCheck: none.\nEnforced: judgement\n{filler}\n"
        (directory / f"{name}.md").write_text(text + rule)
    original = {p.name: p.read_text() for p in directory.iterdir()}
    assert 0.95 * _standards.MAX_FILES <= len(json.dumps(original)) <= _standards.MAX_FILES
    profile = profile_for(directory)
    assert profile.captured_standards() == original
    src, staged = stage_tree(tmp_path, profile)
    bundle = asyncio.run(
        build_code_bundle(src, dryrun=True, copy_style="all", additional_files=(str(staged),))
    )
    pod, empty = tmp_path / "pod", tmp_path / "empty"
    pod.mkdir()
    empty.mkdir()
    assert bundle.tgz
    extract(bundle.tgz, pod)
    assert read_standards_in_fresh_process(pod, empty, profile.deployment_text()) == original


def unset_cache_variables(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """No cache variable is set, and the temp directory is a scratch one; return it."""
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.delenv("AGENT_FACTORY_STANDARDS_CACHE", raising=False)
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(scratch))
    return scratch


def test_c18_a_home_under_a_regular_file_saves_and_reads_through_the_temp_directory(tmp_path, monkeypatch):
    scratch = unset_cache_variables(monkeypatch, tmp_path)
    blocked = tmp_path / "a-file"
    blocked.write_text("not a directory")
    monkeypatch.setenv("HOME", str(blocked / "home"))
    encoded = _standards.encode({"engineering.md": "# rules\n"})
    digest = _standards_bundle.save(encoded)
    assert (
        scratch / f"flyte-agent-factory-standards-{os.getuid()}" / stage_name(digest)
    ).read_text() == encoded
    assert _standards_bundle.read(digest) == encoded


def test_c18_a_home_that_cannot_be_expanded_saves_and_reads_through_the_temp_directory(tmp_path, monkeypatch):
    scratch = unset_cache_variables(monkeypatch, tmp_path)

    def fail_to_find_home() -> Path:
        raise RuntimeError("no home")

    monkeypatch.setattr(Path, "home", fail_to_find_home)
    encoded = _standards.encode({"engineering.md": "# rules\n"})
    digest = _standards_bundle.save(encoded)
    assert (
        scratch / f"flyte-agent-factory-standards-{os.getuid()}" / stage_name(digest)
    ).read_text() == encoded
    assert _standards_bundle.read(digest) == encoded


def test_c21_a_pod_that_has_no_bundle_neither_captures_nor_encodes(tmp_path, monkeypatch):
    monkeypatch.delenv(_standards_bundle.NO_STAGING_ENV)
    monkeypatch.setenv("AGENT_FACTORY_STANDARDS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))

    def refuse(*_args, **_kwargs):
        raise AssertionError("a pod must not capture or encode")

    monkeypatch.setattr(_standards, "capture", refuse)
    monkeypatch.setattr(_standards, "encode", refuse)
    digest = "sha256:" + "1" * 64
    text = f'standards_digest = "{digest}"\n' + WORK.read_text()
    profile = _profile.parse(text, _profile.TOML_ENV)
    monkeypatch.setattr(_profile, "current", lambda: profile)
    assert profile.deployment_text() == text
    assert _standards_bundle.include() == ()


def test_temp_cache_is_private_and_per_user(tmp_path, monkeypatch):
    scratch = unset_cache_variables(monkeypatch, tmp_path)
    monkeypatch.setattr(Path, "home", lambda: (_ for _ in ()).throw(RuntimeError("no home")))
    encoded = _standards.encode({"engineering.md": "# rules\n"})
    digest = _standards_bundle.save(encoded)
    directory = scratch / f"flyte-agent-factory-standards-{os.getuid()}"
    assert directory.stat().st_uid == os.getuid()
    assert directory.stat().st_mode & 0o7777 == 0o700
    assert (directory / stage_name(digest)).read_text() == encoded
    assert _standards_bundle.read(digest) == encoded


@pytest.mark.parametrize("unsafe", ["mode", "symlink"])
def test_temp_cache_rejects_unsafe_directory(tmp_path, monkeypatch, unsafe):
    scratch = unset_cache_variables(monkeypatch, tmp_path)
    monkeypatch.setattr(Path, "home", lambda: (_ for _ in ()).throw(RuntimeError("no home")))
    directory = scratch / f"flyte-agent-factory-standards-{os.getuid()}"
    if unsafe == "symlink":
        other = tmp_path / "other"
        other.mkdir(mode=0o700)
        directory.symlink_to(other, target_is_directory=True)
    else:
        directory.mkdir(mode=0o755)
        directory.chmod(0o755)
    with pytest.raises(ValueError, match=r"\[standards\]"):
        _standards_bundle.save("bundle")
    with pytest.raises(ValueError, match=r"\[standards\]"):
        _standards_bundle.read(_standards_bundle.compute_digest("bundle"))


def test_run_child_wraps_staging_read_failure(tmp_path, monkeypatch):
    src = new_tree(tmp_path)
    digest = "sha256:" + "1" * 64
    profile = _profile.parse(f'standards_digest = "{digest}"\n' + WORK.read_text(), _profile.TOML_ENV)
    monkeypatch.setattr(
        _standards_bundle, "read", lambda _: (_ for _ in ()).throw(ValueError("[standards] missing"))
    )
    with pytest.raises(_deploy.DeployError, match=r"\[standards\] missing"):
        _deploy._run_child(profile, "pass", src, dict(os.environ), dry_run=True)


def test_temp_cache_rejects_wrong_owner(tmp_path, monkeypatch):
    directory = tmp_path / "cache"
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(_standards_bundle, "_temp_cache_dir", lambda: directory)
    monkeypatch.setattr(os, "getuid", lambda: directory.stat().st_uid + 1)
    with pytest.raises(ValueError, match=r"\[standards\].*owned"):
        _standards_bundle._verify_temp_cache(directory)


def test_over_limit_names_largest_files_and_explains_support_files(monkeypatch):
    monkeypatch.setattr(_standards, "MAX_FILES", 100)
    files = {"checks/large.mjs": "x" * 120, "checks/small.mjs": "y" * 50}
    with pytest.raises(ValueError) as error:
        _standards.encode(files)
    message = str(error.value)
    assert "checks/large.mjs" in message
    assert "checks/small.mjs" in message
    assert message.index("checks/large.mjs") < message.index("checks/small.mjs")
    assert "support files" in message


def test_template_checks_reach_pod_with_work_profile(tmp_path):
    profile = profile_for(TEMPLATE)
    original = _standards.capture(profile.standards, profile.source_dir)
    assert len(original["checks/ux_render.mjs"]) > 40_000
    src, staged = stage_tree(tmp_path, profile)
    bundle = asyncio.run(
        build_code_bundle(src, dryrun=True, copy_style="all", additional_files=(str(staged),))
    )
    pod, empty = tmp_path / "pod", tmp_path / "empty"
    pod.mkdir()
    empty.mkdir()
    assert bundle.tgz
    extract(bundle.tgz, pod)
    assert read_standards_in_fresh_process(pod, empty, profile.deployment_text()) == original


def test_personal_workspace_without_selection_transports_large_standards(tmp_path):
    tree = tmp_path / "workspace"
    shutil.copytree(TEMPLATE, tree / "standards")
    script = tree / "standards/checks/ux_render.mjs"
    # A deterministic comment models the poorly compressible source in a real checks-heavy workspace.
    filler = base64.b64encode(random.Random(42).randbytes(15_000)).decode()
    script.write_text(script.read_text() + f"\n/* {filler} */\n")
    path = tree / "profiles/personal.toml"
    path.parent.mkdir()
    path.write_text(WORK.read_text())
    assert "[standards]" not in path.read_text()

    profile = _profile._load_shipped(path, tree, workspace=True)
    original = _standards.capture(profile.standards, profile.source_dir, root=tree)
    assert 190_000 < len(json.dumps(original).encode()) < 250_000
    assert len(base64.b64decode(_standards.encode(original))) > 48 * 1024
    assert len(original["checks/ux_render.mjs"]) > 48_000
    for name, content in original.items():
        assert content == (tree / "standards" / name).read_text()
    assert {
        name for name in _standards._read_standards(tree / "standards") if name.startswith("checks/")
    } <= original.keys()
    assert profile.captured_standards() == original
    src, staged = stage_tree(tmp_path, profile)
    bundle = asyncio.run(
        build_code_bundle(src, dryrun=True, copy_style="all", additional_files=(str(staged),))
    )
    pod, empty = tmp_path / "pod", tmp_path / "empty"
    pod.mkdir()
    empty.mkdir()
    assert bundle.tgz
    extract(bundle.tgz, pod)
    assert read_standards_in_fresh_process(pod, empty, profile.deployment_text()) == original
