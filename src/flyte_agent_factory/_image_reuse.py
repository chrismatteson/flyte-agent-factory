"""Deploy with the images that are already in the registry, and build only the ones that are not.

Most deploys change code, which ships as a code bundle, and no image input. The factory on OSS Flyte deploys
itself from a pod that has no docker and no registry to push to, so an image it does not have it cannot make:
it must find that out before it deploys anything, and say which image and which input.

How a deploy by the deployer (`_deploy_child.deploy`) runs, for a builder other than Union's `remote`
(Union's own checker is authoritative there and nothing here applies):

1. Plan: each deploy child runs as a dry run in which `flyte.deploy` only lists the images its environments
   would use (`install_plan_collector`, switched on by `PLAN_ENV`). Nothing is built or deployed.
2. Check: the registry says whether each URI is in it (`_registry`), `decide` turns that and `can_build`
   into reuse, build or fail, and one failure refuses the whole deploy (`refusal`) before any stage runs.
3. Deploy: the children run for real with a `PreflightBuilder` as the SDK's image builder. Its checker
   answers from step 2, never from a lookup of its own (a checker that cannot tell makes the SDK assume the
   image exists), and its `build_image` builds only where `can_build`, else raises the same clear error.

A hand deploy (`ops/deploy_work.py`, `ops/deploy_factory.py`) runs the children without PLAN_ENV and
ANSWERS_ENV, so it is the SDK's own builder with the profile's registry (`registry_env`): the URIs it pushes
are the ones a deployer computes.

The seam for another builder (an in-cluster one, say): add its name to `_profile_oss.IMAGE_BUILDERS`, its
availability to `BUILDER_AVAILABLE`, and make `inner_builder` return it. Nothing else here knows a builder.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import flyte

from flyte_agent_factory import _image_inputs, _profile_oss, _registry

if TYPE_CHECKING:
    from flyte._build import ImageBuild
    from flyte._internal.imagebuild.image_builder import ImageBuilder, ImageChecker

    from flyte_agent_factory import _profile

#: The deploy children append the images they would use to this file (JSON lines) instead of deploying.
PLAN_ENV = "AGENT_FACTORY_IMAGE_PLAN"
#: The file (JSON, URI -> in the registry) the deploy children's builder answers from.
ANSWERS_ENV = "AGENT_FACTORY_IMAGE_ANSWERS"
#: Where the SDK reads the registry images are pushed to and named for (`ImageConfig`), over a config file's.
REGISTRY_ENV = "FLYTE_IMAGE_REGISTRY"

Decision = Literal["reuse", "build", "fail"]
#: How many inputs an image with no record names in the refusal (the run's error carries all of it).
_LISTED_INPUTS = 40

#: Whether this machine can run each builder. The seam for a new builder (module docstring).
BUILDER_AVAILABLE: dict[str, Callable[[], bool]] = {
    "remote": lambda: True,
    "local": lambda: shutil.which("docker") is not None,
    "local-podman": lambda: shutil.which("podman") is not None,
}


def can_build(builder: str) -> bool:
    """Return whether this deployer can build with `builder`: `remote` always, the others with their CLI."""
    return BUILDER_AVAILABLE.get(builder, lambda: False)()


def inner_builder(builder: str) -> ImageBuilder:
    """Return the SDK's builder named `builder`; where an in-cluster builder would be returned (the seam)."""
    from flyte._internal.imagebuild.image_builder import ImageBuildEngine

    return ImageBuildEngine._get_builder(builder)


def needs_preflight(builder: str) -> bool:
    """Return whether the deployer checks the registry itself: not on Union's remote builder."""
    return builder != "remote"


def registry_env(profile: _profile.Profile) -> dict[str, str]:
    """Return the environment that gives a deploy child the profile's push registry, none for `remote`.

    The same for the deployer and a hand deploy, so both name an image alike. An environment variable
    rather than an `init` argument because a hand deploy initialises from a config file
    (`init_from_config` takes no registry) and the SDK reads this variable on both paths.
    """
    registry = profile.backend.image_registry
    if registry and needs_preflight(_profile_oss.builder(profile.backend)):
        return {REGISTRY_ENV: registry}
    return {}


def decide(answer: _registry.Answer, can_build: bool) -> Decision:
    """Return what to do with an image the registry gave `answer` for.

    Present: reuse it. Absent: build it where this deployer can, else fail. Unknown: fail, even where it
    could build, because building what may exist overwrites it with a different build of the same inputs and
    hides a registry the deployer cannot read.
    """
    if isinstance(answer, _registry.Present):
        return "reuse"
    if isinstance(answer, _registry.Absent):
        return "build" if can_build else "fail"
    return "fail"


@dataclass(frozen=True)
class PlannedImage:
    """An image an environment would use: its environment, the image's name and URI, and its inputs."""

    env: str
    name: str
    uri: str
    breakdown: tuple[_image_inputs.Input, ...]

    def to_json(self) -> str:
        return json.dumps({"env": self.env, "name": self.name, "uri": self.uri, "breakdown": self.breakdown})

    @classmethod
    def from_json(cls, line: str) -> PlannedImage:
        data = json.loads(line)
        return cls(
            data["env"], data["name"], data["uri"], tuple((str(k), str(v)) for k, v in data["breakdown"])
        )


def planned_images(envs: tuple[flyte.Environment, ...]) -> list[PlannedImage]:
    """Return the images `flyte.deploy(*envs)` would check or build, each once per environment."""
    from flyte._deploy import plan_deploy
    from flyte._internal.imagebuild.image_builder import ImageBuildEngine

    found: dict[str, PlannedImage] = {}
    for plan in plan_deploy(*envs):
        for env in plan.envs.values():
            image = env.image
            if (
                env.name in found
                or not isinstance(image, flyte.Image)
                or not ImageBuildEngine._needs_check(image)
            ):
                continue
            found[env.name] = PlannedImage(
                env.name, str(image.name), image.uri, tuple(_image_inputs.inputs_of(image))
            )
    return list(found.values())


def install_plan_collector(path: Path) -> None:
    """Replace `flyte.deploy` with a function that appends the images it was asked to deploy to `path`."""

    def collect(*envs: flyte.Environment, **_: object) -> list[object]:
        with path.open("a") as out:
            out.writelines(image.to_json() + "\n" for image in planned_images(envs))
        return []

    # `_deploy_apps` binds `flyte.deploy` as a default argument when it is imported, so a child must import it
    # only after `_INIT` installs this, or its apps' images would be missing from the plan
    # (tests/test_image_reuse_deploy.py::test_every_child_imports_deploy_apps_after_init guards that).
    vars(flyte)["deploy"] = collect


def read_plan(path: Path) -> list[PlannedImage]:
    """Return the images the plan children listed: each environment once, in the order found."""
    lines = path.read_text().splitlines() if path.is_file() else []
    found = {image.env: image for image in map(PlannedImage.from_json, lines)}
    return list(found.values())


@dataclass(frozen=True)
class Verdict:
    image: PlannedImage
    answer: _registry.Answer
    decision: Decision


def check(planned: list[PlannedImage], client: _registry.RegistryClient, buildable: bool) -> list[Verdict]:
    """Ask the registry about each distinct URI once and decide for every planned image."""
    answers = {uri: client.exists(uri) for uri in dict.fromkeys(image.uri for image in planned)}
    return [Verdict(image, answers[image.uri], decide(answers[image.uri], buildable)) for image in planned]


def _inputs_note(image: PlannedImage, record: Mapping[str, Mapping[str, object]]) -> str:
    last = record.get(image.name)
    if not last:
        labels = [label for label, _ in image.breakdown]
        shown = "; ".join(label[:60] for label in labels[:_LISTED_INPUTS])
        more = f"; and {len(labels) - _LISTED_INPUTS} more" if len(labels) > _LISTED_INPUTS else ""
        return f"no earlier deploy of it is recorded; its inputs: {shown}{more}"
    recorded = last.get("breakdown")
    changes = _image_inputs.diff(
        [(str(k), str(v)) for k, v in recorded] if isinstance(recorded, list) else [], image.breakdown
    )
    if not changes:
        return "no input changed since the last deploy, so it was removed from the registry"
    return f"inputs changed since the last deploy: {changes.describe()}"


def refusal(verdicts: list[Verdict], record: Mapping[str, Mapping[str, object]]) -> str:
    """Return why the deploy must not start, "" when every image is reused or buildable.

    Worded so that it cannot be taken for a credential failure (`_deployer._find_credential_fix`): nothing
    here is the deployer's credentials, and the owner's next step is a deploy by hand.
    """
    failed = [v for v in verdicts if v.decision == "fail"]
    if not failed:
        return ""
    lines = []
    for verdict in failed:
        image = verdict.image
        if isinstance(verdict.answer, _registry.Unknown):
            why = f"the registry lookup could not prove it exists ({verdict.answer.reason})"
        else:
            why = f"not in the registry, and this deployer cannot build images; {_inputs_note(image, record)}"
        lines.append(f"{image.name} ({image.uri}): {why}")
    # The tick repeats only the start of a run's error (`_deployer._ERROR_SHOWN`): what failed and what to do
    # come first, the per-image detail after.
    names = ", ".join(dict.fromkeys(v.image.name for v in failed))
    return (
        f"nothing was deployed: {len(failed)} image(s) are unusable ({names}). Build them by a hand deploy "
        "(ops/deploy_work.py, ops/deploy_factory.py); a deploy of code alone needs no build. Details: "
        + " | ".join(lines)
    )


def cannot_build_message(uri: str) -> str:
    return f"image {uri} is not in the registry and this deployer cannot build images"


def _answering_checker(answers: Mapping[str, bool]) -> type[ImageChecker]:
    """Return an SDK image checker that answers from `answers` (URI -> present) and never raises.

    An image the plan did not list is "absent": raising would make the SDK assume it exists.
    """

    class PreflightChecker:
        @classmethod
        async def image_exists(
            cls, repository: str, tag: str, arch: tuple[str, ...] = ("linux/amd64",)
        ) -> str | None:
            uri = f"{repository}:{tag}"
            return uri if answers.get(uri) else None

    return PreflightChecker


class PreflightBuilder:
    """The SDK image builder of a deploy child after the preflight: it knows the registry's answers."""

    def __init__(self, builder: str, answers: Mapping[str, bool]) -> None:
        self._builder = builder
        self._answers = answers

    def get_checkers(self) -> list[type[ImageChecker]]:
        return [_answering_checker(self._answers)]

    async def build_image(
        self, image: flyte.Image, dry_run: bool = False, wait: bool = True, force: bool = False
    ) -> ImageBuild:
        if not can_build(self._builder):
            from flyte.errors import ImageBuildError

            raise ImageBuildError(cannot_build_message(image.uri))
        return await inner_builder(self._builder).build_image(image, dry_run=dry_run, wait=wait, force=force)


def write_answers(path: Path, verdicts: list[Verdict]) -> None:
    path.write_text(json.dumps({v.image.uri: isinstance(v.answer, _registry.Present) for v in verdicts}))


def child_builder(profile: _profile.Profile, environ: Mapping[str, str]) -> str | PreflightBuilder:
    """Return the image builder a deploy child gives `flyte.init`, after setting up its preflight role.

    A plan child (PLAN_ENV) only lists images. A deploy after a preflight (ANSWERS_ENV) gets the wrapper. Any
    other child, a hand deploy's, gets the profile's builder by name, as before.
    """
    builder = _profile_oss.builder(profile.backend)
    if plan := environ.get(PLAN_ENV):
        install_plan_collector(Path(plan))
    if answers := environ.get(ANSWERS_ENV):
        return PreflightBuilder(builder, json.loads(Path(answers).read_text()))
    return builder
