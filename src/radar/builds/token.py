"""The Claude subscription token lives only in Windows Credential Manager (via `keyring`)."""

from __future__ import annotations

SERVICE = "research-radar"
USERNAME = "claude-subscription-token"


def get_token() -> str | None:
    import keyring

    return keyring.get_password(SERVICE, USERNAME)


def set_token(value: str) -> None:
    import keyring

    keyring.set_password(SERVICE, USERNAME, value)
