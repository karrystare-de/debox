"""The OS keyring as the vault's `SecretStore` (`keyring`, main's extra; the only file that
imports it). Errors name the keyring's failure by type only, never a value."""

from __future__ import annotations

from types import ModuleType

from debox.core.errors import DeboxError, ErrorCategory


class KeyringStore:
    """Secrets in the OS keyring, through `keyring`."""

    def get(self, service: str, key: str) -> str | None:
        keyring, errors = _keyring()
        try:
            return keyring.get_password(service, key)
        except errors.KeyringError as exc:
            raise _unavailable("read", exc) from None

    def set(self, service: str, key: str, value: str) -> None:
        keyring, errors = _keyring()
        try:
            keyring.set_password(service, key, value)
        except errors.KeyringError as exc:
            raise _unavailable("keep", exc) from None

    def delete(self, service: str, key: str) -> None:
        keyring, errors = _keyring()
        try:
            keyring.delete_password(service, key)
        except errors.PasswordDeleteError:
            return  # no entry: nothing to forget
        except errors.KeyringError as exc:
            raise _unavailable("delete", exc) from None

    def unusable(self) -> str | None:
        """Why the OS keyring can keep no secret: its backend is keyring's fail one (this
        system has no keyring `keyring` can use) or its null one (set so on purpose)."""
        keyring, _ = _keyring()  # NOT_INSTALLED first, when it is missing
        from keyring.backends import fail, null

        try:
            backend = keyring.get_keyring()
        # PYTHON_KEYRING_BACKEND names a backend that does not import, has no such class, is
        # no dotted name, or can't run here (RuntimeError): keyring's load_env catches none
        except (ImportError, AttributeError, ValueError, RuntimeError) as exc:
            return (
                "the OS keyring's backend, named by PYTHON_KEYRING_BACKEND, could not be "
                f"loaded ({type(exc).__name__})"
            )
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


def _unavailable(what: str, exc: Exception) -> DeboxError:
    return DeboxError(
        ErrorCategory.RESOURCE,
        "KEYRING_UNAVAILABLE",
        f"the OS keyring could not {what} the secret ({type(exc).__name__})",
        "Unlock the keyring and retry. If this system has no keyring, install a backend "
        "(see: keyring --list-backends) or set PYTHON_KEYRING_BACKEND to one.",
    )
