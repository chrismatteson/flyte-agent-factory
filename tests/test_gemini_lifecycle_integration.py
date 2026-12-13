"""Offline lifecycle coverage; the injected proof is not production containment."""

import asyncio
import os
import shutil

import pytest

from flyte_agent_factory import _account_lease, _account_safety, _gemini_runtime, _state_bucket
from flyte_agent_factory._gemini import GeminiProcess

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
    lease = _account_lease.acquire(store, ACCOUNT)
    assert lease is not None
    assert _account_lease.release(store, ACCOUNT, lease)

    captured = capsys.readouterr()
    public = (captured.out + captured.err + caplog.text).encode()
    for path in adapter.list(""):
        public += path.encode() + adapter.get(path)[0]
    for path in tmp_path.glob("pending-*"):
        public += path.read_bytes()
    assert INITIAL not in public and REFRESHED not in public


@pytest.mark.parametrize("failure", ["containment", "persistence"])
async def test_failed_close_retains_account_lease(lifecycle, failure):
    store, _, secrets, homes, _, open_session = lifecycle

    def fail_write(value):
        raise OSError("credential backend unavailable")

    session = open_session(
        proof=lambda process: failure != "containment",
        write=fail_write if failure == "persistence" else None,
    )
    assert session is not None
    assert await session.turn("hello") == _gemini_runtime.Outcome.OK
    with pytest.raises((RuntimeError, OSError)):
        await session.close()
    assert secrets == [INITIAL]
    assert homes[0].exists()
    assert open_session() is None
    assert _account_lease.acquire(store, ACCOUNT) is None
    shutil.rmtree(homes[0])
