"""The profile's `[repo_keys]` table; `_profile.parse` re-raises `RepoError`."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any


class RepoError(ValueError):
    """A `[repo_keys]` table the profile cannot have."""


def parse_repo_keys(table: Mapping[str, Any], repos: Mapping[str, str], deploy_key: str) -> Mapping[str, str]:
    for key, value in table.items():
        if key == "project":
            raise RepoError("[repo_keys] project: the project repository uses [secrets] deploy_key")
        if key not in repos:
            raise RepoError(f"[repo_keys] {key} is not a key of [repo] ({', '.join(repos)})")
        if not isinstance(value, str) or not value.strip():
            raise RepoError(f"[repo_keys] {key} must be a non-empty string")
        # The project's own key under a second name is a copy-paste slip: this repo would get
        # the project repository's key, which cannot reach it.
        if value.strip() == deploy_key:
            raise RepoError(f"[repo_keys] {key} must differ from [secrets] deploy_key")
    return MappingProxyType({key: value.strip() for key, value in table.items()})
