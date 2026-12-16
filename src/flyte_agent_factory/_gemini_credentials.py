"""Lease an account while its opaque credential is in a private temporary home.

The lease lives in the state store and expires unless a heartbeat renews it (`_account_lease`); a holder
that stopped renewing is taken over, and its generation no longer matches, so it cannot write back.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from . import _account_lease, _bridge, _timeline
from ._errors import REMOTE_ERRORS
from ._state_store import Store

log = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 60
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

    def __init__(
        self,
        store: Store,
        account: str,
        lease: _account_lease.GeminiLease,
        home: Path,
        staged: bytes,
        secret_name: str = "",
    ):
        self._store = store
        self._account = account
        self._lease = lease
        self.home = home
        self._staged = staged
        # Only for the log row of a refresh that could not be stored; the login itself is never logged.
        self._secret_name = secret_name
        self._cleaned = False
        self._persisted = False
        self._closed = False
        self._beat_stop = threading.Event()
        self._beat_thread: threading.Thread | None = None
        # Set when the lease is found taken over: this holder is fenced and must stop.
        self.lease_lost = threading.Event()
        self._last_renewal = time.monotonic()

    def start_heartbeat(self, interval: float = HEARTBEAT_SECONDS) -> None:
        """Renew the lease expiry until close; a renewal that finds the lease gone sets `lease_lost`."""
        self._beat_thread = threading.Thread(target=self._beat, args=(interval,), daemon=True)
        self._beat_thread.start()

    def _beat(self, interval: float) -> None:
        while not self._beat_stop.wait(interval):
            started = time.monotonic()
            try:
                renewed = _account_lease.renew_gemini(self._store, self._account, self._lease, time.time())
            # A store failure is not a verdict: keep trying, and `lease_unconfirmed` trips before expiry.
            except (*REMOTE_ERRORS, _account_lease.LeaseError) as exc:
                log.warning("Gemini lease renewal failed (%s); retrying", type(exc).__name__)
                continue
            if not renewed:
                log.warning("Gemini lease was taken over; holder must stop")
                self.lease_lost.set()
                return
            self._last_renewal = started

    def lease_unconfirmed(self) -> bool:
        # Leave a full heartbeat interval for stopping before the expiry.
        return self.lease_lost.is_set() or time.monotonic() - self._last_renewal >= (
            _account_lease.GEMINI_TTL_SECONDS - HEARTBEAT_SECONDS
        )

    def _stop_heartbeat(self) -> None:
        self._beat_stop.set()
        if self._beat_thread is not None:
            self._beat_thread.join()

    def close(self, stopped: Callable[[], bool], write_secret: Callable[[bytes], None]) -> None:
        """Store a refreshed login while the lease is ours, clean up, and release, once the process is gone.

        A failed or fenced write-back is logged and not retried: the next process starts from the stored
        login, and the CLI refreshes the access token again. Reading or cleaning the home still fails the
        close and keeps the lease, since then a credential may be left on disk.
        """
        if self._closed:
            return
        if stopped() is not True:
            raise RuntimeError("process termination was not confirmed")
        self._stop_heartbeat()
        if not self._persisted:
            refreshed = _read_token(self.home)
            # Whatever happens next, this login is not tried again by a retried close.
            self._persisted = True
            if refreshed != self._staged:
                self._write_back(refreshed, write_secret)
        if not self._cleaned:
            if self.home.exists():
                shutil.rmtree(self.home)
            self._cleaned = True
        _account_lease.release_gemini(self._store, self._account, self._lease)
        self._closed = True

    def _write_back(self, refreshed: bytes, write_secret: Callable[[bytes], None]) -> None:
        where = f"secret {self._secret_name!r}" if self._secret_name else "the login secret"
        try:
            # The fence: a holder whose lease expired and was taken over must not overwrite the login the
            # new holder may have refreshed.
            if not _account_lease.holds_gemini(self._store, self._account, self._lease, time.time()):
                raise _account_lease.LeaseError("the account lease is no longer ours")
            write_secret(refreshed)
        # The session is over; only the refresh is lost.
        except (*REMOTE_ERRORS, _account_lease.LeaseError) as exc:
            _timeline._log_line(
                f"[gemini] refreshed login not stored in {where}: {type(exc).__name__}: {exc}; the next "
                "start uses the stored login (run factory-setup.gemini_bootstrap_login if Google rejects it)",
                err=True,
            )


def acquire(
    store: Store, account: str, read_secret: Callable[[], bytes], *, secret_name: str = ""
) -> Credentials | None:
    """Acquire the lease before reading the secret; None while a live holder has it.

    A failure reading the secret or staging it gives the lease back: nothing was started under it.
    """
    lease = _account_lease.acquire_gemini(store, account, time.time())
    if lease is None:
        return None
    try:
        secret = read_secret()
        credentials = Credentials(store, account, lease, _stage_token(secret), secret, secret_name)
    except BaseException:
        _account_lease.release_gemini(store, account, lease)
        raise
    credentials.start_heartbeat()
    return credentials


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
