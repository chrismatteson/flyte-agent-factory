"""The profile's `[compute]` table: what it accepts, what it refuses by name, and that it is optional."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from flyte_agent_factory import _profile, _profile_compute, _profile_oss
from tests import compute_profiles
from tests.conftest import TEST_PROFILE

PROFILES = Path(__file__).resolve().parent.parent / "profiles"
BASE = TEST_PROFILE.read_text()


def parse(fragment: str, **kwargs: bool) -> _profile.Profile:
    return _profile.parse(BASE + "\n" + fragment, "test.toml", **kwargs)


def pool(**keys: str) -> str:
    return '[compute]\n[[compute.pools]]\nname = "p"\nspot = true\n' + "".join(
        f"{k} = {v}\n" for k, v in keys.items()
    )


def test_a_full_table_parses_into_frozen_dataclasses():
    compute = parse(compute_profiles.GKE_LIKE).compute
    [gpu] = compute.pools
    assert compute.project_gpu_hours == 4.0 and compute.is_declared
    assert (gpu.name, gpu.spot, gpu.accelerator, gpu.gpus, gpu.cpu, gpu.memory) == (
        "gpu-l4-spot",
        True,
        "L4",
        1,
        4,
        "15Gi",
    )
    assert gpu.taints == (_profile_compute.Taint("nvidia.com/gpu", "present", "NoSchedule"),)
    assert gpu.scale_from_zero and gpu.startup_s == 600
    with pytest.raises(AttributeError):
        gpu.spot = False  # type: ignore[misc]


def test_a_cpu_pool_has_no_accelerator_and_no_gpus():
    [cpu, *_] = compute_profiles.compute("cpu").pools
    assert (cpu.accelerator, cpu.gpus) == ("", 0)


def test_gpu_pools_are_spot_first_then_by_name_and_can_be_filtered():
    compute = compute_profiles.compute("union")
    assert [p.name for p in compute.list_gpu_pools()] == ["gpu-big", "gpu-t4"]
    assert [p.name for p in compute.list_gpu_pools("T4")] == ["gpu-t4"]
    mixed = _profile_compute.parse(
        {
            "pools": [
                {"name": "b", "spot": False, "accelerator": "T4", "gpus": 1},
                {"name": "z", "spot": True, "accelerator": "T4", "gpus": 1},
            ]
        }
    )
    assert [p.name for p in mixed.list_gpu_pools()] == ["z", "b"]


def test_without_the_section_the_cluster_is_undeclared():
    compute = parse("").compute
    assert compute == _profile_compute.Compute() and not compute.is_declared
    assert compute.project_gpu_hours == 0
    assert not parse("[compute]\n").compute.is_declared  # present but no pools: the same


@pytest.mark.parametrize("hours", ["-1", "true", '"4"', "inf", "nan"])
def test_project_gpu_hours_is_a_finite_number_of_zero_or_more(hours):
    with pytest.raises(_profile.ProfileError, match=r"\[compute\] project_gpu_hours"):
        parse(f"[compute]\nproject_gpu_hours = {hours}\n")


def test_project_gpu_hours_takes_a_fraction():
    assert parse("[compute]\nproject_gpu_hours = 0.5\n").compute.project_gpu_hours == 0.5


@pytest.mark.parametrize(
    ("keys", "message"),
    [
        ({"colour": '"red"'}, r"\[compute\.pools\] p: unknown key colour"),
        ({"accelerator": "4"}, "p: accelerator must be a non-empty string"),
        ({"accelerator": '"Z9"', "gpus": "1"}, "p: accelerator: Invalid GPU type: Z9"),
        ({"gpus": "1"}, "p: gpus needs accelerator"),
        ({"accelerator": '"T4"'}, "p: gpus is required with accelerator"),
        ({"accelerator": '"T4"', "gpus": "0"}, "p: gpus must be a whole number, 1 or more"),
        ({"accelerator": '"T4"', "gpus": "true"}, "p: gpus must be a whole number"),
        ({"cpu": "0"}, "p: cpu must be a whole number, 1 or more"),
        ({"cpu": '"4"'}, "p: cpu must be a whole number"),
        ({"memory": "15"}, "p: memory must be a Kubernetes quantity"),
        ({"memory": '"lots"'}, "p: memory must be a Kubernetes quantity"),
        ({"taints": '"x"'}, "p: taints must be a list"),
        ({"taints": '["nvidia.com/gpu"]'}, "p: taints must be"),
        ({"taints": '["k=v:Sometimes"]'}, "p: taints must be"),
        ({"taints": "[1]"}, "p: taints must be"),
        ({"scale_from_zero": '"yes"'}, "p: scale_from_zero must be true or false"),
        ({"startup_s": "-1", "scale_from_zero": "true"}, "p: startup_s must be a whole number, 0 or more"),
        ({"startup_s": "60"}, "p: startup_s needs scale_from_zero = true"),
        ({"startup_s": "6.5", "scale_from_zero": "true"}, "p: startup_s must be a whole number"),
    ],
)
def test_a_bad_pool_key_is_refused_by_name(keys, message):
    with pytest.raises(_profile.ProfileError, match=message):
        parse(pool(**keys))


def test_a_pool_needs_a_name_and_spot_and_names_are_unique():
    with pytest.raises(_profile.ProfileError, match="name must be a non-empty string"):
        parse("[compute]\n[[compute.pools]]\nspot = true\n")
    with pytest.raises(_profile.ProfileError, match="spot is required"):
        parse('[compute]\n[[compute.pools]]\nname = "p"\n')
    with pytest.raises(_profile.ProfileError, match="p: spot must be true or false"):
        parse('[compute]\n[[compute.pools]]\nname = "p"\nspot = "yes"\n')
    with pytest.raises(_profile.ProfileError, match="name must be unique"):
        parse(pool() + '[[compute.pools]]\nname = "p"\nspot = false\n')


def test_unknown_and_mistyped_compute_keys_are_refused():
    with pytest.raises(_profile.ProfileError, match=r"\[compute\] gpus_hours"):
        parse("[compute]\ngpus_hours = 1\n")
    with pytest.raises(_profile.ProfileError, match=r"\[compute\] pools must be an array"):
        parse('[compute]\npools = "x"\n')
    with pytest.raises(_profile.ProfileError, match=r"\[compute\] must be a table"):
        _profile.parse('compute = "x"\n' + BASE, "test.toml")  # a top-level key goes before any table


def test_the_deployer_that_tolerates_unknown_keys_accepts_the_section():
    assert parse(compute_profiles.GKE_LIKE, tolerate_unknown=True).compute.is_declared


def test_a_release_that_predates_the_section_tolerates_it_as_an_unknown_key(monkeypatch, capsys):
    """The deployer is the previous release: `compute` is one more top-level key it may let through."""
    text = BASE + "\n" + compute_profiles.GKE_LIKE
    data = tomllib.loads(text)
    known_then = set(data) - {"compute"}
    assert set(data) - known_then == {"compute"}  # the only key such a release would have to tolerate
    assert _profile.parse(text, "t.toml", tolerate_unknown=True).compute.is_declared


@pytest.mark.parametrize("name", ["example.toml", "oss-example.toml"])
def test_the_example_profiles_carry_a_compute_block_that_parses_uncommented(name):
    lines = (PROFILES / name).read_text().splitlines()
    start = lines.index("# [compute]")
    block = []
    for line in lines[start:]:
        if not line.strip():
            break
        block.append(re.sub(r"^# ?", "", line))
    compute = _profile_compute.parse(tomllib.loads("\n".join(block))["compute"])
    assert compute.is_declared and compute.list_gpu_pools()


def test_the_readme_documents_every_compute_key():
    readme = (PROFILES / "README.md").read_text()
    for key in ("project_gpu_hours", *_profile_compute._POOL_KEYS):
        assert re.search(
            rf"`\[\[?compute[^`]*`[^|]*`{key}`|`\[\[?compute\.?(pools)?\]*` `[^|]*{key}", readme
        ), key


def test_the_allowance_is_read_from_the_profile():
    assert _profile_compute.read_allowance(None) == 0.0
    assert _profile_compute.read_allowance(parse(compute_profiles.GKE_LIKE)) == 4.0
    assert _profile_compute.read_allowance(parse("")) == 0.0


@pytest.mark.parametrize(
    ("kind", "builder", "expected"),
    [
        ("union", "", True),
        ("union", "local", True),
        ("oss", "", False),
        ("oss", "local", False),
        ("oss", "remote", True),
    ],
)
def test_a_remote_builder_is_a_unions_or_an_explicit_one(kind, builder, expected):
    backend = _profile.Backend(kind=kind, endpoint="e", project="p", domain="d", image_builder=builder)
    assert _profile_oss.has_remote_builder(backend) is expected


# --- C3: what is written into the snippet must be a plain token --------------------------------------------


@pytest.mark.parametrize(
    ("pool", "message"),
    [
        ({"name": 'a"\nimport os'}, r"entry 1: name must be letters"),
        ({"name": "a b"}, r"entry 1: name must be letters"),
        ({"accelerator": 'T4"', "gpus": 1}, r"p: accelerator must be letters"),
        ({"taints": ['k=v"x:NoSchedule']}, r"p: taints must be"),
        ({"taints": ["k\n=v:NoSchedule"]}, r"p: taints must be"),
        ({"taints": ['k"=v:NoSchedule']}, r"p: taints must be"),
        ({"taints": ["k=v:NoSchedule\n"]}, r"p: taints must be"),
        ({"taints": ["k=v:Whenever"]}, r"p: taints must be .* Effect one of NoSchedule"),
    ],
)
def test_a_name_device_or_taint_that_is_not_a_plain_token_is_refused_naming_the_key(pool, message):
    name = pool.get("name", "p")
    with pytest.raises(_profile_compute.ComputeError, match=message):
        _profile_compute.parse({"pools": [{"name": name, "spot": False, **pool}]})


def test_every_accepted_fixture_renders_a_snippet_python_can_parse():
    import ast

    from flyte_agent_factory import _compute_note

    for name in compute_profiles.TABLES:
        snippet = _compute_note.render_gpu_snippet(compute_profiles.compute(name))
        ast.parse(snippet)
    ast.parse(_compute_note.render_gpu_snippet(_profile_compute.Compute()))


def test_the_readme_row_for_gpu_hours_names_the_gpu_request_not_an_ask():
    readme = (PROFILES / "README.md").read_text()
    row = next(line for line in readme.splitlines() if line.startswith("| `[compute]` `project_gpu_hours`"))
    assert "gpu-request --hours N" in row
    assert "not a grant" in row
    assert "ask-human --approve" not in row
