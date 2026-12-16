"""Gemini's login as a plain Flyte secret: the placeholder, the stored-login record and the writes.

The slot's `gemini_login` secret is the only credential store. Only `flyte.remote.Secret` create, update
and get are used, with env-var mounts, so Union and OSS Flyte need no different path.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping

from connectrpc.code import Code
from connectrpc.errors import ConnectError

from . import _profile, _profile_policy, _state_store
from ._state_store import Store

LOGIN_ENV = "AGENT_FACTORY_GEMINI_LOGIN"
#: What a `gemini_login` secret holds until `factory-setup.gemini_bootstrap_login` stores the login. A mount
#: of a secret that does not exist fails the pod, so the deploy creates every one with this, never over a
#: real value.
PLACEHOLDER = "unset:run factory-setup.gemini_bootstrap_login"


class LoginMissing(RuntimeError):
    """The slot's Gemini login has not been stored; only a Gemini turn or launch fails for it."""


def missing_message(slot: str, secret: str) -> str:
    return (
        f"Gemini login missing for slot {slot}: secret {secret} holds no login. "
        f"Run factory-setup.gemini_bootstrap_login (secret_name={secret})."
    )


def is_unset(value: bytes | str) -> bool:
    """Whether `value` is no login: empty, or the deploy's placeholder."""
    text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
    return not text.strip() or text.strip() == PLACEHOLDER


def record_key(secret: str) -> str:
    return f"gemini-logins/{secret}.json"


def mark_stored(store: Store, secret: str, by: str) -> None:
    """Record that `secret` holds a login. Nonsecret: neither the login nor a digest of it is kept."""
    body = json.dumps({"stored_at": int(time.time()), "by": by}).encode()
    store.write({record_key(secret): body}, f"gemini login stored in {secret}")


def is_stored(store: Store, secret: str) -> bool:
    return store.read(record_key(secret), fresh=True) is not None


def save(name: str, value: str | bytes) -> None:
    """Replace the secret's value, creating it when it does not exist.

    Never delete-then-create: a window with no secret would fail the mount of a pod starting in it.
    """
    from flyte import remote

    try:
        remote.Secret.update(name=name, value=value)
    except ConnectError as exc:
        if exc.code != Code.NOT_FOUND:
            raise
        remote.Secret.create(name=name, value=value)


def _exists(name: str) -> bool:
    from flyte import remote

    try:
        remote.Secret.get(name)
    except ConnectError as exc:
        if exc.code == Code.NOT_FOUND:
            return False
        raise
    return True


def create_placeholder(name: str) -> None:
    """Create `name` holding the placeholder unless it exists; never overwrites."""
    from flyte import remote

    try:
        remote.Secret.create(name=name, value=PLACEHOLDER)
    except ConnectError:
        # Whatever code a backend gives for "exists", an existing secret is what we wanted.
        if not _exists(name):
            raise


def launch_refusal(
    profile: _profile.Profile, policy: Mapping[str, str], *, task: str = "", engine: str = ""
) -> str:
    """Why a launch that pins a role to Gemini is refused for want of a stored login, else "".

    `task` is the slot the launch is going to; without one (a queued request, no slot chosen yet) the launch
    needs a login on at least one slot. A launch with no Gemini pin never asks. adc mode has no login.
    """
    if profile.gemini_mode == "adc" or not (engine == "gemini" or _profile_policy.find_gemini_pins(policy)):
        return ""
    slots = [s for s in profile.slots if not task or s.task == task]
    if not slots:
        return ""
    store = _state_store.current()
    refusals = []
    for slot in slots:
        if not slot.gemini_login:
            refusals.append(
                f"Gemini login missing for slot {slot.env}: it names no gemini_login secret. Add "
                "[[slots]] gemini_login and run factory-setup.gemini_bootstrap_login."
            )
        elif is_stored(store, slot.gemini_login):
            return ""
        else:
            refusals.append(missing_message(slot.env, slot.gemini_login))
    return refusals[0]
