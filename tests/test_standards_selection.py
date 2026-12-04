"""A brief's `Standards:` line selects the project's tagged standards files; untagged files always apply."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from flyte_agent_factory import (
    _gate_tests,
    _gates,
    _pre_review,
    _profile,
    _session_config,
    _standards,
    _standards_select,
    _timeline,
)
from tests._standards import FILES

ALL = ("engineering", "security", "ux")
TERRAFORM = (
    "# terraform\n\napplies: terraform\n\n## TF-1 SHOULD\nWhy: x.\n\nCheck: y.\n\nEnforced: judgement\n"
)
CONFIG = _standards.Standards(include=(*ALL, "terraform"), languages=())
CAPTURED = {
    **{f"{n}.md": FILES[f"{n}.md"] for n in ALL},
    "brand.md": FILES["brand.md"],
    "terraform.md": TERRAFORM,
}


def select(tmp_path, *chosen: str) -> dict[str, str]:
    return _standards.select(CAPTURED, CONFIG, tmp_path, chosen=chosen)


def test_ux_is_human_facing_and_brand_is_implicitly_so():
    assert "human-facing" in _standards_select.read_tags("ux.md", FILES["ux.md"])
    assert _standards_select.read_tags("brand.md", "# brand\n") == {"human-facing"}
    assert _standards_select.read_tags("engineering.md", FILES["engineering.md"]) == frozenset()
    assert _standards._is_human_facing("ux.md", FILES["ux.md"])
    assert not _standards._is_human_facing("engineering.md", FILES["engineering.md"])


def test_an_applies_line_lists_several_tags_case_insensitively_and_only_before_the_first_rule():
    text = "# x\n\nApplies: Human-Facing , terraform\n\n## A-1 MUST\nbody\napplies: ignored\n"
    assert _standards_select.read_tags("x.md", text) == {"human-facing", "terraform"}


def test_a_multi_tag_file_is_human_facing_still():
    text = "# x\n\napplies: human-facing, terraform\n\n## A-1 MUST\nbody\n"
    assert _standards._is_human_facing("x.md", text)
    assert [r.human_facing for r in _standards.rules({"x.md": text})] == [True]


def test_no_line_selects_what_it_always_did(tmp_path):
    assert select(tmp_path) == _standards.select(CAPTURED, CONFIG, tmp_path)
    assert {"engineering.md", "security.md", "ux.md", "brand.md", "terraform.md"} <= set(select(tmp_path))


def test_base_keeps_only_the_untagged_files(tmp_path):
    selected = select(tmp_path, "base")
    assert {"engineering.md", "security.md"} <= set(selected)
    assert not {"ux.md", "brand.md", "terraform.md"} & set(selected)


def test_a_tag_selects_the_files_that_carry_it(tmp_path):
    selected = select(tmp_path, "human-facing")
    assert {"engineering.md", "security.md", "ux.md", "brand.md"} <= set(selected)
    assert "terraform.md" not in selected


def test_a_stem_selects_that_file_alone(tmp_path):
    selected = select(tmp_path, "ux")
    assert "ux.md" in selected and "brand.md" not in selected and "terraform.md" not in selected
    assert {"engineering.md", "security.md"} <= set(selected)


def test_names_are_case_insensitive_and_combine(tmp_path):
    selected = select(tmp_path, *_standards_select.parse_standards_line("Standards: Base, TERRAFORM\n"))
    assert "terraform.md" in selected and "ux.md" not in selected


def test_a_brief_cannot_drop_engineering_security_or_a_language_pack(tmp_path):
    files = {**CAPTURED, "languages/python.md": "# python\n\ndetect: *.py\n"}
    config = replace(CONFIG, languages=("python",))
    selected = _standards.select(files, config, tmp_path, chosen=("terraform",))
    assert {"engineering.md", "security.md", "languages/python.md"} <= set(selected)


def test_every_unknown_name_is_reported_not_just_the_first(tmp_path):
    with pytest.raises(ValueError, match=r"unknown names 'ruby', 'cobol'; known: base"):
        select(tmp_path, "ruby", "base", "cobol")


def test_an_unknown_name_is_an_error_that_lists_the_valid_ones(tmp_path):
    with pytest.raises(ValueError, match=r"^\[standards\] Standards: unknown name 'ruby'; known: base, .*ux"):
        select(tmp_path, "base", "ruby")


def test_the_line_is_read_like_demo_kind():
    brief = "Build a thing.\nstandards: base, Terraform\nStandards:ux\nNot a Standards: line\n"
    assert _standards_select.parse_standards_line(brief) == ("base", "terraform", "ux")
    assert _standards_select.parse_standards_line("no such line") == ()
    assert _standards_select.parse_standards_line("Standards:\n") == ()


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A session whose workspace standards hold the template set and whose profile includes `ux`."""
    profile = _profile.load("tests/profiles/work.toml")
    profile = replace(profile, standards=replace(profile.standards, include=ALL, languages=()))
    monkeypatch.setattr(_session_config, "WORKSPACE", tmp_path)
    monkeypatch.setattr(_session_config, "_PROFILE", profile)
    monkeypatch.setattr(_session_config, "_project_name", "app")
    monkeypatch.setattr(_session_config, "_project_dir", lambda: tmp_path / "projects/app")
    (tmp_path / "projects/app").mkdir(parents=True)
    for name, text in {**FILES, "brand.md": FILES["brand.md"]}.items():
        (tmp_path / "standards" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "standards" / name).write_text(text)
    return tmp_path


@pytest.mark.parametrize(
    ("brief", "ux", "brand"),
    [("", True, None), ("Standards: base", False, False), ("Standards: human-facing", True, None)],
)
def test_review_and_materialize_see_the_selected_set(project, monkeypatch, brief, ux, brand):
    baseline = _session_config._applicable_standards()
    assert {"engineering.md", "security.md", "ux.md"} <= set(baseline)
    # brand.md is the product's to resolve (`_product`); with none it is as today's selection has it.
    brand = ("brand.md" in baseline) if brand is None else brand
    monkeypatch.setattr(_session_config, "_standards_names", _standards_select.parse_standards_line(brief))
    files = _session_config._applicable_standards()
    assert {"engineering.md", "security.md"} <= set(files)
    assert ("ux.md" in files) is ux and ("brand.md" in files) is brand
    on_disk = {p.name for p in (project / ".claude-flyte/standards").iterdir()}
    assert ("ux.md" in on_disk) is ux and ("brand.md" in on_disk) is brand
    # What the reviewer reads and the gates run on is that same set.
    assert all(r.file != "ux.md" for r in _standards.rules(files)) is (not ux)
    assert ("ux.md" in _standards.review_text(files)) is ux
    assert ("ux.md" in _session_config._describe_human_facing_files()) is ux
    assert _session_config._standards_diagnostics() == {"configured": True}


def test_an_unknown_name_fails_session_start_and_the_diagnostics_name_it(project, monkeypatch):
    monkeypatch.setattr(_session_config, "_standards_names", ("ruby",))
    with pytest.raises(ValueError, match="unknown name 'ruby'; known: base"):
        _session_config._applicable_standards()
    diagnostics = _session_config._standards_diagnostics()
    assert diagnostics["configured"] is None
    assert "unknown name 'ruby'" in str(diagnostics["warning"])


@pytest.mark.parametrize(
    ("name", "kept"), [("terraform", True), ("human-facing", True), ("docs", True), ("base", False)]
)
def test_a_multi_tag_file_is_selected_by_either_tag_or_its_stem(tmp_path, name, kept):
    both = "# docs\n\napplies: human-facing, terraform\n\n## D-1 SHOULD\nWhy: x.\nEnforced: judgement\n"
    files = {"engineering.md": FILES["engineering.md"], "docs.md": both}
    config = _standards.Standards(include=("engineering", "docs"), languages=())
    assert ("docs.md" in _standards.select(files, config, tmp_path, chosen=(name,))) is kept


def test_a_line_inside_a_fenced_code_block_is_an_example_not_a_choice():
    brief = "Build it.\n```\nStandards: ruby\n```\nStandards: ux\n~~~md\nStandards: base\n~~~\n"
    assert _standards_select.parse_standards_line(brief) == ("ux",)
    assert _standards_select.parse_standards_line("Standards: a\n```\nStandards: b\n") == ("a",)  # unclosed


def test_a_name_may_be_given_as_its_file_name():
    assert _standards_select.parse_standards_line("Standards: ux.md, Brand.MD, base") == (
        "ux",
        "brand",
        "base",
    )


def test_the_unknown_name_error_says_language_packs_are_automatic(tmp_path):
    with pytest.raises(ValueError, match=r"language packs are chosen automatically, not here"):
        select(tmp_path, "base", "python")


def test_an_unknown_name_leaves_the_standards_unconfigured_and_the_warning_lists_the_valid_names(
    project, monkeypatch
):
    monkeypatch.setattr(_session_config, "_standards_names", ("ruby",))
    diagnostics = _session_config._standards_diagnostics()
    assert diagnostics["configured"] is not True
    assert str(diagnostics["warning"]).startswith(
        "standards unavailable: [standards] Standards: unknown name 'ruby'; known: base, "
    )
    assert "ux" in str(diagnostics["warning"])


def test_an_unknown_name_fails_the_standards_gate_with_the_valid_names(project, monkeypatch):
    """The pre-review gate takes its rules from the selection: an unknown name fails it, it never passes."""
    monkeypatch.setattr(_session_config, "_standards_names", ("ruby",))
    monkeypatch.setattr(_session_config, "warm_vendored_cache", lambda: None)
    ran: list[object] = []

    def record_run(*args: object) -> str:
        ran.append(args)
        return ""

    monkeypatch.setattr(_gates, "run", record_run)
    checked = _pre_review.PreReview(_gate_tests.GateWork(junit_dir=project / "junit"))
    timeline = _timeline._Timeline()
    with pytest.raises(ValueError, match=r"^\[standards\] .*unknown name 'ruby'; known: base") as raised:
        asyncio.run(_pre_review.check(checked, project, timeline, "DONE"))
    # What the supervisor does with what `check` raised (`_supervise`): a failed gate, with the message.
    _pre_review.could_not_run(checked, timeline, raised.value)
    assert ran == []
    assert checked.check_failed is True
    assert any(
        "unknown name 'ruby'; known: base" in problem and "ux" in problem for problem in checked.problems
    )
