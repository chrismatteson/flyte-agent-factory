"""The profile's `[gardening]`, `[judgement]`, `[seal]` and `[gemini]` tables."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from . import _gemini_target, _names
from . import _policy as _model_policy

ENGINES = ("claude", "codex", "gemini")

NO_GEMINI_FOR_CAP = (
    "[concurrency] per_engine names gemini, but the profile has no [gemini] "
    "(add its account and [gemini.credential], or remove the cap)"
)


def find_gemini_pins(policy: Mapping[str, str]) -> list[str]:
    """Return the pin keys of `policy` set to gemini (`DELEGATE_ENGINE`, `JUDGE_ENGINE` and so on).

    `QA_DIFFERENT_ENGINE` is a switch and `ADMITTED_ENGINE` a note, not pins. A key may carry the
    `AGENT_FACTORY_` prefix, as a launch's normalised policy does.
    """
    pins = {k.removeprefix(_names.PREFIX): v for k, v in policy.items()}
    return sorted(
        k
        for k, v in pins.items()
        if k.endswith("_ENGINE")
        and k not in ("QA_DIFFERENT_ENGINE", "ADMITTED_ENGINE")
        and normalize_engine(v) == "gemini"
    )


def word_gemini_pins(keys: list[str]) -> str:
    """Why a profile without `[gemini]` cannot pin `keys` to gemini."""
    return (
        f"{', '.join(keys)} pins gemini, but the profile has no [gemini] "
        "(add its account and [gemini.credential], or remove the pin)"
    )


def find_pin_problem(merged: Mapping[str, str], slot_env: str, has_codex: bool, has_gemini: bool) -> str:
    """Return why a slot's merged policy pins an engine the profile has no credential for, or "".

    `has_gemini` is whether `[gemini]` names both the account and its credential.
    """
    if merged.get("COORDINATOR_ENGINE") == "codex" and not has_codex:
        return (
            f"[[slots]] {slot_env} pins COORDINATOR_ENGINE=codex but has no codex_login "
            "and the profile has no codex_token"
        )
    if not has_gemini and (pins := find_gemini_pins(merged)):
        return word_gemini_pins(pins)
    return ""


def normalize_engine(value: str) -> str:
    """Return an engine name as `ENGINES` spells it (a pin may be written ` Codex `)."""
    return value.strip().lower()


class PolicyError(ValueError):
    """A policy table is invalid. `_profile.parse` turns it into a `ProfileError`."""


@dataclass(frozen=True)
class Gardening:
    """How hard the weekly gardening project (`_gardening`) is guaranteed a slot."""

    min_runs_per_week: int = 1
    max_days_between: int = 7
    escalate_on_regression: bool = True
    max_open_issues: int = 10


@dataclass(frozen=True)
class Seal:
    """Where sealed benchmark projects live: `[seal] workspace_repo = "owner/name"`, the empty benchmark repo.

    Never the regular workspace repo: its history holds earlier attempts a sealed project must not see.
    """

    workspace_repo: str = ""


_OWNER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")


def parse_seal(table: Mapping[str, Any]) -> Seal:
    """Parse `[seal]`: only `workspace_repo`, as `owner/name`."""
    unknown = sorted(set(table) - set(Seal.__dataclass_fields__))
    if unknown:
        raise PolicyError(f"unknown key(s) in [seal]: {', '.join(unknown)}")
    repo = table.get("workspace_repo", "")
    if not isinstance(repo, str) or (repo and not _OWNER_NAME.fullmatch(repo)):
        raise PolicyError(f"[seal] workspace_repo must be owner/name, got {repo!r}")
    return Seal(workspace_repo=repo)


@dataclass(frozen=True)
class JudgementPolicy:
    """Extras to the judge's built-in rules (`_judgement`); a profile adds to them and cannot remove any."""

    owner_reserved: tuple[str, ...] = ()
    standing_direction: tuple[str, ...] = ()


def parse_gardening(table: Mapping[str, Any]) -> Gardening:
    """Parse `[gardening]`, refusing unknown keys and out-of-range values."""
    unknown = sorted(set(table) - set(Gardening.__dataclass_fields__))
    if unknown:
        raise PolicyError(f"unknown key(s) in [gardening]: {', '.join(unknown)}")
    values = dict(table)
    for key, minimum in (("min_runs_per_week", 0), ("max_days_between", 1), ("max_open_issues", 0)):
        value = values.get(key, getattr(Gardening, key))
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise PolicyError(f"[gardening] {key} must be an integer of at least {minimum}")
    if not isinstance(values.get("escalate_on_regression", True), bool):
        raise PolicyError("[gardening] escalate_on_regression must be a boolean")
    return Gardening(**values)


def parse_judgement(table: Mapping[str, Any]) -> JudgementPolicy:
    """Parse `[judgement]`: each key a list of non-empty strings, stripped."""
    unknown = sorted(set(table) - set(JudgementPolicy.__dataclass_fields__))
    if unknown:
        raise PolicyError(f"unknown key(s) in [judgement]: {', '.join(unknown)}")
    lists: dict[str, tuple[str, ...]] = {}
    for key, value in table.items():
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
            raise PolicyError(f"[judgement] {key} must be a list of non-empty strings")
        lists[key] = tuple(v.strip() for v in value)
    return JudgementPolicy(**lists)


def parse_gemini(data: Mapping[str, Any]) -> str:
    """Parse the optional Gemini reporting account."""
    if "gemini" not in data:
        return ""
    table = data["gemini"]
    if table is None:
        raise PolicyError("missing table [gemini]")
    if not isinstance(table, dict):
        raise PolicyError("[gemini] must be a table")
    # The shared profile field parser raises ProfileError and cannot be imported without a cycle.
    unknown = sorted(set(table) - {"account", "credential", "mode", "project", "location"})
    if unknown:
        raise PolicyError(f"unknown key(s) in [gemini]: {', '.join(unknown)}")
    if "account" not in table:
        raise PolicyError("missing key 'account' in [gemini]")
    account = table["account"]
    if not isinstance(account, str) or not account.strip():
        raise PolicyError("[gemini] account must be a non-empty string")
    account = account.strip()
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", account):
        raise PolicyError(
            "[gemini] account must be a nonsecret identifier "
            "(lowercase letters, digits, hyphens; at most 64 characters)"
        )
    return account


def parse_gemini_target(data: Mapping[str, Any]) -> _gemini_target.Target | None:
    """Parse an optional credential target without contacting its backend."""
    table = data.get("gemini", {})
    if "credential" not in table:
        return None
    target = table["credential"]
    if not isinstance(target, dict):
        raise PolicyError("[gemini.credential] must be a table")
    keys = {"backend", "namespace", "name", "key"}
    unknown = sorted(set(target) - keys)
    if unknown:
        raise PolicyError(f"unknown key(s) in [gemini.credential]: {', '.join(unknown)}")
    if set(target) != keys or target.get("backend") != "kubernetes":
        raise PolicyError("[gemini.credential] requires backend = 'kubernetes', namespace, name and key")
    if not _gemini_target.valid(target["namespace"], target["name"], target["key"]):
        raise PolicyError("[gemini.credential] has an invalid Kubernetes Secret target")
    return _gemini_target.Target(**target)


def parse_gemini_mode(data: Mapping[str, Any], target: _gemini_target.Target | None) -> tuple[str, str, str]:
    """Validate the selected authentication mode and its nonsecret metadata."""
    table = data.get("gemini", {})
    mode = table.get("mode", "subscription")
    if not isinstance(mode, str) or mode not in ("subscription", "api_key", "adc"):
        raise PolicyError("[gemini] mode must be subscription, api_key or adc")
    if mode in ("subscription", "api_key"):
        if "project" in table or "location" in table:
            raise PolicyError("[gemini] project and location are only valid for adc")
        if "mode" in table and target is None:
            raise PolicyError("[gemini] explicit mode requires a credential target")
        return mode, "", ""
    if target is None:
        # ADC has no credential to store, but the Secret is still the account's lease authority.
        raise PolicyError("[gemini] adc requires a credential target to hold the account lease")
    project, location = table.get("project"), table.get("location")
    if not isinstance(project, str) or not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project):
        raise PolicyError("[gemini] adc requires a valid project identifier")
    if not isinstance(location, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", location):
        raise PolicyError("[gemini] adc requires a valid location identifier")
    return mode, project, location


def find_gemini_problem(key: str, value: str) -> str:
    """Why a Gemini model or thinking policy value is malformed, or "" when it is fine (or not one)."""
    value = value.strip()
    if key.endswith("_GEMINI_MODEL") and value and not _model_policy._MODEL_ID.fullmatch(value):
        return "is not a valid model"
    if key.endswith("_GEMINI_THINKING") and value.lower() not in ("", *_model_policy.GEMINI_THINKING):
        return f"is not a thinking level; use one of: {', '.join(_model_policy.GEMINI_THINKING)}"
    return ""
