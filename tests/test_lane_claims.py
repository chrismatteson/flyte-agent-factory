import asyncio

from flyte_agent_factory._lane_claims import StateClaims
from tests.state_git import make_remote, make_store


def test_claims_are_shared_write_once_and_namespace_scoped(tmp_path):
    remote = make_remote(tmp_path)
    first = StateClaims(make_store(tmp_path, remote=remote, name="first"), "org", "project", "domain")
    second = StateClaims(make_store(tmp_path, remote=remote, name="second"), "org", "project", "domain")
    other = StateClaims(make_store(tmp_path, remote=remote, name="other"), "org", "project", "other")

    async def exercise():
        assert await first.read("run") is None
        results = await asyncio.gather(first.claim("run", "binding"), second.claim("run", "binding"))
        assert sorted(results) == [False, True]
        assert await second.read("run") == "binding"
        assert not await second.claim("run", "different")
        assert await other.claim("run", "different")
        assert await first.read("run") == "binding"

    asyncio.run(exercise())
