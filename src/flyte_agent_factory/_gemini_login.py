"""Sign Gemini in inside the setup task and store its private login in a slot secret."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import os
import pty
import re
import select
import shutil
import signal
import struct
import tempfile
import termios
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from flyte_agent_factory import (
    _account_safety,
    _gemini_credentials,
    _gemini_secret,
    _session_config,
    _state_store,
    _timeline,
)
from flyte_agent_factory._conditions import open_condition

log = logging.getLogger(__name__)


class _LoginError(RuntimeError):
    pass


AGY = "/opt/antigravity/agy"
# CSI sequences, and OSC sequences ended by BEL or ST: agy prints its sign-in link as an OSC 8 hyperlink,
# whose target is a second copy of the URL right before the visible one.
_ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?<=>]*[ -/]*[@-~]")
_CODE = re.compile(r"[A-Za-z0-9/_.-]{10,1024}\Z")


def login_secret(secret_name: str) -> str:
    if not secret_name:
        profile = _session_config._PROFILE
        logins = [slot.gemini_login for slot in profile.slots if slot.gemini_login] if profile else []
        if len(logins) != 1:
            raise ValueError("pass secret_name: the profile must name exactly one slot gemini_login")
        secret_name = logins[0]
    if not secret_name.startswith("gemini_login"):
        raise ValueError("secret_name must start with gemini_login")
    return secret_name


def sign_in_url(output: str) -> str:
    clean = _ANSI.sub("", output)
    match = re.search(
        r"https://accounts\.google\.com/[^\s\x00-\x1f\x7f]+(?:\r?\n(?![^\r\n]*[ \t])[^\s\x00-\x1f\x7f]+)*",
        clean,
    )
    if not match:
        return ""
    url = re.sub(r"\r?\n", "", match.group())
    try:
        parsed = urlsplit(url)
        redirect = parse_qs(parsed.query).get("redirect_uri", [])
        if parsed.hostname == "accounts.google.com" and redirect == [
            "https://antigravity.google/oauth-callback"
        ]:
            return url
    except ValueError:
        pass
    return ""


def valid_answer(text: str) -> bool:
    if _CODE.fullmatch(text):
        return True
    if len(text) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in text):
        return False
    try:
        parsed = urlsplit(text)
        return (
            parsed.scheme == "https"
            and parsed.netloc == "antigravity.google"
            and parsed.path == "/oauth-callback"
            and bool(parsed.query)
            and not parsed.fragment
        )
    except ValueError:
        return False


async def _read(master: int, timeout: float) -> bytes:
    ready, _, _ = await asyncio.to_thread(select.select, [master], [], [], timeout)
    if not ready:
        return b""
    try:
        return os.read(master, 65536)
    except OSError:
        return b""


async def _attempt(timeline: _timeline._Timeline, attempt: int, max_wait_s: float) -> str:
    home = Path(tempfile.mkdtemp(prefix="gemini-login-", dir="/tmp"))
    master, slave = pty.openpty()
    proc = None
    try:
        home.chmod(0o700)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 2000, 0, 0))
        proc = await asyncio.create_subprocess_exec(
            AGY,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env={
                "HOME": str(home),
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "TERM": "xterm",
                "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
            },
            start_new_session=True,
            umask=0o077,
        )
        os.close(slave)
        slave = -1
        seen = ""
        selected = False
        url = ""
        deadline = time.monotonic() + max_wait_s
        while time.monotonic() < deadline:
            seen += (await _read(master, 0.1)).decode(errors="replace")
            if not selected and "Select login method:" in _ANSI.sub("", seen):
                os.write(master, b"\r")
                selected = True
            if selected:
                url = sign_in_url(seen)
                if url and ("\n" in seen[seen.find("https://accounts.google.com/") :]):
                    break
            if proc.returncode is not None:
                raise _LoginError("Gemini sign-in exited before presenting a link")
        if not url:
            raise _LoginError("Gemini sign-in did not present a link")
        timeline.header("open", url, link=True)
        timeline.row("🔐", "Open the link, sign in, and paste back the code shown on the page.")
        await timeline.flush(force=True)
        condition, _ = await open_condition(
            "gemini-login",
            attempt,
            prompt=f"**Sign Gemini in**\n\nOpen {url}, sign in, and paste the code shown on the page.",
            prompt_type="markdown",
            data_type=str,
        )
        answer = await condition.wait.aio()
        if not isinstance(answer, str) or not valid_answer(answer):
            raise _LoginError("Gemini sign-in answer is invalid; start a fresh attempt")
        os.write(master, answer.encode() + b"\r")
        deadline = time.monotonic() + max_wait_s
        token_path = home / ".gemini/antigravity-cli/antigravity-oauth-token"
        while time.monotonic() < deadline:
            # Drain the terminal without recording it: the CLI may echo the code.
            await _read(master, 0.1)
            if token_path.is_file() and token_path.stat().st_size:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
                return _gemini_credentials._read_token(home, "subscription").decode("utf-8")
            if proc.returncode is not None:
                raise _LoginError("Gemini sign-in exited before writing a token")
        raise _LoginError("Gemini sign-in did not write a token before the timeout")
    finally:
        if proc is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
        os.close(master)
        if slave != -1:
            os.close(slave)
        shutil.rmtree(home)


async def store_login(name: str, token: str) -> None:
    """Store the login as secret `name` (update, else create), record that it is stored, clear a 401 mark.

    The record is what lets the factory refuse a Gemini launch while the secret still holds the deploy's
    placeholder; it holds no part of the login.
    """
    await asyncio.to_thread(_gemini_secret.save, name, token)
    store = _state_store.current()
    await asyncio.to_thread(_gemini_secret.mark_stored, store, name, "gemini_bootstrap_login")
    # A fresh sign-in by the owner is the replacement a bad-credential (401) mark waits for; a 403 or Terms of
    # Service stop is a different record and stays.
    profile = _session_config._PROFILE
    if profile and profile.gemini_account:
        await asyncio.to_thread(
            _account_safety.clear_credential, store, _account_safety.account_id(profile.gemini_account)
        )


async def bootstrap(
    secret_name: str,
    *,
    store: Callable[[str, str], Awaitable[None]],
    timeline: _timeline._Timeline,
    attempts: int = 3,
    max_wait_s: float = 90,
) -> str:
    timeline.header("what", "signing Gemini in inside the cluster")
    timeline.header("stores as", f"secret {secret_name!r}")
    await timeline.flush(force=True)
    last = "no attempts requested"
    for attempt in range(1, attempts + 1):
        try:
            token = await _attempt(timeline, attempt, max_wait_s)
        except Exception as error:  # a loop boundary: reported below, then a fresh attempt
            # The pod log gets the traceback (the module raises fixed messages; the token is read only after a
            # successful attempt); the timeline gets no OS or decoding text, which may hold untrusted paths.
            log.exception("Gemini sign-in attempt %d/%d failed", attempt, attempts)
            last = (
                str(error)
                if isinstance(error, _LoginError)
                else "Gemini sign-in failed; start a fresh attempt"
            )
            timeline.row("⏳", f"sign-in attempt {attempt}/{attempts} did not complete")
            await timeline.flush(force=True)
            continue
        await store(secret_name, token)
        size = len(token.encode("utf-8"))
        timeline.row("🔑", f"stored the Gemini login ({size} bytes) as secret {secret_name!r}")
        await timeline.flush(force=True)
        return f"stored Gemini login as secret {secret_name!r} ({size} bytes)"
    raise RuntimeError(f"Gemini login did not complete: {last}")
