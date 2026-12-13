import json
import os
import shutil
import stat
import tempfile

import pytest

from flyte_agent_factory import _account_lease, _gemini_credentials, _state_bucket


@pytest.fixture
def store():
    return _state_bucket.BucketStore(_state_bucket.open_adapter("memory://"))


def test_lifecycle_and_contention(store):
    events: list[str | bytes] = []

    def read():
        events.append("read")
        return b"initial"

    credential = _gemini_credentials.acquire(store, "account-a", read)
    assert credential is not None
    assert _gemini_credentials.acquire(store, "account-a", lambda: pytest.fail("read while held")) is None
    token = credential.home / ".gemini/antigravity-cli/antigravity-oauth-token"
    assert token.read_bytes() == b"initial"
    for path, mode in [
        (credential.home, 0o700),
        (token.parent.parent, 0o700),
        (token.parent, 0o700),
        (token, 0o600),
    ]:
        assert stat.S_IMODE(path.stat().st_mode) == mode
    token.write_bytes(b"refreshed\x00bytes")

    def stopped():
        events.append("stopped")
        return True

    credential.close(stopped, events.append)
    assert events == ["read", "stopped", b"refreshed\x00bytes"]
    assert not credential.home.exists()
    assert _account_lease.acquire(store, "account-a") is not None


def test_read_failure_retains_lease(store):
    def fail():
        raise OSError("read failed")

    with pytest.raises(OSError):
        _gemini_credentials.acquire(store, "account-a", fail)
    assert _account_lease.acquire(store, "account-a") is None


@pytest.mark.parametrize("result", [False, None])
def test_unconfirmed_process_retains_lease_and_file(store, result):
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None
    with pytest.raises(RuntimeError):
        credential.close(lambda: result, lambda value: pytest.fail("write before termination"))
    assert credential.home.exists()
    assert _account_lease.acquire(store, "account-a") is None


def test_write_failure_retains_lease_and_file(store):
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None

    def fail(value):
        raise OSError("write failed")

    with pytest.raises(OSError):
        credential.close(lambda: True, fail)
    assert credential.home.exists()
    assert _account_lease.acquire(store, "account-a") is None


@pytest.mark.parametrize(
    "part", [".gemini", ".gemini/antigravity-cli", ".gemini/antigravity-cli/antigravity-oauth-token"]
)
def test_symlinks_rejected_on_close(store, tmp_path, part):
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None
    target = tmp_path / "outside"
    target.write_bytes(b"outside")
    path = credential.home / part
    if path.is_dir():
        import shutil

        shutil.rmtree(path)
    else:
        path.unlink()
    path.symlink_to(target)
    with pytest.raises(OSError):
        credential.close(lambda: True, lambda value: pytest.fail("symlink read"))
    assert target.read_bytes() == b"outside"
    assert _account_lease.acquire(store, "account-a") is None


def test_cleanup_failure_retains_lease(store, monkeypatch):
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None
    written: list[bytes] = []

    def fail(path):
        raise OSError("cleanup failed")

    monkeypatch.setattr(shutil, "rmtree", fail)
    with pytest.raises(OSError):
        credential.close(lambda: True, written.append)
    assert written == [b"secret"]
    assert _account_lease.acquire(store, "account-a") is None


def test_termination_check_failure_retains_lease(store):
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None

    def fail():
        raise OSError("termination unknown")

    with pytest.raises(OSError):
        credential.close(fail, lambda value: pytest.fail("write before termination"))
    assert credential.home.exists()
    assert _account_lease.acquire(store, "account-a") is None


def test_hard_link_rejected_on_close(store, tmp_path):
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None
    token = credential.home / ".gemini/antigravity-cli/antigravity-oauth-token"
    target = tmp_path / "outside"
    target.write_bytes(b"outside")
    token.unlink()
    token.hardlink_to(target)
    with pytest.raises(OSError):
        credential.close(lambda: True, lambda value: pytest.fail("hard link read"))
    assert _account_lease.acquire(store, "account-a") is None


def test_wrong_owner_rejected_on_close(store, monkeypatch):
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None
    monkeypatch.setattr(os, "geteuid", lambda: -1)
    with pytest.raises(OSError):
        credential.close(lambda: True, lambda value: pytest.fail("wrong owner read"))
    assert _account_lease.acquire(store, "account-a") is None


def test_oversized_input_retains_lease(store):
    with pytest.raises(ValueError):
        _gemini_credentials.acquire(
            store, "account-a", lambda: b"x" * (_gemini_credentials._MAX_TOKEN_BYTES + 1)
        )
    assert _account_lease.acquire(store, "account-a") is None


def test_oversized_output_retains_lease(store):
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None
    token = credential.home / ".gemini/antigravity-cli/antigravity-oauth-token"
    token.write_bytes(b"x" * (_gemini_credentials._MAX_TOKEN_BYTES + 1))
    with pytest.raises(ValueError):
        credential.close(lambda: True, lambda value: pytest.fail("oversized token written"))
    assert _account_lease.acquire(store, "account-a") is None


def test_staging_failure_removes_partial_home(store, monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(tempfile, "mkdtemp", lambda **kwargs: str(home))

    def fail(*args, **kwargs):
        raise OSError("staging failed")

    monkeypatch.setattr(os, "mkdir", fail)
    with pytest.raises(OSError):
        _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert not home.exists()
    assert _account_lease.acquire(store, "account-a") is None


def test_partial_cleanup_retry_does_not_persist_again(store, monkeypatch):
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None
    original = shutil.rmtree
    written: list[bytes] = []

    def partial(path):
        (path / ".gemini/antigravity-cli/antigravity-oauth-token").unlink()
        raise OSError("partial cleanup")

    monkeypatch.setattr(shutil, "rmtree", partial)
    with pytest.raises(OSError):
        credential.close(lambda: True, written.append)
    monkeypatch.setattr(shutil, "rmtree", original)
    credential.close(lambda: True, written.append)
    assert written == [b"secret"]
    assert not credential.home.exists()
    assert _account_lease.acquire(store, "account-a") is not None


def test_reassigned_lease_prevents_persistence(store):
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None
    assert _account_lease.release(store, "account-a", credential._holder)
    assert _account_lease.acquire(store, "account-a") is not None
    with pytest.raises(RuntimeError):
        credential.close(lambda: True, lambda value: pytest.fail("stale holder wrote"))
    assert credential.home.exists()


def test_ambiguous_write_failure_cannot_be_retried(store):
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None

    def fail(value):
        raise OSError("unknown write outcome")

    with pytest.raises(OSError):
        credential.close(lambda: True, fail)
    with pytest.raises(RuntimeError):
        credential.close(lambda: True, lambda value: pytest.fail("ambiguous write retried"))
    assert credential.home.exists()
    assert _account_lease.acquire(store, "account-a") is None


def test_empty_input_retains_lease(store):
    with pytest.raises(ValueError):
        _gemini_credentials.acquire(store, "account-a", lambda: b"")
    assert _account_lease.acquire(store, "account-a") is None


def test_empty_output_retains_lease(store):
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None
    token = credential.home / ".gemini/antigravity-cli/antigravity-oauth-token"
    token.write_bytes(b"")
    with pytest.raises(ValueError):
        credential.close(lambda: True, lambda value: pytest.fail("empty token written"))
    assert credential.home.exists()
    assert _account_lease.acquire(store, "account-a") is None


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o606, 0o644])
def test_loose_token_mode_is_tightened_and_the_refresh_kept(store, mode, capsys):
    # agy rewrites the token atomically with whatever mode its umask gives (0644 before the shim set 077).
    # The home is private, so the file is fixed to 0600 and read; refusing would lose the refreshed login.
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None
    token = credential.home / ".gemini/antigravity-cli/antigravity-oauth-token"
    replacement = token.with_name("replacement")
    replacement.write_bytes(b"refreshed-login")
    replacement.chmod(mode)
    replacement.rename(token)
    modes, written = [], []

    def write_secret(value):
        modes.append(token.stat().st_mode & 0o777)
        written.append(value)

    credential.close(lambda: True, write_secret)
    assert written == [b"refreshed-login"] and modes == [0o600]
    assert "refreshed-login" not in capsys.readouterr().out
    assert _account_lease.acquire(store, "account-a") is not None


@pytest.mark.parametrize("part", [".", ".gemini", ".gemini/antigravity-cli"])
@pytest.mark.parametrize("mode", [0o750, 0o705, 0o720, 0o702])
def test_insecure_directory_mode_retains_lease(store, part, mode):
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None
    (credential.home / part).chmod(mode)
    with pytest.raises(OSError):
        credential.close(lambda: True, lambda value: pytest.fail("insecure directory read"))
    assert credential.home.exists()
    assert _account_lease.acquire(store, "account-a") is None


@pytest.mark.parametrize("part", [".", ".gemini", ".gemini/antigravity-cli"])
def test_wrong_directory_owner_retains_lease(store, part, monkeypatch):
    credential = _gemini_credentials.acquire(store, "account-a", lambda: b"secret")
    assert credential is not None
    inode = (credential.home / part).stat().st_ino
    original = os.fstat

    def wrong_owner(fd):
        info = original(fd)
        if info.st_ino == inode:
            values = list(info)
            values[4] = -1
            return os.stat_result(values)
        return info

    monkeypatch.setattr(os, "fstat", wrong_owner)
    with pytest.raises(OSError):
        credential.close(lambda: True, lambda value: pytest.fail("wrong owner directory read"))
    assert credential.home.exists()
    assert _account_lease.acquire(store, "account-a") is None


# Built by concatenation so the source holds no string shaped like a token.
OLD_ACCESS = "ya29." + "a0AfB_old_access_token_value_0123456789"
OLD_REFRESH = "1//0" + "g_old_refresh_token_value_0123456789abcdef"
NEW_ACCESS = "ya29." + "a0AfB_new_access_token_value_9876543210"


def stage_subscription_login(access=OLD_ACCESS, refresh=OLD_REFRESH):
    """The real login shape: words at the top, the tokens in a nested object."""
    login = {
        "auth_method": "subscription",
        "id_token_email": "dev@example.com",
        "token": {
            "access_token": access,
            "refresh_token": refresh,
            "expiry": "2026-12-09T10:00:00Z",
            "token_type": "Bearer",
            "expires_in": 3599,
        },
    }
    return _gemini_credentials._stage_token(json.dumps(login).encode(), "subscription")


def test_nested_tokens_are_secrets_and_words_agy_uses_are_not():
    home = stage_subscription_login()
    try:
        found = _gemini_credentials.read_secrets({"HOME": str(home)})
    finally:
        shutil.rmtree(home)
    assert OLD_ACCESS in found and OLD_REFRESH in found
    assert "subscription" not in found and "Bearer" not in found


def test_find_secret_values_walks_lists_and_skips_non_strings():
    long = "x" * 20
    assert _gemini_credentials.find_secret_values({"a": [long, {"b": long + "y"}], "c": 5, "d": "short"}) == [
        long,
        long + "y",
    ]


@pytest.mark.asyncio
async def test_a_failed_turn_keeps_no_token_old_or_refreshed(tmp_path, monkeypatch):
    from flyte_agent_factory import _session_config, _unprivileged
    from flyte_agent_factory._gemini import _TAIL_LINE_CHARS, GeminiProcess

    monkeypatch.setattr(_session_config, "STATE_ROOT", tmp_path / "state")
    home = stage_subscription_login()
    token_file = home / ".gemini/antigravity-cli/antigravity-oauth-token"
    agy = tmp_path / "agy"
    agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "path = os.environ['TOKEN_FILE']\n"
        f"print({OLD_ACCESS!r}, file=sys.stderr)\n"
        "login = json.load(open(path))\n"
        f"login['token']['access_token'] = {NEW_ACCESS!r}\n"
        "json.dump(login, open(path, 'w'))\n"
        f"print('p' * ({_TAIL_LINE_CHARS} - 10) + {NEW_ACCESS!r}, file=sys.stderr)\n"
        "print('model x is not available on your subscription', file=sys.stderr)\n"
        "sys.exit(2)\n"
    )
    agy.chmod(0o755)
    rows: list[str] = []
    try:
        p = GeminiProcess(
            cwd=tmp_path,
            env={"HOME": str(home), "TOKEN_FILE": str(token_file), "PATH": os.environ["PATH"]},
            command=str(agy),
            model="x",
            on_turn=rows.append,
        )
        assert await p.submit("Reply OK")
        assert await p.wait() != 0
    finally:
        shutil.rmtree(home)
    ledger = (tmp_path / "state" / "gemini-turns.jsonl").read_text()
    published = [
        "\n".join(p.tail),
        json.dumps(p.turn_records),
        ledger,
        "\n".join(rows),
        str(_unprivileged.exit_error("gemini", 2, "\n".join(p.tail), p)),
    ]
    for text in published:
        for token in (OLD_ACCESS, NEW_ACCESS, NEW_ACCESS[:10]):
            assert token not in text
    assert "not available on your subscription" in p.turn_records[0]["agy_response"]
