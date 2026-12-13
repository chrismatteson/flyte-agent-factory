import logging
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from flyte_agent_factory import _gemini_login, _session_config

URL = "https://accounts.google.com/o/oauth2/auth?client_id=test&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback&code_challenge=abc"
CODE = "authorization-code-123"
TOKEN = "private-token-value"


def test_url_and_answer():
    wrapped = URL[:55] + "\r\n" + URL[55:]
    assert _gemini_login.sign_in_url("\x1b[32m" + wrapped + "\x1b[0m\r\n") == URL
    assert not _gemini_login.sign_in_url(
        "https://accounts.google.com/o/oauth2/auth?redirect_uri=https://evil.test"
    )
    for answer in (CODE, "https://antigravity.google/oauth-callback?code=abc"):
        assert _gemini_login.valid_answer(answer)
    for answer in ("short", "bad code with spaces", "https://evil.test/oauth-callback?code=abc", CODE + "\n"):
        assert not _gemini_login.valid_answer(answer)


# What agy 1.x prints after "Google OAuth" is chosen (captured in the setup image, values replaced): the
# link is an OSC 8 terminal hyperlink, so the URL is followed by BEL and a second copy of itself.
def _osc8(text: str, target: str = URL) -> str:
    return f"\x1b]8;id=abc123;{target}\x07{text}\x1b[m\x1b]8;;\x07"


AGY_SIGN_IN_SCREEN = (
    "\x1b[>4m\x1b[>4;2m\x1b[>5u \x1b[1mSelect login method:\x1b[m\r\n"
    "\x1b[2K \x1b[90m\u28fe  Signing in...\x1b[mYour browser should open automatically. If not:\r\n "
    + _osc8(URL)
    + "\r\n Copy and paste the URL or click on the link below:\r\n "
    + _osc8("\u2192\x1b[22m \x1b[1mClick here to authenticate")
    + "\r\n\n If you aren't automatically redirected, paste the authorization code below:\r\n"
)


def test_url_inside_an_osc8_hyperlink_is_found():
    assert _gemini_login.sign_in_url(AGY_SIGN_IN_SCREEN) == URL
    # A hyperlink whose target is elsewhere is still refused.
    assert not _gemini_login.sign_in_url(
        _osc8("x", "https://accounts.google.com/o?redirect_uri=https://evil.test")
    )


@pytest.mark.asyncio
async def test_attempt_presents_the_link_agy_prints_as_a_hyperlink(tmp_path, monkeypatch):
    script = tmp_path / "agy"
    script.write_text(
        "#!/usr/bin/env python3\nimport sys, time\n"
        "print('Select login method:', flush=True)\ninput()\n"
        f"sys.stdout.write({AGY_SIGN_IN_SCREEN!r}); sys.stdout.flush()\ntime.sleep(5)\n"
    )
    script.chmod(0o755)
    monkeypatch.setattr(_gemini_login, "AGY", str(script))
    prompts = []

    async def open_condition(*args, **kwargs):
        prompts.append(kwargs["prompt"])

        async def wait():
            return "bad answer"

        return SimpleNamespace(wait=SimpleNamespace(aio=wait)), 1

    monkeypatch.setattr(_gemini_login, "open_condition", open_condition)
    timeline = Timeline()
    with pytest.raises(RuntimeError, match="answer is invalid"):
        await _gemini_login.bootstrap(
            "gemini_login_test", store=_never_store, timeline=cast(Any, timeline), attempts=1, max_wait_s=2
        )
    assert len(prompts) == 1 and f"Open {URL}," in prompts[0]
    assert ("open", URL) in timeline.messages


async def _never_store(name, token):
    raise AssertionError("nothing may be stored")


def test_login_secret(monkeypatch):
    monkeypatch.setattr(_session_config, "_PROFILE", None)
    assert _gemini_login.login_secret("gemini_login_slot") == "gemini_login_slot"
    with pytest.raises(ValueError):
        _gemini_login.login_secret("other")
    with pytest.raises(ValueError):
        _gemini_login.login_secret("")
    monkeypatch.setattr(
        _session_config,
        "_PROFILE",
        SimpleNamespace(slots=[SimpleNamespace(gemini_login="gemini_login_one")]),
    )
    assert _gemini_login.login_secret("") == "gemini_login_one"


class Timeline:
    def __init__(self):
        self.messages = []

    def header(self, *args, **kwargs):
        self.messages.append(args)

    def row(self, *args):
        self.messages.append(args)

    async def flush(self, **kwargs):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("behavior", ["success", "invalid", "timeout", "exit"])
async def test_attempt(tmp_path, monkeypatch, caplog, behavior):
    script = tmp_path / "agy"
    script.write_text(
        """#!/usr/bin/env python3
import os, pathlib, sys, time
print("Select login method:", flush=True)
input()
print(%r, flush=True)
if %r == "exit": sys.exit(1)
input()
if %r == "success":
 p = pathlib.Path(os.environ["HOME"]) / ".gemini/antigravity-cli/antigravity-oauth-token"
 p.parent.mkdir(parents=True, mode=0o700)
 p.write_text(%r)
else: time.sleep(5)
"""
        % (URL[:55] + "\n" + URL[55:], behavior, behavior, TOKEN)
    )
    script.chmod(0o755)
    monkeypatch.setattr(_gemini_login, "AGY", str(script))
    homes = []
    original = tempfile.mkdtemp

    def mkdtemp(*args, **kwargs):
        home = original(*args, **kwargs)
        homes.append(Path(home))
        return home

    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp)

    async def open_condition(*args, **kwargs):
        async def wait():
            return "bad answer" if behavior == "invalid" else CODE

        return SimpleNamespace(wait=SimpleNamespace(aio=wait)), 1

    monkeypatch.setattr(_gemini_login, "open_condition", open_condition)
    stored = []

    async def store(name, token):
        stored.append((name, token))

    timeline = Timeline()
    with caplog.at_level(logging.DEBUG):
        if behavior == "success":
            result = await _gemini_login.bootstrap(
                "gemini_login_test", store=store, timeline=cast(Any, timeline), attempts=1, max_wait_s=1
            )
            assert stored == [("gemini_login_test", TOKEN)]
        else:
            with pytest.raises(RuntimeError) as error:
                await _gemini_login.bootstrap(
                    "gemini_login_test", store=store, timeline=cast(Any, timeline), attempts=1, max_wait_s=1
                )
            result = str(error.value)
            assert not stored
    assert homes and all(not home.exists() for home in homes)
    assert CODE not in str(timeline.messages) + result + caplog.text
    assert TOKEN not in str(timeline.messages) + result + caplog.text
