import json

import pytest

from flyte_agent_factory._author_session import AuthorSession


class RefusingProcess:
    returncode = None
    limit_hit_at = None

    def __init__(self, accepted=False):
        self.accepted = accepted
        self.messages = []
        self.stopped = False

    async def submit(self, text, *, label=""):
        self.messages.append((text, label))
        return self.accepted

    async def stop(self, *, grace=20.0):
        self.stopped = True


@pytest.mark.asyncio
async def test_resume_keeps_pending_when_process_refuses(tmp_path):
    pending = tmp_path / "pending.json"
    pending.write_text(json.dumps(["direction"]))
    process = RefusingProcess()
    session = AuthorSession(process, pending)
    session.pause()

    await session.resume("resume")

    assert session.pending == ["direction"]
    assert json.loads(pending.read_text()) == ["direction"]
    assert session._paused


@pytest.mark.asyncio
async def test_replace_keeps_pending_when_new_process_refuses(tmp_path):
    pending = tmp_path / "pending.json"
    pending.write_text(json.dumps(["direction"]))
    old = RefusingProcess()
    new = RefusingProcess()
    session = AuthorSession(old, pending)
    session.pause()

    await session.replace(new, "handoff")

    assert old.stopped
    assert session.pending == ["direction"]
    assert json.loads(pending.read_text()) == ["direction"]
    assert session._paused
