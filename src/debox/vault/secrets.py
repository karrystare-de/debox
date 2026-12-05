"""Profile secrets in the OS keyring (``vault`` extra). The vault stores only a reference.

A secret is stored under service ``debox`` with the profile id as the user name, so a
rename keeps it. The reference recorded on the profile is ``keyring:debox/<id>``.
Values are never logged, returned or put in an error message.
"""

from __future__ import annotations

import contextlib

from debox.contracts import ErrorCategory
from debox.runtime import HandlerError

SERVICE = "debox"
PREFIX = f"keyring:{SERVICE}/"
NEXT = ":next"  # a rotation candidate, promoted only after a successful probe


def ref_for(profile_id: str) -> str:
    return PREFIX + profile_id


def store(key: str, value: str) -> None:
    if not isinstance(value, str) or not value:
        raise HandlerError(ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", "value must be text")
    keyring = _keyring()
    try:
        keyring.set_password(SERVICE, key, value)
    except keyring.errors.KeyringError as exc:
        raise _unavailable(f"the keyring refused to store it ({type(exc).__name__})") from exc


def load(ref: str) -> str:
    """The secret behind a reference, or ``SECRET_UNAVAILABLE`` with a re-bind hint."""
    if not ref.startswith(PREFIX):
        raise _unavailable("unknown secret reference")
    keyring = _keyring()
    try:
        value = keyring.get_password(SERVICE, ref.removeprefix(PREFIX))
    except keyring.errors.KeyringError as exc:
        raise _unavailable(f"the keyring is locked or unavailable ({type(exc).__name__})") from exc
    if value is None:
        raise _unavailable("the keyring has no entry for this profile")
    return value


def delete(key: str) -> None:
    keyring = _keyring()
    with contextlib.suppress(keyring.errors.PasswordDeleteError):  # already gone
        keyring.delete_password(SERVICE, key)


def _keyring():
    try:
        import keyring
        import keyring.errors
    except ImportError as exc:
        raise HandlerError(
            ErrorCategory.UNSUPPORTED,
            "DRIVER_MISSING",
            "Keyring secrets need the 'vault' extra (uv sync --extra vault).",
        ) from exc
    return keyring


def _unavailable(reason: str) -> HandlerError:
    return HandlerError(
        ErrorCategory.INVALID_INPUT,
        "SECRET_UNAVAILABLE",
        f"Secret unavailable: {reason}. Re-bind it with `debox vault bind NAME`, "
        "or pass --password-env.",
    )
