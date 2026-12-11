"""The one parser of `AGENT_FACTORY_LANE_CONCURRENCY`, for the launcher, the deadline and the profile."""

from __future__ import annotations

from pathlib import Path

import pytest

from flyte_agent_factory import _capacity


@pytest.mark.parametrize(("text", "cap"), [("1", 1), ("2", 2), ("12", 12), ("007", 7), ("", None)])
def test_a_whole_number_of_one_or_more_is_the_cap_and_empty_is_unset(text: str, cap: int | None) -> None:
    assert _capacity.parse_lane_concurrency(text) == cap


@pytest.mark.parametrize("text", ["abc", "1.5", "0", "00", "-1", "+2", " 2", "2 ", "١", "²", "1e3", " "])
def test_anything_else_is_refused_naming_the_variable_and_what_it_must_be(text: str) -> None:
    with pytest.raises(_capacity.LaneConcurrencyError) as error:
        _capacity.parse_lane_concurrency(text)
    assert isinstance(error.value, ValueError)
    assert "AGENT_FACTORY_LANE_CONCURRENCY" in str(error.value)
    assert "a whole number, 1 or more" in str(error.value)
    assert not _capacity.is_valid_lane_concurrency(text)


@pytest.mark.parametrize("text", ["abc", "1.5", "0", "-1", "١", " 2"])
def test_an_invalid_cap_leaves_the_suite_timeout_unscaled(tmp_path: Path, text: str) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text("def test_a(): pass\n")
    env = {"AGENT_FACTORY_LANE_CONCURRENCY": text}
    assert _capacity.scale_suite_timeout(tmp_path, env, 1200, 100) == 1200


def test_a_valid_cap_scales_the_suite_timeout(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    for name in "abcd":
        (tmp_path / f"tests/test_{name}.py").write_text("def test_a(): pass\n")
    env = {"AGENT_FACTORY_LANE_CONCURRENCY": "1", "AGENT_FACTORY_LANE_MAX_SHARDS": "8"}
    assert _capacity.scale_suite_timeout(tmp_path, env, 1200, 100) > 1200
