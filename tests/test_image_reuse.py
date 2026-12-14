"""The reuse decision, the preflight's refusal, the record and the profile's registry (`_image_reuse`)."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any, cast

import flyte
import pytest

from flyte_agent_factory import (
    _deploy,
    _deployer,
    _image_inputs,
    _image_record,
    _image_reuse,
    _images,
    _profile,
    _profile_oss,
    _registry,
    _state_store,
)
from tests.conftest import TEST_PROFILE
from tests.test_oss_backend import EXAMPLE_OSS, _oss, _oss_text

PRESENT, ABSENT, UNKNOWN = _registry.Present(), _registry.Absent(), _registry.Unknown("HTTP 503")


@pytest.mark.parametrize(
    ("answer", "can_build", "expected"),
    [
        (PRESENT, True, "reuse"),
        (PRESENT, False, "reuse"),
        (ABSENT, True, "build"),
        (ABSENT, False, "fail"),
        (UNKNOWN, True, "fail"),
        (UNKNOWN, False, "fail"),
    ],
)
def test_the_reuse_decision(answer, can_build, expected):
    assert _image_reuse.decide(answer, can_build) == expected


def test_a_builder_can_build_by_what_the_machine_has(monkeypatch):
    monkeypatch.setattr(
        "flyte_agent_factory._image_reuse.shutil.which",
        lambda name: "/usr/bin/" + name if name == "podman" else None,
    )
    assert _image_reuse.can_build("remote")
    assert _image_reuse.can_build("local-podman")
    assert not _image_reuse.can_build("local")
    assert not _image_reuse.can_build("an-unknown-builder")


def test_only_the_remote_builder_is_left_to_flyte():
    assert [_image_reuse.needs_preflight(b) for b in ("remote", "local", "local-podman")] == [
        False,
        True,
        True,
    ]


# --- the profile's registry ---------------------------------------------------------------


def test_the_example_profile_sets_a_registry_that_is_not_a_literal_of_ours():
    profile = _profile.load(str(EXAMPLE_OSS))
    assert profile.backend.image_registry == "registry.example.com/flyte-images"
    assert _image_reuse.registry_env(profile) == {"FLYTE_IMAGE_REGISTRY": "registry.example.com/flyte-images"}


def test_a_profile_without_a_registry_or_on_the_remote_builder_gives_the_children_none():
    assert _image_reuse.registry_env(_oss(drop=("image_registry",))) == {}
    union = _profile.parse(TEST_PROFILE.read_text())
    assert _image_reuse.registry_env(union) == {}
    on_remote = _oss('image_builder = "remote"\n')
    assert _image_reuse.registry_env(on_remote) == {}


@pytest.mark.parametrize("bad", ["https://registry.example.com/x", "registry.example.com/x/", "a b", ""])
def test_a_registry_that_is_not_host_and_path_does_not_load(bad):
    with pytest.raises(_profile.ProfileError, match="image_registry"):
        _oss(f'image_registry = "{bad}"\n')


def test_the_deployer_and_a_hand_deploy_compute_the_same_uris(monkeypatch, tmp_path):
    """The deployer's child starts the SDK from the internal endpoint, a hand deploy from a config file."""
    profile = _oss(drop=("config",))
    for name, value in _image_reuse.registry_env(profile).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(flyte._initialize, "_init_config", None)
    flyte.init(endpoint="localhost:1", insecure=True, image_builder="local")
    in_pod = [_images.agent_image().uri, _images.agent_image(browser=True).uri, _images.browser_image().uri]
    monkeypatch.setattr(flyte._initialize, "_init_config", None)
    config = tmp_path / "config.yaml"
    config.write_text("admin:\n  endpoint: dns:///localhost:1\n  insecure: true\n")
    flyte.init_from_config(str(config), image_builder="local")
    by_hand = [_images.agent_image().uri, _images.agent_image(browser=True).uri, _images.browser_image().uri]
    assert in_pod == by_hand
    assert all(uri.startswith("registry.example.com/flyte-images/") for uri in in_pod)


def test_the_run_child_gives_every_deploy_child_the_registry(monkeypatch, tmp_path):
    seen = {}

    def run(argv, **kw):
        seen.update(kw["env"])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("flyte_agent_factory._deploy.subprocess.run", run)
    monkeypatch.setattr(
        "flyte_agent_factory._deploy._standards_bundle.stage_bundles",
        lambda *a, **kw: __import__("contextlib").nullcontext(),
    )
    _deploy._run_child(_oss(drop=("config",)), "pass", tmp_path, {}, dry_run=True)
    assert seen["FLYTE_IMAGE_REGISTRY"] == "registry.example.com/flyte-images"


def test_the_deploy_child_passes_the_builder_by_name_unless_a_preflight_ran(monkeypatch, tmp_path):
    profile = _oss()
    assert _image_reuse.child_builder(profile, {}) == "local"
    answers = tmp_path / "answers"
    answers.write_text(json.dumps({"r/x:1": True}))
    wrapped = _image_reuse.child_builder(profile, {_image_reuse.ANSWERS_ENV: str(answers)})
    assert isinstance(wrapped, _image_reuse.PreflightBuilder)


# --- the answering builder ----------------------------------------------------------------


async def test_the_checker_answers_from_the_preflight_and_never_raises():
    builder = _image_reuse.PreflightBuilder("local", {"r/x:1": True, "r/y:2": False})
    (checker,) = builder.get_checkers()
    assert await checker.image_exists("r/x", "1") == "r/x:1"
    assert await checker.image_exists("r/y", "2") is None
    # An image the plan did not list is absent, never "assumed to exist" as when a checker raises.
    assert await checker.image_exists("r/z", "3") is None


async def test_a_builder_that_cannot_build_says_so(monkeypatch):
    monkeypatch.setitem(_image_reuse.BUILDER_AVAILABLE, "local", lambda: False)
    image = flyte.Image.from_debian_base(name="x", python_version=(3, 12)).with_pip_packages("a")
    from flyte.errors import ImageBuildError

    with pytest.raises(ImageBuildError, match=re.escape(image.uri)):
        await _image_reuse.PreflightBuilder("local", {}).build_image(image)


# --- the refusal --------------------------------------------------------------------------


def _planned(name="agent", pip="a", uri_tag="t1"):
    breakdown = (("base: b", "1"), (f"pip: {pip}", "2"))
    return _image_reuse.PlannedImage("env-" + name, name, f"reg.example.com/x/{name}:{uri_tag}", breakdown)


def _verdict(planned, answer, can_build=False):
    return _image_reuse.Verdict(planned, answer, _image_reuse.decide(answer, can_build))


def test_nothing_to_refuse_when_every_image_is_reused_or_buildable():
    verdicts = [_verdict(_planned(), PRESENT), _verdict(_planned("b"), ABSENT, can_build=True)]
    assert _image_reuse.refusal(verdicts, {}) == ""


def test_the_refusal_names_the_image_its_uri_and_the_inputs_that_changed():
    last = {"agent": {"uri": "reg.example.com/x/agent:old", "breakdown": [["base: b", "1"], ["pip: a", "2"]]}}
    message = _image_reuse.refusal([_verdict(_planned(pip="a, b"), ABSENT)], last)
    assert "agent (reg.example.com/x/agent:t1)" in message
    assert "added pip: a, b; removed pip: a" in message
    assert "nothing was deployed" in message


def test_a_missing_image_with_no_input_change_is_said_to_have_been_removed():
    last = {"agent": {"uri": "u", "breakdown": [["base: b", "1"], ["pip: a", "2"]]}}
    assert "removed from the registry" in _image_reuse.refusal([_verdict(_planned(), ABSENT)], last)


def test_the_refusal_without_a_record_says_so_and_lists_the_inputs():
    message = _image_reuse.refusal([_verdict(_planned(), ABSENT)], {})
    assert "no earlier deploy of it is recorded; its inputs: base: b; pip: a" in message


def test_the_refusal_for_a_real_image_with_no_record_fits_what_the_tick_shows():
    image = _images.agent_image(browser=True)
    planned = _image_reuse.PlannedImage("env", "x", image.uri, tuple(_image_inputs.inputs_of(image)))
    message = _image_reuse.refusal([_verdict(planned, ABSENT)], {})
    shown = message[: _deployer._ERROR_SHOWN]
    # What failed and what to do lead, so the tick's excerpt has them however long the per-image detail is.
    assert "nothing was deployed: 1 image(s) are unusable (x)" in shown
    assert "ops/deploy_work.py" in shown and image.uri in shown
    assert "no earlier deploy of it is recorded; its inputs: base: " in message


def test_an_unknown_answer_is_a_lookup_failure_not_a_missing_image():
    message = _image_reuse.refusal(
        [_verdict(_planned(), _registry.Unknown("registry.example.com refused (HTTP 403)"))], {}
    )
    assert "could not prove it exists (registry.example.com refused (HTTP 403))" in message
    assert "cannot build" not in message


@pytest.mark.parametrize(
    "answer", [ABSENT, _registry.Unknown("registry.example.com refused the lookup (HTTP 403)")]
)
def test_a_refusal_is_never_taken_for_a_credential_failure(answer):
    assert _deployer._find_credential_fix(_image_reuse.refusal([_verdict(_planned(), answer)], {})) == ""


async def test_the_refusal_reaches_the_tick_through_the_run_failure():
    last = {"agent": {"uri": "u", "breakdown": [["base: b", "1"], ["pip: a", "2"]]}}
    error = f"deploy of abc failed: {_image_reuse.refusal([_verdict(_planned(pip='a, b'), ABSENT)], last)}"

    async def first_failure():
        return SimpleNamespace(error_message=error)

    shown = await _deployer._read_run_failure(
        cast(Any, SimpleNamespace(first_failure=SimpleNamespace(aio=first_failure)))
    )
    assert "agent (reg.example.com/x/agent:t1)" in shown and "added pip: a, b" in shown
    assert not shown.endswith("...")


# --- the record ---------------------------------------------------------------------------


class Store:
    def __init__(self, data=None, broken=False):
        self.files = dict(data or {})
        self.broken = broken

    def read(self, key, *, fresh=False):
        if self.broken:
            raise _state_store.StateError("no remote")
        return self.files.get(key)

    def write(self, changes, message):
        if self.broken:
            raise _state_store.StateError("no remote")
        self.files.update(changes)
        return True


def test_the_record_round_trips_what_was_deployed():
    store = Store()
    planned = [_planned("a", "x"), _planned("b", "y")]
    _image_record.write(store, planned)
    assert set(store.files) == {"deployer-images.json"}
    recorded = _image_record.read(store)
    assert recorded["a"]["uri"] == planned[0].uri
    assert (
        _image_inputs.diff(cast(Any, recorded["a"]["breakdown"]), planned[0].breakdown).describe()
        == "no input differs"
    )


@pytest.mark.parametrize("raw", [None, b"", b"not json", b'{"images": []}', b'{"other": 1}', b"[1]"])
def test_an_unreadable_record_is_an_empty_one(raw):
    assert _image_record.read(Store({"deployer-images.json": raw} if raw is not None else {})) == {}


def test_a_store_that_fails_never_fails_the_deploy(capsys):
    assert _image_record.read(Store(broken=True)) == {}
    _image_record.write(Store(broken=True), [_planned()])
    assert "image record not written" in capsys.readouterr().err


def test_the_record_lives_on_the_deployers_state_branch(monkeypatch):
    seen = []
    monkeypatch.setattr(_state_store, "git_store", lambda remote, branch: seen.append((remote, branch)))
    profile = _oss()
    _image_record.open_store(profile)
    assert seen == [(profile.repo, _state_store.default_branch("my-agents", "development"))]


def test_the_oss_example_text_is_what_these_tests_load():
    assert _oss_text().count("image_registry") == 1
    assert _profile_oss.builder(_oss().backend) == "local"
