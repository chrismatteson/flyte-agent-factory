"""A deploy by the deployer reuses the images that exist and builds, or refuses, for the ones that do not.

The deploy children are the real scripts (`_deploy.SLOTS_CHILD`, `FACTORY_CHILD`, `APPS_CHILD`), run in this
process instead of `_deploy._run_child`'s subprocess, with the real `_deploy_child.deploy` around them.
Faked is what lies outside this process: `flyte.deploy` (its image step is the SDK's own
`_build_images_for_plans`, so the SDK's builder, checkers and cache run for real), the registry (an
`httpx.MockTransport`), the SDK's underlying builder (`FakeBuilder`) and the state store.
"""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import flyte
import httpx
import pytest
from flyte import remote
from flyte._build import ImageBuild
from flyte._internal.imagebuild.image_builder import ImageBuildEngine

from flyte_agent_factory import (
    _deploy,
    _deploy_apps,
    _deploy_child,
    _deployer,
    _image_record,
    _image_reuse,
    _profile,
    _registry,
)
from tests.conftest import TEST_PROFILE

SRC = Path(__file__).resolve().parents[1] / "src"
REGISTRY = "registry.example.com/flyte-images"


def _oss_profile_text() -> str:
    """The suite's profile as an OSS one: no Union keys, one slot named as the imported `agent` module is."""
    text = TEST_PROFILE.read_text()
    text = text.replace(
        'kind = "union"',
        'kind = "oss"\ninternal_endpoint = "http://flyte.internal:8090"\ninsecure = true\n'
        f'image_builder = "local"\nimage_registry = "{REGISTRY}"',
    )
    text = text.replace('config = "~/.union/example-config.yaml"\n', "")
    text = re.sub(r"(?ms)^\[union\]\n.*?\n\n", "", text)
    text = re.sub(r"(?ms)^\[\[slots\]\]\nenv = \"agent-two\".*?(?=^\[secrets\])", "", text)
    # The names `agent.py` takes when AGENT_FACTORY_ENV_NAME is not set, as in this process.
    return text.replace(
        'env = "agent-one"\nsubagent_env = "sub-one"',
        'env = "agent-factory"\nsubagent_env = "agent-factory-subagent"',
    )


PROFILE_TEXT = _oss_profile_text()


class FakeBuilder:
    """The SDK's own builder, as the deployer's `PreflightBuilder` calls it to build an image."""

    def __init__(self) -> None:
        self.built: list[str] = []

    async def build_image(self, image, dry_run=False, wait=True, force=False):
        self.built.append(image.uri)
        return ImageBuild(uri=image.uri, remote_run=None)


class MemoryStore:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def read(self, key, *, fresh=False):
        return self.files.get(key)

    def write(self, changes, message):
        self.files.update(changes)
        return True


class World:
    """The registry's contents, what was built, and what flyte was asked to deploy."""

    def __init__(self) -> None:
        self.present: set[str] | None = None  # None: every URI asked about is there
        self.asked: set[str] = set()
        self.builder = FakeBuilder()
        self.store = MemoryStore()
        self.deployed: list[list[str]] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        match = re.fullmatch(r"/v2/(.+)/manifests/(.+)", request.url.path)
        assert match, request.url
        uri = f"{request.url.host}/{match[1]}:{match[2]}"
        self.asked.add(uri)
        return httpx.Response(200 if self.present is None or uri in self.present else 404)


@pytest.fixture
def world(monkeypatch, tmp_path) -> World:
    world = World()
    profile_file = tmp_path / "oss.toml"
    profile_file.write_text(PROFILE_TEXT)
    monkeypatch.setenv("AGENT_FACTORY_PROFILE", str(profile_file))
    monkeypatch.delenv("FLYTE_IMAGE_REGISTRY", raising=False)
    monkeypatch.setattr(flyte._initialize, "_init_config", None)  # put back when the test ends
    real_client = _registry.RegistryClient
    monkeypatch.setattr(
        _registry,
        "RegistryClient",
        lambda: real_client(httpx.MockTransport(world.answer), docker_config=tmp_path / "none"),
    )
    monkeypatch.setattr(_image_reuse, "inner_builder", lambda name: world.builder)
    monkeypatch.setattr(_image_record, "open_store", lambda profile: world.store)
    active = SimpleNamespace(is_active=lambda: True, endpoint="https://public.example")
    monkeypatch.setattr(remote.App, "get", staticmethod(lambda name: active))
    monkeypatch.setattr(remote.Trigger, "delete", lambda **kw: None)
    # The apps stage reads which apps run; this deployment has no personal browser, so there is none to stop.
    monkeypatch.setattr(_deploy_apps, "retire_apps", lambda *a, **kw: None)
    monkeypatch.setattr(_deploy_apps, "deployed_personal_apps", lambda: set())
    monkeypatch.setattr(
        _deploy_apps, "drop_unchanged_apps", lambda envs, apps: (envs, [])
    )  # nothing is running
    _images_take_the_registry(monkeypatch)
    monkeypatch.setattr(_deploy, "_run_child", _in_process(monkeypatch, world))
    return world


def _images_take_the_registry(monkeypatch) -> None:
    """Give every environment's image the registry, as a child process's are: it imports them with the
    registry variable set, and this process imported them earlier."""

    for name, module in list(sys.modules.items()):
        if not name.startswith("flyte_agent_factory"):
            continue
        for value in list(vars(module).values()):
            image = getattr(value, "image", None) if isinstance(value, flyte.Environment) else None
            if isinstance(image, flyte.Image) and image._is_cloned and not image.registry:
                monkeypatch.setattr(value, "image", image.clone(registry=REGISTRY))


def _in_process(monkeypatch, world: World):
    def fake_deploy(*envs, dry_run=False, **kw):
        from flyte._deploy import _build_images_for_plans, plan_deploy

        ImageBuildEngine._build.cache_clear()
        ImageBuildEngine._image_exists.cache_clear()
        asyncio.run(_build_images_for_plans(plan_deploy(*envs), {}, "loaded_modules"))
        world.deployed.append(sorted(env.name for env in envs))
        named = {env.name: SimpleNamespace(get_name=lambda n=env.name: n) for env in envs}
        return [SimpleNamespace(summary_repr=lambda: "deployed", envs=named)]

    def run_child(profile, script, src, env, *args, dry_run, stderr_tail=None, deployer_env=None):
        env = {**env, **_image_reuse.registry_env(profile)}
        for name in (_image_reuse.PLAN_ENV, _image_reuse.ANSWERS_ENV, _image_reuse.REGISTRY_ENV):
            monkeypatch.setenv(name, env[name]) if name in env else monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(flyte, "deploy", fake_deploy)  # the plan child replaces it for its own run
        monkeypatch.setattr(sys, "argv", ["child", str(src), "1" if dry_run else "0", *args])
        try:
            exec(script, {})
        except SystemExit as exc:
            if stderr_tail is not None:
                stderr_tail.append(str(exc.code))
            return exc.code if isinstance(exc.code, int) else 1
        return 0

    return run_child


def _deploy_once(world: World, buildable: bool, monkeypatch) -> None:
    monkeypatch.setitem(_image_reuse.BUILDER_AVAILABLE, "local", lambda: buildable)
    profile = _profile.require()
    _deploy_child.deploy(profile, SRC, project="project", domain="domain", ref="abc", base_env={})


STAGES = [
    ["agent-factory", "agent-factory-subagent", "factory-setup"],
    ["factory", "factory-mcp"],
    ["factory-deployer"],
]


def _change_an_image_input(monkeypatch) -> None:
    """Give the agent environment an image with one more pip package: a new input, so a new URI."""
    from flyte_agent_factory import agent

    image = agent.env.image
    assert isinstance(image, flyte.Image)
    monkeypatch.setattr(agent.env, "image", image.with_pip_packages("an-added-package"))


def test_a_code_only_deploy_with_every_image_present_builds_nothing_and_deploys_every_stage(
    world, monkeypatch
):
    _deploy_once(world, buildable=False, monkeypatch=monkeypatch)
    assert world.builder.built == []
    assert world.deployed == STAGES
    assert world.asked and all(uri.startswith(f"{REGISTRY}/") for uri in world.asked)


def test_the_same_deploy_again_is_the_same_urls(world, monkeypatch):
    _deploy_once(world, buildable=False, monkeypatch=monkeypatch)
    first = set(world.asked)
    world.asked.clear()
    _deploy_once(world, buildable=False, monkeypatch=monkeypatch)
    assert world.asked == first and world.builder.built == []


def test_an_image_input_change_builds_exactly_the_changed_image_where_the_deployer_can_build(
    world, monkeypatch
):
    _deploy_once(world, buildable=True, monkeypatch=monkeypatch)
    world.present = set(world.asked)  # what the registry holds now
    world.asked.clear()
    _change_an_image_input(monkeypatch)
    _deploy_once(world, buildable=True, monkeypatch=monkeypatch)
    (changed,) = world.asked - world.present
    assert world.builder.built == [changed]
    assert changed.startswith(f"{REGISTRY}/agent-factory-browser:")
    assert world.deployed[-3:] == STAGES


def test_an_image_input_change_the_deployer_cannot_build_fails_before_any_stage_deploys(world, monkeypatch):
    _deploy_once(world, buildable=False, monkeypatch=monkeypatch)
    world.present = set(world.asked)
    world.deployed.clear()
    _change_an_image_input(monkeypatch)
    with pytest.raises(_deploy.DeployError) as failure:
        _deploy_once(world, buildable=False, monkeypatch=monkeypatch)
    message = str(failure.value)
    assert world.deployed == [] and world.builder.built == []
    assert "agent-factory-browser (" in message and f"{REGISTRY}/agent-factory-browser:" in message
    assert "added pip: an-added-package" in message
    assert "nothing was deployed" in message
    assert _deployer._find_credential_fix(message) == ""


def test_a_registry_that_cannot_be_read_fails_clearly_even_where_the_deployer_can_build(world, monkeypatch):
    monkeypatch.setattr(world, "answer", lambda request: httpx.Response(403))
    with pytest.raises(_deploy.DeployError, match=r"could not prove it exists \(.*403"):
        _deploy_once(world, buildable=True, monkeypatch=monkeypatch)
    assert world.deployed == [] and world.builder.built == []


def test_a_deploy_without_a_record_says_so_and_lists_the_inputs(world, monkeypatch):
    world.present = set()
    with pytest.raises(
        _deploy.DeployError, match=r"no earlier deploy of it is recorded; its inputs: base: "
    ) as failure:
        _deploy_once(world, buildable=False, monkeypatch=monkeypatch)
    assert "pip: pyjwt[crypto]>=2.8,<3" in str(failure.value)


def test_a_record_is_written_only_after_the_deploy_succeeded(world, monkeypatch):
    world.present = set()
    with pytest.raises(_deploy.DeployError):
        _deploy_once(world, buildable=False, monkeypatch=monkeypatch)
    assert world.store.files == {}
    world.present = None
    _deploy_once(world, buildable=False, monkeypatch=monkeypatch)
    recorded = _image_record.read(world.store)
    assert "agent-factory-browser" in recorded
    assert all(
        str(entry["uri"]).startswith(f"{REGISTRY}/") and entry["breakdown"] for entry in recorded.values()
    )


def test_a_union_remote_deploy_is_left_to_flyte(world, monkeypatch):
    monkeypatch.setattr(world, "answer", lambda request: pytest.fail("the registry is not asked on Union"))
    union = _profile.parse(TEST_PROFILE.read_text())
    assert union.backend.kind == "union" and not _image_reuse.needs_preflight("remote")
    stages = []
    monkeypatch.setattr(_deploy_child, "_stages", lambda *a, **kw: stages.append(kw))
    _deploy_child.deploy(union, SRC, project="p", domain="d", ref="x", base_env={})
    assert [kw["dry_run"] for kw in stages] == [False]
    assert (
        _image_reuse.PLAN_ENV not in stages[0]["base_env"]
        and _image_reuse.ANSWERS_ENV not in stages[0]["base_env"]
    )


@pytest.mark.parametrize("name", ["SLOTS_CHILD", "FACTORY_CHILD", "APPS_CHILD"])
def test_every_child_imports_deploy_apps_after_init(name):
    """`_deploy_apps` binds `flyte.deploy` at import; `_INIT` installs the plan collector first."""
    script = getattr(_deploy, name)
    init = script.find(_deploy._INIT)
    assert init >= 0, f"{name} does not run _INIT"
    imports = [i for i in (script.find("import _deploy_apps"), script.find("_deploy_apps import")) if i >= 0]
    assert all(i > init for i in imports), f"{name} imports _deploy_apps before _INIT"
