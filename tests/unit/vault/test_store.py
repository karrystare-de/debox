"""Where secrets are kept: the OS keyring store (through `keyring`, with a memory backend here,
`os_keyring` in tests/unit/conftest.py, never the real keychain), its names, and that a missed
injection fails loud."""

from __future__ import annotations

import sys

import keyring
import keyring.backends.fail
import keyring.core
import keyring.errors
import pytest
from tests.unit.vault.vault_helpers import (
    SECRET,
    UNLOADABLE_BACKENDS,
    ask,
    backend_from_env,
    failed,
    ok,
    session,
)

import debox_echo
from debox import modules
from debox.contracts import Status
from debox.core.errors import DeboxError
from debox.core.tenant import debox_home, resolve_tenant
from debox.session import Session
from debox.testing import MemorySecrets, add_profile, inline_session
from debox.vault.store import SecretStore, default_store, service_for
from debox.vault.types.keyring.store import KeyringStore


def test_keyring_namespace_per_tenant(os_keyring):
    store = KeyringStore()
    with session("acme", secrets=store) as s:
        a = add_profile(s, "erp", "echo", secret="acme-secret")
    with session("bravo", secrets=store) as s:
        b = add_profile(s, "erp", "echo", secret="bravo-secret")
        assert ok(s.dispatch("vault.show", name="erp"))["has_secret"] is True
    # service debox/<tenant>, user the profile's id: same names, separate entries
    assert os_keyring.entries == {
        ("debox/acme", a["id"]): "acme-secret",
        ("debox/bravo", b["id"]): "bravo-secret",
    }
    with session("acme", secrets=store) as s:
        ok(s.dispatch("vault.archive", name="erp"))
    assert ("debox/acme", a["id"]) not in os_keyring.entries  # archive deletes the entry
    assert ("debox/bravo", b["id"]) in os_keyring.entries


def test_keyring_store_round_trip_and_delete(os_keyring):
    store = KeyringStore()
    assert isinstance(store, SecretStore) and isinstance(MemorySecrets(), SecretStore)
    assert store.get("debox/t", "k") is None
    store.set("debox/t", "k", SECRET)
    assert store.get("debox/t", "k") == SECRET
    store.delete("debox/t", "k")
    store.delete("debox/t", "k")  # no entry: no error
    assert os_keyring.entries == {}
    assert service_for("acme") == "debox/acme"
    assert isinstance(default_store(), KeyringStore)


def test_a_missed_injection_fails_loud_and_names_no_secret():
    """The root conftest makes `keyring` use its fail backend: a session that was given no
    store never reaches the real keychain."""
    assert isinstance(keyring.core.get_keyring(), keyring.backends.fail.Keyring)
    with inline_session("acme"):
        pass  # creates the tenant
    tenant = resolve_tenant(debox_home(), "acme")
    with Session(tenant, _modules=(*modules.MODULES, debox_echo.MODULE)) as s:  # no store
        res = s.dispatch("vault.add", name="erp", platform="echo", secret=SECRET)
        e = failed(res, "KEYRING_UNAVAILABLE")
        assert "PYTHON_KEYRING_BACKEND" in e.hint and "NoKeyringError" in e.message
        assert SECRET not in res.to_json()
        assert ok(s.dispatch("vault.list"))["profiles"] == []


def test_memory_secrets_never_show_a_value():
    store = MemorySecrets()
    store.set("debox/t", "k", SECRET)
    assert SECRET not in repr(store) and SECRET not in str(store)
    store.delete("debox/t", "k")
    store.delete("debox/t", "k")
    assert store.get("debox/t", "k") is None


def test_a_keyring_failure_is_a_safe_error(os_keyring, monkeypatch):
    import keyring.errors

    def broken(*args):
        raise keyring.errors.KeyringLocked(f"locked while handling {SECRET}")

    monkeypatch.setattr(os_keyring, "set_password", broken)
    with session(secrets=KeyringStore()) as s:
        res = s.dispatch("vault.add", name="erp", platform="echo", secret=SECRET)
        e = failed(res, "KEYRING_UNAVAILABLE")
        assert "KeyringLocked" in e.message and "Unlock" in e.hint
        assert SECRET not in res.to_json()
        assert ok(s.dispatch("vault.list"))["profiles"] == []  # nothing half-made


def test_a_missing_keyring_says_how_to_install_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "keyring", None)  # `import keyring` fails, as on a runtime
    for call in (
        lambda s: s.get("debox/t", "k"),
        lambda s: s.set("debox/t", "k", SECRET),
        lambda s: s.delete("debox/t", "k"),
        lambda s: s.unusable(),
    ):
        with pytest.raises(DeboxError) as refused:
            call(KeyringStore())
        assert refused.value.code == "NOT_INSTALLED"
        assert refused.value.hint == "Run: uv sync --extra main"
        assert SECRET not in str(refused.value)


class CredError(Exception):
    """What Windows' backend lets through (win32ctypes' `pywintypes.error`): an Exception,
    no KeyringError."""


def break_backend(backend, monkeypatch, *methods: str) -> None:
    """Make the backend's `methods` raise a CredError whose text holds the secret."""

    def fail(*args):
        raise CredError(1783, "CredWrite", f"failed while handling {SECRET}")

    for method in methods:
        monkeypatch.setattr(backend, method, fail)


def test_any_backend_error_on_add_is_keyring_unavailable_and_leaves_nothing(
    os_keyring, monkeypatch
):
    break_backend(os_keyring, monkeypatch, "set_password")
    with session(secrets=KeyringStore()) as s:
        res = s.dispatch("vault.add", name="erp", platform="echo", secret=SECRET)
        e = failed(res, "KEYRING_UNAVAILABLE")
        assert "CredError" in e.message and "Unlock" in e.hint
        assert SECRET not in res.to_json()
        assert ok(s.dispatch("vault.list"))["profiles"] == []
        assert ok(s.dispatch("artifacts.find", type="profile", status="all"))["artifacts"] == []
    assert os_keyring.entries == {}


def test_any_backend_error_on_read_is_keyring_unavailable_and_doctor_reports_it(
    os_keyring, monkeypatch
):
    with session(secrets=KeyringStore()) as s:
        add_profile(s, "erp", "echo", secret=SECRET)
        break_backend(os_keyring, monkeypatch, "get_password", "delete_password")
        res = ask(s, "vault.secret", name="erp")
        e = failed(res, "KEYRING_UNAVAILABLE")
        assert "CredError" in e.message and SECRET not in res.to_json()
        res = s.dispatch("vault.doctor")  # reports, never fails
        assert res.status is Status.SUCCESS, res.errors
        (finding,) = res.report["findings"]
        assert (finding["code"], finding["profile"]) == ("KEYRING_UNAVAILABLE", None)
        assert "CredError" in finding["why"] and finding["fix"]
        assert SECRET not in res.to_json()
    for call in (
        lambda store: store.get("debox/t", "k"),
        lambda store: store.delete("debox/t", "k"),
    ):
        with pytest.raises(DeboxError) as refused:
            call(KeyringStore())
        assert refused.value.code == "KEYRING_UNAVAILABLE" and refused.value.hint
        assert refused.value.__cause__ is None and refused.value.__suppress_context__
        assert SECRET not in str(refused.value)


@pytest.fixture
def win_keyring(os_keyring):
    """A memory backend named as Windows' (`WinVaultKeyring`): the length rule goes by the
    backend's class name, so it is tested on any system. `os_keyring` puts the old one back."""

    class WinVaultKeyring(type(os_keyring)):
        pass

    backend = WinVaultKeyring()
    keyring.set_keyring(backend)
    return backend


def test_a_secret_windows_cannot_hold_is_refused_before_it_is_kept(win_keyring):
    """Credential Manager keeps 2560 bytes of UTF-16 at most: 1280 characters, or fewer when
    a character takes two code units."""
    with session(secrets=KeyringStore()) as s:
        add_profile(s, "fits", "echo", secret="x" * 1280)
        add_profile(s, "wide", "echo", secret="\U0001f511" * 640)  # 2 code units each
        for too_long in ("x" * 1281, "\U0001f511" * 641):
            res = s.dispatch("vault.add", name="erp", platform="echo", secret=too_long)
            e = failed(res, "SECRET_TOO_LONG")
            assert "2560" in e.message and "Credential Manager" in e.hint
            assert too_long not in res.to_json()
        res = s.dispatch("vault.edit", name="fits", secret="y" * 1281)
        failed(res, "SECRET_TOO_LONG")
        assert sorted(p["name"] for p in ok(s.dispatch("vault.list"))["profiles"]) == [
            "fits",
            "wide",
        ]
    assert sorted(win_keyring.entries.values()) == ["x" * 1280, "\U0001f511" * 640]


@pytest.mark.parametrize("op", ["add", "edit"])
def test_a_secret_that_is_not_text_is_refused_before_it_is_kept(win_keyring, op):
    """A secret read with surrogateescape (bytes that aren't UTF-8 on Linux) or a broken
    paste can hold a lone surrogate. Credential Manager keeps it but can never give it back,
    and keyring re-reads the tenant's entry on every later write, so one such secret would
    block them all: it is refused before it is kept, and never quoted."""
    odd = "pw\udcff"
    with session(secrets=KeyringStore()) as s:
        add_profile(s, "erp", "echo", secret="good")
        if op == "add":
            res = s.dispatch("vault.add", name="odd", platform="echo", secret=odd)
        else:
            res = s.dispatch("vault.edit", name="erp", secret=odd)
        e = failed(res, "SECRET_NOT_TEXT")
        assert e.hint and "udcff" not in res.to_json().lower()
        assert [p["name"] for p in ok(s.dispatch("vault.list"))["profiles"]] == ["erp"]
    assert list(win_keyring.entries.values()) == ["good"]


def test_a_chained_windows_keyring_gets_the_length_check_too(os_keyring):
    """With a second backend installed, keyring answers with its ChainerBackend, which passes
    each call on to Credential Manager: the Windows length rule still applies."""

    class WinVaultKeyring(type(os_keyring)):
        pass

    class ChainerBackend(type(os_keyring)):
        backends = (WinVaultKeyring(),)

    keyring.set_keyring(ChainerBackend())  # os_keyring puts the old backend back
    with session(secrets=KeyringStore()) as s:
        res = s.dispatch("vault.add", name="erp", platform="echo", secret="x" * 1281)
        failed(res, "SECRET_TOO_LONG")
        assert ok(s.dispatch("vault.list"))["profiles"] == []


def test_other_keyrings_keep_a_long_secret(os_keyring):
    with session(secrets=KeyringStore()) as s:
        add_profile(s, "pem", "echo", secret="k" * 5000)
    assert list(os_keyring.entries.values()) == ["k" * 5000]


@pytest.mark.parametrize("named", UNLOADABLE_BACKENDS)
def test_a_keyring_backend_that_does_not_load_is_keyring_unavailable(monkeypatch, named):
    """PYTHON_KEYRING_BACKEND names a backend keyring can't load: each store call is
    KEYRING_UNAVAILABLE with its hint (naming the variable and the error's type, never the
    variable's value), and a failed add leaves nothing."""
    backend_from_env(monkeypatch, named)
    with session(secrets=KeyringStore()) as s:
        res = s.dispatch("vault.add", name="erp", platform="echo", secret=SECRET)
        e = failed(res, "KEYRING_UNAVAILABLE")
        assert "PYTHON_KEYRING_BACKEND" in e.message and "PYTHON_KEYRING_BACKEND" in e.hint
        assert named not in f"{e.message} {e.hint}" and SECRET not in res.to_json()
        assert ok(s.dispatch("vault.list"))["profiles"] == []
        assert ok(s.dispatch("artifacts.find", type="profile", status="all"))["artifacts"] == []
    for call in (
        lambda store: store.get("debox/t", "k"),
        lambda store: store.set("debox/t", "k", SECRET),
        lambda store: store.delete("debox/t", "k"),
    ):
        with pytest.raises(DeboxError) as refused:
            call(KeyringStore())
        assert refused.value.code == "KEYRING_UNAVAILABLE"
        assert named not in str(refused.value) and SECRET not in str(refused.value)
