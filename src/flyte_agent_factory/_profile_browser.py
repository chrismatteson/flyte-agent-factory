"""Browser identities and settings in a deployment profile."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BrowserIdentity:
    """One signed-in personal browser: its own app, token secret and profile archive."""

    name: str
    profile_uri: str
    exit_node: str | None = None  # None inherits `[browser] exit_node`; "" is direct egress

    @property
    def app(self) -> str:
        return f"claude-browser-{self.name}"

    @property
    def token_secret(self) -> str:
        return f"browser_{self.name.replace('-', '_')}_token"

    @property
    def token_env(self) -> str:
        return self.token_secret.upper()


@dataclass(frozen=True)
class Browser:
    """`[browser]`: the in-pod browser's exit node and the named personal browser identities."""

    exit_node: str = ""  # the in-pod browser's, and every identity's default
    tailscale_secret: str = ""
    profile_uri: str = ""  # legacy `personal = true` only: becomes the `personal` identity
    personal_env: str = ""  # deprecated: accepted and ignored, no longer grants a slot anything
    tailscale_tag: str = "tag:k8s"
    identities: tuple[BrowserIdentity, ...] = ()  # ordered by name

    @property
    def personal(self) -> bool:
        """Whether the profile has at least one personal browser identity."""
        return bool(self.identities)

    def identity(self, name: str) -> BrowserIdentity | None:
        return next((i for i in self.identities if i.name == name), None)
