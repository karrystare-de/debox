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
    backend_from_env,
    failed,
    ok,
    session,
)

import debox_echo
from debox import modules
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
    assert ("debox/acme", a["id"]) in os_keyring.entries  # archive keeps the entry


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
