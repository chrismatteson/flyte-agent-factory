"""The environment variables and secrets a pod of the factory's task environments is deployed with.

Chosen at deploy time from the profile and the deploying shell, so `agent` can build its
`TaskEnvironment`s from them. Its own module to keep `agent` inside its line budget; `agent` re-exports
the names the tests and docs reach as `agent._secrets` and so on.
"""

from __future__ import annotations

import os
from pathlib import Path

import flyte

from flyte_agent_factory import (
    _browser_exit_node,
    _git,
    _names,
    _profile,
    _session_config,
    _union_identity,
)
from flyte_agent_factory._images import with_antigravity


def _token_secret_env() -> dict[str, str]:
    """Return the setup-token's secret name for pods, so their meters name the account."""
    name = _names.getenv("AGENT_FACTORY_CLAUDE_TOKEN_SECRET", "").strip()
    return {"AGENT_FACTORY_CLAUDE_TOKEN_SECRET": name} if name else {}


def _shell_policy_env() -> dict[str, str]:
    """Return the deploying shell's role-policy variables, under their current names, for the pod.

    The policy keys and the tooling variables (`_names.TOOLING_FIXED`): the other `AGENT_FACTORY_*`
    variables are this machine's paths (base dir, workspace) or are set for the pod by the lines around it.
    Never the shell's own Union identity (#183) nor what only the deployer may set (#179).
    """
    return {
        k: v
        for k, v in os.environ.items()
        if k.startswith(_names.PREFIX)
        and k not in _names.POD_FIXED | {_profile.PROFILE_ENV, _profile.TOML_ENV, *_profile.DEPLOYER_ONLY_ENV}
        and k not in _union_identity.OWN_IDENTITY_ENV
    }


def _codex_token_secret_env() -> dict[str, str]:
    """Return the Codex token's secret name for pods, so their meters name the account; {} without one."""
    return (
        {"AGENT_FACTORY_CODEX_TOKEN_SECRET": _session_config.CODEX_TOKEN_SECRET}
        if _session_config.CODEX_TOKEN_SECRET
        else {}
    )


def _gemini_env() -> dict[str, str]:
    """Return the `[gemini]` account and the slot's login secret name for pods; {} without an account."""
    if not _session_config._gemini_deployed():
        return {}
    return {
        name: _names.getenv(name)
        for name in (_session_config.GEMINI_ACCOUNT_ENV, _session_config.GEMINI_SECRET_ENV)
    }


def _gemini_state_secrets() -> list[flyte.Secret]:
    """Return the state store's deploy key: for the login record, and a Gemini delegate's lease (#203)."""
    profile = _session_config._PROFILE
    key = profile.secrets.deploy_key if profile and profile.gemini_account else ""
    return [flyte.Secret(key=key, as_env_var=_git.GIT_DEPLOY_KEY_ENV_VAR)] if key else []


def _with_gemini(image: flyte.Image) -> flyte.Image:
    """Add the Antigravity CLI to `image` when the deploy configured Gemini."""
    if not _session_config._gemini_deployed():
        return image
    return with_antigravity(image)


def _credentials_secret() -> list[flyte.Secret]:
    """Return the Claude setup-token, and the Codex access token if deployed with one."""
    out = []
    token_secret = _names.getenv("AGENT_FACTORY_CLAUDE_TOKEN_SECRET", "").strip()
    if token_secret:
        out.append(flyte.Secret(key=token_secret, as_env_var="CLAUDE_CODE_OAUTH_TOKEN"))
    if _session_config.CODEX_TOKEN_SECRET:
        out.append(
            flyte.Secret(
                key=_session_config.CODEX_TOKEN_SECRET, as_env_var=_session_config.CODEX_TOKEN_ENV_VAR
            )
        )
    return out


def _secrets() -> list[flyte.Secret]:
    """Secrets to mount, chosen at deploy time.

    A secret that doesn't exist is a hard pod-level mount failure in Flyte, not
    a soft miss, so every optional secret has to be opted into when deploying
    rather than discovered at runtime.

        AGENT_FACTORY_BROWSER=0                     # no browser in the image
        AGENT_FACTORY_SECRETS=github_token,npm_token=NPM_TOKEN
    """
    # A secret that does not exist is a hard pod mount failure rather than a
    # soft miss, so every optional secret is opted into at deploy time.
    secrets = _credentials_secret()

    for spec in filter(None, (s.strip() for s in _names.getenv("AGENT_FACTORY_SECRETS", "").split(","))):
        key, _, env_var = spec.partition("=")
        secrets.append(flyte.Secret(key=key, as_env_var=env_var or None))

    proxy = _browser_exit_node.settings()
    if proxy["tailscale_secret"]:
        secrets.append(flyte.Secret(key=proxy["tailscale_secret"], mount=Path("/etc/flyte/secrets")))
    return secrets
