"""The OS keyring as the vault's `SecretStore` (`keyring`, main's extra; the only file that
imports it). Errors name the keyring's failure by type only, never a value."""

from __future__ import annotations

from types import ModuleType
from typing import Any

from debox.core.errors import DeboxError, ErrorCategory


class KeyringStore:
    """Secrets in the OS keyring, through `keyring`."""

    def get(self, service: str, key: str) -> str | None:
        backend, errors = _backend()
        try:
            return backend.get_password(service, key)
        except errors.KeyringError as exc:
            raise _unavailable("read", exc) from None

    def set(self, service: str, key: str, value: str) -> None:
        backend, errors = _backend()
        try:
            backend.set_password(service, key, value)
        except errors.KeyringError as exc:
            raise _unavailable("keep", exc) from None

    def delete(self, service: str, key: str) -> None:
        backend, errors = _backend()
        try:
            backend.delete_password(service, key)
        except errors.PasswordDeleteError:
            return  # no entry: nothing to forget
        except errors.KeyringError as exc:
            raise _unavailable("delete", exc) from None

    def unusable(self) -> str | None:
        """Why the OS keyring can keep no secret: its backend does not load, or is keyring's
        fail one (this system has no keyring `keyring` can use) or its null one (set so on
        purpose)."""
        try:
            backend, _ = _backend()  # NOT_INSTALLED, when keyring is missing, is raised
        except DeboxError as exc:
            if exc.code != _UNAVAILABLE:
                raise
            return exc.message
        from keyring.backends import fail, null

        if not isinstance(backend, fail.Keyring | null.Keyring):
            return None
        name = f"{type(backend).__module__}.{type(backend).__qualname__}"
        return f"the OS keyring's backend is {name}, which keeps no secret"


def _keyring() -> tuple[ModuleType, ModuleType]:
    try:
        import keyring
        import keyring.errors
    except ImportError:
        raise DeboxError(
            ErrorCategory.UNSUPPORTED,
            "NOT_INSTALLED",
            "keyring is not installed, so the vault cannot keep secrets",
            "Run: uv sync --extra main",
        ) from None
    return keyring, keyring.errors


# PYTHON_KEYRING_BACKEND names a backend that does not import, has no such class, is no
# dotted name, or can't run here (RuntimeError): keyring's load_env catches none of them
_NOT_LOADED = (ImportError, AttributeError, ValueError, RuntimeError)
_UNAVAILABLE = "KEYRING_UNAVAILABLE"
_HINT = (
    "Unlock the keyring and retry. If this system has no keyring, install a backend "
    "(see: keyring --list-backends) or set PYTHON_KEYRING_BACKEND to one."
)


def _backend() -> tuple[Any, ModuleType]:
    """The backend keyring uses, and `keyring.errors`. KEYRING_UNAVAILABLE when the backend
    PYTHON_KEYRING_BACKEND names can't be loaded: the error names the variable and the
    error's type, never the variable's value."""
    keyring, errors = _keyring()
    try:
        return keyring.get_keyring(), errors
    except _NOT_LOADED as exc:
        raise DeboxError(
            ErrorCategory.RESOURCE,
            _UNAVAILABLE,
            "the OS keyring's backend, named by PYTHON_KEYRING_BACKEND, could not be loaded "
            f"({type(exc).__name__})",
            _HINT,
        ) from None


def _unavailable(what: str, exc: Exception) -> DeboxError:
    return DeboxError(
        ErrorCategory.RESOURCE,
        _UNAVAILABLE,
        f"the OS keyring could not {what} the secret ({type(exc).__name__})",
        _HINT,
    )
