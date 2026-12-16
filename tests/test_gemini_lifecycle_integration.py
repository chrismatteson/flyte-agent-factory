"""Offline lifecycle coverage; the injected proof is not production containment."""

import asyncio
import os
import shutil

import pytest

from flyte_agent_factory import _account_safety, _gemini_runtime, _state_bucket
from flyte_agent_factory._gemini import GeminiProcess
from tests.test_gemini_runtime import lease_held

INITIAL = b"fake-initial-token"
REFRESHED = b"fake-refreshed-token"
ACCOUNT = "account-a"


@pytest.fixture
def lifecycle(tmp_path):
    cli = tmp_path / "agy"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "token = Path(os.environ['HOME']) / '.gemini/antigravity-cli/antigravity-oauth-token'\n"
        "assert token.read_bytes() in (b'fake-initial-token', b'fake-refreshed-token')\n"
        "token.write_bytes(b'fake-refreshed-token')\n"
        "with open(os.environ['SPAWNS'], 'a') as f: f.write('spawn\\n')\n"
        "if sys.argv[sys.argv.index('-p') + 1] == 'refuse':\n"
        "    print(json.dumps({'event': 'result', 'result': {'status': 'ERROR', "
        "'error': {'code': 403, 'message': 'fake-refreshed-token'}}}), flush=True)\n"
        "    time.sleep(60)\n"
        "else:\n"
        "    print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', "
        "'response': 'done'}}), flush=True)\n"
    )
    cli.chmod(0o755)
    adapter = _state_bucket.open_adapter("memory://")
    store = _state_bucket.BucketStore(adapter)
    secrets = [INITIAL]
    homes = []
    processes = []

    def open_session(*, proof=lambda process: True, write=None):
        def factory(home, report):
            homes.append(home)
            process = GeminiProcess(
                cwd=tmp_path,
                env={**os.environ, "HOME": str(home), "SPAWNS": str(tmp_path / "spawns")},
                command=str(cli),
                pending_file=tmp_path / f"pending-{len(homes)}.json",
                report=report,
            )
            processes.append(process)
            return process

        return _gemini_runtime.open_session(
            store,
            ACCOUNT,
            lambda: secrets[-1],
            write or secrets.append,
            factory,
            lambda process: process.terminated(),
            containment_proof=proof,
        )

    return store, adapter, secrets, homes, processes, open_session


async def test_account_lifecycle(lifecycle, tmp_path, caplog, capsys):
    store, adapter, secrets, homes, processes, open_session = lifecycle
    assert _account_safety.admit(store, ACCOUNT)
    session = open_session()
    assert session is not None
    token = homes[0] / ".gemini/antigravity-cli/antigravity-oauth-token"
    assert token.read_bytes() == INITIAL
    assert open_session() is None
    assert await session.turn("hello") == _gemini_runtime.Outcome.OK
    assert token.read_bytes() == REFRESHED
    assert processes[0].last_message == "done"
    await session.close()
    assert secrets == [INITIAL, REFRESHED]
    assert not homes[0].exists()

    competitor = open_session()
    assert competitor is not None
    assert (homes[1] / ".gemini/antigravity-cli/antigravity-oauth-token").read_bytes() == REFRESHED
    assert await asyncio.wait_for(competitor.turn("refuse"), 5) == _gemini_runtime.Outcome.DISABLED
    assert processes[1].terminated()
    assert await competitor.turn("later") == _gemini_runtime.Outcome.DISABLED
    assert (tmp_path / "spawns").read_text().splitlines() == ["spawn", "spawn"]
    await competitor.close()
    assert not homes[1].exists()
    assert not _account_safety.admit(store, ACCOUNT)
    assert open_session() is None
    assert len(processes) == 2
    assert not lease_held(store, ACCOUNT)

    captured = capsys.readouterr()
    public = (captured.out + captured.err + caplog.text).encode()
    for path in adapter.list(""):
        public += path.encode() + adapter.get(path)[0]
    for path in tmp_path.glob("pending-*"):
        public += path.read_bytes()
    assert INITIAL not in public and REFRESHED not in public


async def test_failed_close_retains_account_lease(lifecycle):
    store, _, secrets, homes, _, open_session = lifecycle
    session = open_session(proof=lambda process: False)
    assert session is not None
    assert await session.turn("hello") == _gemini_runtime.Outcome.OK
    with pytest.raises(RuntimeError):
        await session.close()
    assert secrets == [INITIAL]
    assert homes[0].exists()
    assert open_session() is None
    assert lease_held(store, ACCOUNT)
    shutil.rmtree(homes[0])


async def test_a_failed_write_back_does_not_keep_the_lease(lifecycle, capsys):
    store, _, secrets, homes, _, open_session = lifecycle

    def fail_write(value):
        raise OSError("credential backend unavailable")

    session = open_session(write=fail_write)
    assert session is not None
    assert await session.turn("hello") == _gemini_runtime.Outcome.OK
    await session.close()
    assert "credential backend unavailable" in capsys.readouterr().err
    assert secrets == [INITIAL]  # the stored login is unchanged: the next process starts from it
    assert not homes[0].exists()
    assert not lease_held(store, ACCOUNT)
    # The next process stages the stored login again, not the refresh that was lost.
    again = open_session()
    assert again is not None
    assert (homes[1] / ".gemini/antigravity-cli/antigravity-oauth-token").read_bytes() == INITIAL
    await again.close()
