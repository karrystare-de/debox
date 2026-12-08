"""The OS keyring as the vault's `SecretStore` (`keyring`, main's extra; the only file that
imports it). Errors name the keyring's failure by type only, never a value."""

from __future__ import annotations

from types import ModuleType
from typing import Any

from debox.core.errors import DeboxError, ErrorCategory

# Windows' Credential Manager keeps a secret of at most CRED_MAX_CREDENTIAL_BLOB_SIZE bytes
# (5 * 512), and keyring writes it as UTF-16: 1280 characters, fewer with wide ones
WINDOWS_BACKEND = "WinVaultKeyring"
WINDOWS_MAX_BYTES = 2560


class KeyringStore:
    """Secrets in the OS keyring, through `keyring`.

    Each backend call is a reporting boundary around a driver (AGENTS.md allows a broad
    `except` there): a backend raises its own errors, not only `KeyringError` (Windows' lets
    win32's error through), and every one is KEYRING_UNAVAILABLE naming its type, never its
    text, which may hold the value."""

    def get(self, service: str, key: str) -> str | None:
        backend, _ = _backend()
        try:
            return backend.get_password(service, key)
        except Exception as exc:
            raise _unavailable("read", exc) from None

    def set(self, service: str, key: str, value: str) -> None:
        backend, _ = _backend()
        _check_fits(backend, value)
        try:
            backend.set_password(service, key, value)
        except Exception as exc:
            raise _unavailable("keep", exc) from None

    def delete(self, service: str, key: str) -> None:
        backend, errors = _backend()
        try:
            backend.delete_password(service, key)
        except errors.PasswordDeleteError:
            return  # no entry: nothing to forget
        except Exception as exc:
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


def _check_fits(backend: Any, value: str) -> None:
    """SECRET_TOO_LONG for a secret Windows' Credential Manager can't hold, before it is
    kept: one entry per profile, never split across several."""
    if not _on_windows(backend):
        return
    size = len(value.encode("utf-16-le", "surrogatepass"))  # a lone surrogate is one unit
    if size > WINDOWS_MAX_BYTES:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "SECRET_TOO_LONG",
            f"the secret is {size} bytes as UTF-16, and Windows keeps {WINDOWS_MAX_BYTES} at "
            "most in one keyring entry",
            "Windows Credential Manager keeps a secret of up to 1280 characters (fewer when "
            "some take two UTF-16 code units, as emoji do): give a shorter one. Key material "
            "that long (a private key) belongs in a file, not in the keyring.",
        )


def _on_windows(backend: Any) -> bool:
    """Credential Manager itself, or behind keyring's ChainerBackend, which keyring picks
    when a second backend is installed and which passes each call on."""
    chained = getattr(backend, "backends", ())
    return any(type(b).__name__ == WINDOWS_BACKEND for b in (backend, *chained))


def _unavailable(what: str, exc: Exception) -> DeboxError:
    return DeboxError(
        ErrorCategory.RESOURCE,
        _UNAVAILABLE,
        f"the OS keyring could not {what} the secret ({type(exc).__name__})",
        _HINT,
    )
