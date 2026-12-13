"""Lease an account while its opaque credential is in a private temporary home.

Never reset or reassign a lease while its holder may run. The secret store has no
atomic fencing, so even a fresh ownership check cannot prevent a concurrent reset.
Ambiguous failures require operator recovery after the holder has stopped.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from . import _account_lease, _bridge
from ._state_store import Store

_TOKEN = "antigravity-oauth-token"
# Alternate modes keep the Secret's value under a name the CLI never reads as a login.
_FACTORY_CREDENTIAL = "factory-credential"
_SETTINGS = "settings.json"
_API_KEY_SETTINGS = b'{"modelProvider": "gemini"}\n'


def _mode() -> str:
    from . import _session_config

    return _session_config.gemini_auth()[0]


def _credential_name(mode: str) -> str:
    return _TOKEN if mode == "subscription" else _FACTORY_CREDENTIAL


# Tokens and keys are far longer; shorter leaves are words agy itself uses ("subscription").
_SECRET_MIN_CHARS = 20
_MAX_TOKEN_BYTES = 1024 * 1024
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def process_env(env: dict[str, str], home: Path, *, grants: dict[str, str] | None = None) -> dict[str, str]:
    """Build the CLI environment without inheriting unknown pod secrets."""
    from . import _session_config, _session_setup

    names = (
        "AGENT_FACTORY_WORKSPACE",
        "AGENT_FACTORY_BRIDGE_DIR",
        "FLYTE_INTERNAL_IMAGE",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "GIT_TERMINAL_PROMPT",
        "LANG",
        "LC_ALL",
        "TERM",
        "DO_NOT_TRACK",
    )
    result = {name: env[name] for name in names if name in env}
    # Credential filtering alone does not prevent grants from redirecting the CLI's traffic.
    if grants:
        result.update(_session_setup._session_env(grants))
    for name in tuple(result):
        upper = name.upper()
        if (
            upper.startswith(
                ("GOOGLE_", "GEMINI_", "AGY_", "PYTHON", "LD_", "DYLD_", "XDG_", "DBUS_", "GNOME_KEYRING_")
            )
            or "PROXY" in upper
            or upper.endswith(("_BASE_URL", "_ENDPOINT", "_MODEL_URL"))
            or upper
            in {
                "PATH",
                "SSL_CERT_FILE",
                "SSL_CERT_DIR",
                "REQUESTS_CA_BUNDLE",
                "CURL_CA_BUNDLE",
                "NODE_EXTRA_CA_CERTS",
                "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
                "CLOUDSDK_CONFIG",
                "SSH_AUTH_SOCK",
                "SSH_AGENT_PID",
                "NODE_OPTIONS",
                "NODE_PATH",
                "BASH_ENV",
                "ENV",
                "GCONV_PATH",
                "GLIBC_TUNABLES",
            }
        ):
            result.pop(name, None)
    # BIN_DIR holds the ask-human / flyte-note wrappers the CLI's tools call, so it stays, but last: it is
    # user-writable and must never shadow a system binary.
    result["PATH"] = f"/usr/local/bin:/usr/bin:/bin:{_session_config.BIN_DIR}"
    result["HOME"] = str(home)
    # The pinned CLI otherwise prefers a system keyring over the staged token file.
    result["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    # Only the explicitly deployed route is armed; every other ambient route (any GOOGLE_*, GEMINI_*, AGY_*
    # variable, including ones arriving through grants) was stripped above.
    mode, project, location = _session_config.gemini_auth()
    if mode == "api_key":
        # Paired with the staged `modelProvider: gemini`; the CLI ignores the variable without it.
        result["GEMINI_API_KEY"] = _api_key(_read_token(home, mode))
    elif mode == "adc":
        # Application Default Credentials come from the pod's workload identity, never from a file we mount.
        result["AGY_ADC_AUTH"] = "true"
        result["GOOGLE_CLOUD_QUOTA_PROJECT"] = project
        result["GOOGLE_CLOUD_LOCATION"] = location
    return result


def read_secrets(env: dict[str, str]) -> list[str]:
    """Return the login values this process was started with, for scrubbing text the CLI wrote.

    Best effort: the staged token is unreadable once the home is gone, and then there is nothing to scrub.
    """
    found = [env["GEMINI_API_KEY"]] if env.get("GEMINI_API_KEY") else []
    try:
        token = _read_token(Path(env["HOME"])).decode(errors="replace").strip()
    except (KeyError, OSError, ValueError):
        return found
    found.append(token)
    try:
        parsed = json.loads(token)
    except ValueError:
        return found
    # A subscription login is a JSON document; the CLI quotes one field of it, not the whole.
    found += find_secret_values(parsed)
    return found


def find_secret_values(login: object) -> list[str]:
    """Return every string of `_SECRET_MIN_CHARS` or more in a parsed login, at any depth."""
    if isinstance(login, str):
        return [login] if len(login) >= _SECRET_MIN_CHARS else []
    if isinstance(login, dict):
        login = list(login.values())
    if isinstance(login, list):
        return [value for item in login for value in find_secret_values(item)]
    return []


class LoginValues:
    """The values of one staged login that text from `agy` may quote."""

    def __init__(self, env: dict[str, str]) -> None:
        self._env = env
        self._seen: set[str] = set()

    def remember(self) -> None:
        """Add the login as it is now; `agy` rewrites the file on refresh, so the old values stay."""
        self._seen.update(read_secrets(self._env))

    def scrub(self, text: str) -> str:
        """Mask every remembered value, longest first so a whole document goes before its parts."""
        return _bridge.redact_tokens(_bridge.redact(text, *sorted(self._seen, key=len, reverse=True)))


def _open_dir(path: str | Path, *, parent: int | None = None) -> int:
    return os.open(path, _DIR_FLAGS, dir_fd=parent)


def _token_dir(stack: ExitStack, home: Path) -> int:
    fd = _open_dir(home)
    stack.callback(os.close, fd)
    _check_private_dir(fd)
    for name in (".gemini", "antigravity-cli"):
        fd = _open_dir(name, parent=fd)
        stack.callback(os.close, fd)
        _check_private_dir(fd)
    return fd


def _check_private_dir(fd: int) -> None:
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise OSError("credential directory is not private")


class Credentials:
    """A leased temporary home; callers must confirm their process has stopped before closing."""

    def __init__(self, store: Store, account: str, holder: str, home: Path):
        self._store = store
        self._account = account
        self._holder = holder
        self.home = home
        self._cleaned = False
        self._persisted = False
        self._write_uncertain = False
        self._closed = False

    def close(self, stopped: Callable[[], bool], write_secret: Callable[[bytes], None]) -> None:
        """Persist the current token and release the lease only after confirmed termination and cleanup."""
        if self._closed:
            return
        if stopped() is not True:
            raise RuntimeError("process termination was not confirmed")
        if self._write_uncertain:
            raise RuntimeError("credential write outcome is unknown; operator recovery required")
        if not self._persisted:
            # This check detects a previous reassignment; it cannot fence a concurrent one.
            body = self._store.read(_account_lease._key(self._account), fresh=True)
            if _account_lease._read_holder(body) != self._holder:
                raise RuntimeError("account lease is no longer held")
            secret = _read_token(self.home)
            self._write_uncertain = True
            write_secret(secret)
            self._persisted = True
            self._write_uncertain = False
        if not self._cleaned:
            if self.home.exists():
                shutil.rmtree(self.home)
            self._cleaned = True
        if not _account_lease.release(self._store, self._account, self._holder):
            raise RuntimeError("account lease was not released")
        self._closed = True


def acquire(store: Store, account: str, read_secret: Callable[[], bytes]) -> Credentials | None:
    """Acquire the lease before reading the secret; any failure leaves the lease held."""
    holder = _account_lease.acquire(store, account)
    if holder is None:
        return None
    return Credentials(store, account, holder, _stage_token(read_secret()))


def _read_token(home: Path, mode: str | None = None) -> bytes:
    """Read the staged Secret value back: the refreshed login, or the unchanged key or lease placeholder."""
    name = _credential_name(mode or _mode())
    with ExitStack() as stack:
        directory = _token_dir(stack, home)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as token:
            info = os.fstat(token.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                raise OSError("credential file is not private")
            if info.st_mode & 0o077:
                # The CLI refreshes the token by writing a new file and renaming it over the old one,
                # with whatever mode it chose. The home is 0700 and owned by us, and the descriptor is of
                # a regular file we own (O_NOFOLLOW), so tightening it here exposes nothing; refusing
                # would lose the refreshed login and leave the lease unreleasable.
                os.fchmod(token.fileno(), 0o600)
            secret = token.read(_MAX_TOKEN_BYTES + 1)
            if not secret:
                raise ValueError("credential is empty")
            if len(secret) > _MAX_TOKEN_BYTES:
                raise ValueError("credential exceeds size limit")
            return secret


def _stage_token(secret: bytes, mode: str | None = None) -> Path:
    """Put the Secret's value in a private home laid out for the deployed authentication route."""
    mode = mode or _mode()
    if mode == "api_key" and not secret.strip():
        raise ValueError("credential is empty")
    if not secret:
        raise ValueError("credential is empty")
    if len(secret) > _MAX_TOKEN_BYTES:
        raise ValueError("credential exceeds size limit")
    # The workspace is checkpointed; credentials must stay outside it even when TMPDIR points there.
    home = Path(tempfile.mkdtemp(prefix="gemini-home-", dir="/tmp"))
    staged = False
    try:
        os.chmod(home, 0o700)
        with ExitStack() as stack:
            fd = _open_dir(home)
            stack.callback(os.close, fd)
            for name in (".gemini", "antigravity-cli"):
                os.mkdir(name, 0o700, dir_fd=fd)
                fd = _open_dir(name, parent=fd)
                stack.callback(os.close, fd)
                os.fchmod(fd, 0o700)
            _write_private(fd, _credential_name(mode), secret)
            if mode == "api_key":
                _write_private(fd, _SETTINGS, _API_KEY_SETTINGS)
        staged = True
    finally:
        if not staged:
            shutil.rmtree(home)
    return home


def _write_private(directory: int, name: str, body: bytes) -> None:
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as file:
        os.fchmod(file.fileno(), 0o600)
        file.write(body)


def _api_key(value: bytes) -> str:
    """Return the key as one printable ASCII token; the error never quotes it."""
    key = value.strip()
    if not key or len(key) > 512 or not all(0x21 <= byte <= 0x7E for byte in key):
        raise ValueError("Gemini API key in the credential Secret is malformed")
    return key.decode("ascii")
