"""The seal pod probe's evidence names the commit it ran, or is not written (`ops/probes/seal_pod.py`)."""

from __future__ import annotations

import importlib
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

PROBES = Path(__file__).resolve().parents[1] / "ops/probes"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def seal_pod(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The probe script, imported the way it runs: its directory on the path, for its sibling script."""
    monkeypatch.syspath_prepend(str(PROBES))
    return importlib.import_module("seal_pod")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seal_pod: ModuleType) -> Path:
    """A git repo laid out like the project, with one commit, standing in for `seal_pod.ROOT`."""
    (tmp_path / "src/flyte_agent_factory").mkdir(parents=True)
    (tmp_path / "ops/probes").mkdir(parents=True)
    (tmp_path / "src/flyte_agent_factory/_seal_role.py").write_text("x = 1\n")
    (tmp_path / "ops/probes/seal_pod.py").write_text("x = 1\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    monkeypatch.setattr(seal_pod, "ROOT", tmp_path)
    return tmp_path


def test_a_clean_tree_has_a_commit_and_nothing_dirty(repo, seal_pod):
    assert len(seal_pod._read_commit()) == 40
    assert seal_pod._read_dirty_status() == ""


@pytest.mark.parametrize("path", ["src/flyte_agent_factory/_seal_role.py", "ops/probes/seal_pod.py"])
def test_write_evidence_refuses_a_dirty_tree(repo, seal_pod, capsys, monkeypatch, path):
    # The image check comes first; set it here so the test reaches the dirty-tree check on any host.
    monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", "example.invalid/slot:stand-in")
    (repo / path).write_text("x = 2\n")
    assert seal_pod.main(["--write-evidence"]) == 2
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and "uncommitted" in err


def test_other_changes_do_not_block_the_evidence(repo, seal_pod):
    (repo / "README.md").write_text("notes\n")
    assert seal_pod._read_dirty_status() == ""


def test_commit_raises_where_there_is_no_commit(tmp_path, monkeypatch, seal_pod):
    _git(tmp_path, "init", "-q")  # no commit: `rev-parse HEAD` fails
    monkeypatch.setattr(seal_pod, "ROOT", tmp_path)
    with pytest.raises(subprocess.CalledProcessError):
        seal_pod._read_commit()


async def test_the_shape_probe_reads_the_ids_in_process_without_a_child(monkeypatch):
    """`seal_pod_shape.inspect_pod` reports uid/gid without running `id`: no child process to time-bound."""
    import json
    import os

    monkeypatch.syspath_prepend(str(PROBES))
    shape = importlib.import_module("seal_pod_shape")

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("inspect_pod started a child process")

    monkeypatch.setattr(subprocess, "run", refuse)
    report = json.loads(await shape.inspect_pod.func())
    assert f"uid={os.getuid()}" in report["id"] and f"gid={os.getgid()}" in report["id"]


def _fake_probe_for_a_not_enforced_cluster(seal_pod, monkeypatch):
    """Run `seal_pod.run` against a cluster whose pods all connect, with no pod launched."""
    from flyte_agent_factory import _seal_probe, _seal_selfcheck

    async def connected(*args: object) -> str:
        return "connected"

    reason = "the labelled pod reached 1.1.1.1:443"
    result = _seal_probe.Result(verdict="not-enforced", reason=reason, checked_at=0.0)

    class FakeProbe:
        def __init__(self, launcher: object) -> None:
            pass

        async def get_verdict(self, timeline: object, force: bool) -> _seal_probe.Result:
            return result

        async def require(self, timeline: object) -> None:
            raise _seal_selfcheck.SealUnavailable(reason)

        def read_last_report(self) -> dict[str, str]:
            return {"verdict": "not-enforced", "reason": reason}

    monkeypatch.setattr(seal_pod, "submit", connected)
    monkeypatch.setattr(seal_pod._seal_probe, "SealProbe", FakeProbe)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "restored-by-monkeypatch")  # `run` plants a canary


async def test_a_not_enforced_run_still_checks_the_spec_is_admissible(seal_pod, monkeypatch):
    _fake_probe_for_a_not_enforced_cluster(seal_pod, monkeypatch)
    checks: list[dict[str, Any]] = []
    await seal_pod.run(checks)
    row = [c for c in checks if c["name"] == "L4 the pod spec is admissible (PSS baseline)"]
    assert len(row) == 1 and row[0]["ok"] is True


async def test_a_not_enforced_run_reports_an_inadmissible_spec(seal_pod, monkeypatch):
    _fake_probe_for_a_not_enforced_cluster(seal_pod, monkeypatch)
    monkeypatch.setattr(seal_pod._seal_pod_spec, "admissible", lambda spec, shape: ["hostPath volume"])
    checks: list[dict[str, Any]] = []
    await seal_pod.run(checks)
    row = [c for c in checks if c["name"] == "L4 the pod spec is admissible (PSS baseline)"]
    assert len(row) == 1 and row[0]["ok"] is False and "hostPath" in row[0]["detail"]


async def test_each_run_submits_its_ground_truth_with_inputs_of_its_own(seal_pod, monkeypatch):
    """A child action is named from its inputs, so equal inputs in one Flyte run reuse the first run's action.

    Two invocations of the script in one run (a rerun, or the gate's checks after the author's) must not read
    back, or wait on, an earlier invocation's connects: each submits them with a fresh nonce.
    """
    _fake_probe_for_a_not_enforced_cluster(seal_pod, monkeypatch)
    submitted: list[tuple[object, tuple[object, ...]]] = []

    async def record(task: object, *args: object) -> str:
        submitted.append((task, args))
        return "connected"

    monkeypatch.setattr(seal_pod, "submit", record)
    first = await seal_pod.run([])
    second = await seal_pod.run([])
    connects = (seal_pod.connect_from_labelled_pod, seal_pod.connect_from_control_pod)
    inputs = [args for task, args in submitted if task in connects]
    assert len(inputs) == 4 and all(len(args) == 1 and args[0] for args in inputs)
    assert inputs[0] == inputs[1] == (first["ground_truth"]["nonce"],)
    assert inputs[2] == inputs[3] == (second["ground_truth"]["nonce"],)
    assert inputs[0] != inputs[2]


@pytest.mark.parametrize("script", ["seal_pod", "seal_pod_shape"])
@pytest.mark.parametrize("image", [None, ""])
def test_a_probe_without_the_slot_image_refuses_before_it_touches_the_cluster(
    monkeypatch, capsys, script, image
):
    if image is None:
        monkeypatch.delenv("FLYTE_INTERNAL_IMAGE", raising=False)
    else:
        monkeypatch.setenv("FLYTE_INTERNAL_IMAGE", image)
    monkeypatch.syspath_prepend(str(PROBES))
    probe = importlib.import_module(script)  # importing without the variable must be safe

    def attach() -> None:
        raise AssertionError("the probe attached to the cluster without an image")

    monkeypatch.setattr(probe.child, "attach", attach)
    assert probe.main([]) == 2
    err = capsys.readouterr().err
    assert "FLYTE_INTERNAL_IMAGE" in err


@pytest.mark.parametrize(
    ("image", "recorded"),
    [
        ("docker.io/someone/agent-factory-browser:abc123", "docker.io/<owner>/agent-factory-browser:abc123"),
        ("ghcr.io/org/team/agent-factory:abc", "ghcr.io/<owner>/agent-factory:abc"),
        ("someone/agent-factory:abc", "<owner>/agent-factory:abc"),
        ("localhost:5000/agent-factory:abc", "localhost:5000/agent-factory:abc"),
        ("agent-factory:abc", "agent-factory:abc"),
        (None, None),
    ],
)
def test_evidence_records_the_image_without_its_registry_owner(seal_pod, image, recorded):
    import seal_pod_shape  # type: ignore[import-not-found]  # a sibling script, on the path via `seal_pod`

    assert seal_pod_shape.shareable_image(image) == recorded


@pytest.mark.parametrize("name", ["seal-pod.json", "seal-pod-shape.json"])
def test_committed_evidence_names_no_registry_owner(name):
    import json

    evidence = json.loads((PROBES.parents[1] / "docs/test-lanes-evidence" / name).read_text())
    image = evidence["image"]
    assert image.split("/")[1] == "<owner>", image
