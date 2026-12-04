"""The standards bundle as a file: how it reaches a pod without riding in an environment variable.

A workspace's standards can be several hundred KB. The profile text travels in one environment string, which
Linux caps at 128 KiB, so the profile carries only `standards_digest = "sha256:<hex>"`. The encoded bundle
(`_standards.encode`) is a file named by that digest:

- at deploy it is staged under the tree's `src/flyte_agent_factory/_standards_bundles/` and added to the
  environments' `include`, so Flyte ships it in the code bundle beside the code;
- every process that captures standards also saves it in a digest-addressed cache under the user's cache
  directory (parsing a profile writes nothing), which is how the deploy subprocesses on the same machine (and
  `ops/deploy_as_key.py`) find it without any code bundle.

Reading verifies the sha256, so a stale or truncated file is an error, never a silent "no standards".
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from . import _standards

if TYPE_CHECKING:
    from flyte import Environment

    from ._profile import Profile

PREFIX = "sha256:"
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
#: The package directory the pod finds a bundle in: the code bundle unpacks `src/` as its root.
BUNDLE_DIR = "_standards_bundles"
_DIGEST_LINE = re.compile(r'standards_digest = "([^"\n]*)"\n')
_SUFFIX = ".bundle"
_CACHE_NAME = "flyte-agent-factory-standards"
#: Set where the process builds no code bundle (the deploy check's import scripts, the test suite): `include`
#: then stages nothing. Without it, importing the code writes the bundle into the checkout for nothing.
#: A deploy child builds the bundle, so `_deploy._run_child` removes it from the child's environment.
NO_STAGING_ENV = "AGENT_FACTORY_STANDARDS_NO_STAGING"


def compute_digest(encoded: str) -> str:
    return PREFIX + hashlib.sha256(encoded.encode()).hexdigest()


def check_shape(digest: str) -> None:
    """Raise ValueError unless `digest` is `sha256:` and 64 lowercase hex digits. Reads no file."""
    if not _DIGEST.fullmatch(digest):
        raise ValueError(f"[standards] standards_digest must be sha256:<64 hex digits>, got {digest[:80]!r}")


def _build_file_name(digest: str) -> str:
    return digest.removeprefix(PREFIX) + _SUFFIX


def parse_digest_fields(data: Mapping[str, object]) -> tuple[str, str]:
    """Return (digest, legacy payload) of a parsed profile's top-level keys; ValueError if they are unusable.

    Only the digest's shape is checked: profiles are parsed in processes that never read standards (the
    browser app). A legacy `standards_payload` is a previous release's text (its deployer hands it to this
    tree's children): the same bundle, so its digest is what is deployed; it stays in memory, unsaved.
    """
    digest, payload = data.get("standards_digest", ""), data.get("standards_payload", "")
    if not isinstance(digest, str) or not isinstance(payload, str):
        raise ValueError("[standards] standards_digest and standards_payload must be strings")
    if digest and payload:
        raise ValueError("[standards] a profile carries standards_digest or standards_payload, not both")
    if digest:
        check_shape(digest)
    elif payload:
        _standards.decode(payload)
        digest = compute_digest(payload)
    return digest, payload


def find_staging_dir(src: Path) -> Path:
    return src / "flyte_agent_factory" / BUNDLE_DIR


def _list_cache_dirs() -> list[Path]:
    """Where the deploying machine keeps bundles: under the cache directory, else the temp directory.

    Never a fixed system path: containers run as an unprivileged user (DESIGN.md).
    `AGENT_FACTORY_STANDARDS_CACHE`, when set, comes first (tests point it at a scratch directory).
    """
    dirs = [Path(v) for v in [os.environ.get("AGENT_FACTORY_STANDARDS_CACHE")] if v]
    try:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        dirs.append(base / _CACHE_NAME)
    except RuntimeError:  # no HOME to expand
        pass
    dirs.append(_temp_cache_dir())
    return dirs


def _temp_cache_dir() -> Path:
    return Path(tempfile.gettempdir()) / f"{_CACHE_NAME}-{os.getuid()}"


def _verify_temp_cache(directory: Path, *, create: bool = False) -> None:
    if directory != _temp_cache_dir():
        return
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError(
            f"[standards] temporary cache {directory} must be owned by the current user and mode 0700"
        )


def _verify_file(path: Path, digest: str) -> bool:
    """Return whether `path` holds exactly the bundle `digest` names; False if it cannot be read."""
    try:
        return compute_digest(path.read_text()) == digest
    except (OSError, UnicodeDecodeError):
        return False


def _write_bundle_file(target: Path, encoded: str) -> None:
    """Write `encoded` at `target` whole or not at all: beside it, then renamed; no temp file is left."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=target.parent, suffix=".tmp", delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(encoded)
            handle.flush()
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)


def save(encoded: str) -> str:
    """Write `encoded` to the local cache, and return its digest."""
    digest = compute_digest(encoded)
    last: OSError | None = None
    for directory in _list_cache_dirs():
        target = directory / _build_file_name(digest)
        try:
            _verify_temp_cache(directory, create=True)
            if not _verify_file(target, digest):
                _write_bundle_file(target, encoded)
            return digest
        except OSError as exc:
            last = exc
    raise ValueError(f"[standards] cannot save the bundle for deployment: {last}")


def _list_candidates(digest: str) -> list[Path]:
    # The package directory of the imported code first: in a pod that is where the code bundle put it.
    here = Path(__file__).resolve().parent / BUNDLE_DIR
    return [here / _build_file_name(digest), *(d / _build_file_name(digest) for d in _list_cache_dirs())]


def read(digest: str) -> str:
    """Return the encoded bundle `digest` names, verified; ValueError if it is missing or does not match."""
    check_shape(digest)
    mismatched, unreadable = [], []
    for path in _list_candidates(digest):
        _verify_temp_cache(path.parent)
        try:
            encoded = path.read_text()
        except PermissionError:
            unreadable.append(str(path))
            continue
        except OSError:
            continue
        if compute_digest(encoded) == digest:
            return encoded
        mismatched.append(str(path))
    where = f"; {', '.join(mismatched)} does not match it" if mismatched else ""
    if unreadable:
        where += f"; cannot read {', '.join(unreadable)} (permission denied)"
    raise ValueError(
        f"[standards] bundle {digest} not found next to the code or in the local cache{where}; "
        "redeploy so the code bundle carries it (an environment must list it in `include`)"
    )


def find_digest_line(text: str) -> str:
    """Return the digest on the first line of profile `text`, or "" when it has none (a legacy payload)."""
    found = _DIGEST_LINE.match(text)
    return found[1] if found else ""


def share(text: str) -> None:
    """Save the bundle that profile `text` names in the local cache, for the engine tree's child processes.

    The text may come from a pod whose bundle is a file beside its code; the child runs another tree's code,
    which has no such file. No digest line, or a legacy payload, needs nothing.
    """
    digest = find_digest_line(text)
    if digest:
        save(read(digest))


#: What a pre-digest engine accepted: `standards_payload` was capped at 96,000 characters (one environment
#: string is capped at 128 KiB) and its bundle at 512,000 bytes uncompressed.
LEGACY_MAX_PAYLOAD = 96_000
LEGACY_MAX_FILES = 512_000


def convert_text_for_tree(text: str, src: Path) -> str:
    """Return profile `text` as the engine tree at `src` can read it.

    A tree with this module reads the digest line. An older one has neither the module nor a `parse` that
    accepts `standards_digest`, so it gets the legacy `standards_payload = "..."` line, as it always read it.
    ValueError if the bundle is missing, or too large for that older engine.
    """
    found = _DIGEST_LINE.match(text)
    if not found or (src / "flyte_agent_factory" / Path(__file__).name).is_file():
        return text
    encoded = read(found[1])
    raw = len(json.dumps(_standards.decode(encoded)).encode())
    if len(encoded) > LEGACY_MAX_PAYLOAD or raw > LEGACY_MAX_FILES:
        raise ValueError(
            f"[standards] the older engine at {src} carries standards in the environment and cannot take a "
            f"set this large ({len(encoded):,} characters encoded, {raw:,} bytes; its limits are "
            f"{LEGACY_MAX_PAYLOAD:,} and {LEGACY_MAX_FILES:,}); deploy a newer engine, or narrow the "
            "standards"
        )
    return f'standards_payload = "{encoded}"\n' + text[found.end() :]


def select_carried_payload(digest: str, payload: str) -> str:
    """Return a profile's in-memory legacy `payload` if it is the bundle `digest` names, else ""."""
    return payload if payload and compute_digest(payload) == digest else ""


def resolve_digest(profile: Profile) -> str:
    """Return the digest of the bundle `profile` deploys, saved in the local cache; captured if need be."""
    if select_carried_payload(profile.standards_digest, profile.standards_payload):
        return save(profile.standards_payload)
    if profile.standards_digest:
        return profile.standards_digest
    files = _standards.capture(profile.standards, profile.source_dir, root=profile.source_root)
    return save(_standards.encode(files))


def load(digest: str, payload: str = "") -> dict[str, str]:
    """Return the files of bundle `digest`: from a legacy `payload` when it is that bundle, else its file."""
    return _standards.decode(select_carried_payload(digest, payload) or read(digest))


def include(*, strict: bool = False) -> tuple[str, ...]:
    """Return the bundle of this process's profile as `Environment.include` entries; none if there is none.

    The bundle is the staged file (a deploy child's), or else it is staged from the local cache, which is how
    a `flyte run` from a checkout gets it: no deploy child runs there. A profile read from a file is captured
    here, as `pod_env` does, which also saves it to the cache; one without standards stages the empty bundle.
    With neither it is (), and never an error at import: pods import the code too.
    `strict` (deploy children) raises ValueError instead when the profile names a digest and no file can be
    included. When `NO_STAGING_ENV` is set it is () either way. A non-strict staging that fails prints a
    warning to stderr and returns ().

    An absolute path: Flyte anchors a relative one at the file that declares the environment, which it cannot
    always find. A single named file is not filtered by .gitignore, so the ignored staging directory is safe.
    """
    from . import _profile  # imported here: `_profile` imports this module

    if os.environ.get(NO_STAGING_ENV):
        return ()
    profile = _profile.current()
    if profile is None:
        return ()
    digest = profile.resolve_bundle_digest()

    # A pod imports the code too, and builds no code bundle: unless the local cache holds the bundle (a
    # machine that deploys or runs flows) there is nothing to stage, and the staged file is not touched.
    def cached(directory: Path) -> bool:
        _verify_temp_cache(directory)
        return (directory / _build_file_name(digest)).is_file()

    if not strict and not any(cached(d) for d in _list_cache_dirs()):
        return ()
    path = find_staging_dir(Path(__file__).resolve().parents[1]) / _build_file_name(digest)
    try:
        if not _verify_file(path, digest):
            _write_bundle_file(path, read(digest))
    except (OSError, ValueError) as exc:
        if strict:
            raise ValueError(
                f"[standards] cannot include the bundle {digest} in the deployment: {exc}"
            ) from exc
        print(
            f"[standards] cannot stage the bundle {digest} at {path}: {exc}; runs started from this process "
            "will fail at session start until the local cause (a damaged cache file, or a checkout that is "
            "not writable) is fixed",
            file=sys.stderr,
        )
        return ()
    return (str(path),)


def add_to_environments(*envs: Environment, strict: bool = False) -> None:
    """Add the bundle to each of `envs` and the environments they depend on (`include`)."""
    paths = include(strict=strict)
    seen: set[int] = set()

    def visit(env: Environment) -> None:
        if id(env) in seen:
            return
        seen.add(id(env))
        for dependency in env.depends_on:
            visit(dependency)
        if paths:
            env.include = (*dict.fromkeys((*env.include, *paths)),)
            if env._declaring_file is None:
                # Flyte requires one for any `include`; absolute entries do not depend on it.
                env._declaring_file = paths[0]

    for env in envs:
        visit(env)


@contextlib.contextmanager
def stage_bundles(src: Path, digests: Iterable[str]) -> Iterator[None]:
    """Stage the bundles `digests` name under `src` for a deploy; remove them afterwards, whatever happens."""
    directory = find_staging_dir(src)
    written: list[Path] = []
    try:
        for digest in dict.fromkeys(d for d in digests if d):
            target = directory / _build_file_name(digest)
            written.append(target)
            _write_bundle_file(target, read(digest))
        yield
    finally:
        for path in written:
            path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):  # not empty, or never made
            directory.rmdir()
