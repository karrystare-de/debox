"""`vault doctor` through the Dispatcher: each finding with its fix, a clean vault, and that it
reads only and never shows a secret."""

from __future__ import annotations

import sys

import keyring.backends.fail
import keyring.backends.null
import keyring.core
import pytest
from tests.unit.vault.vault_helpers import (
    ASKER,
    SECRET,
    RefusingSecrets,
    no_leak,
    ok,
    session,
    three_profiles,
)

from debox.contracts import Status
from debox.core.ids import new_id
from debox.testing import MemorySecrets, add_profile, inline_session
from debox.vault.catalog import VaultCatalog
from debox.vault.types.keyring.store import KeyringStore


class BrokenSecrets(MemorySecrets):
    """A store that says it can keep no secret, as keyring's fail backend does."""

    def unusable(self) -> str | None:
        return "the store keeps nothing"


def doctor(s) -> tuple[dict, dict[str, list]]:
    """The doctor's report, and its findings by code."""
    res = s.dispatch("vault.doctor")
    assert res.status is Status.SUCCESS, res.errors
    by_code: dict[str, list] = {}
    for f in res.report["findings"]:
        by_code.setdefault(f["code"], []).append(f)
    assert [w.code for w in res.warnings] == [f["code"] for f in res.report["findings"]]
    no_leak(res, s)
    return dict(res.report), by_code


def edit_row(s, name: str, **changes) -> None:
    """Change a profile's row behind the vault's back (a plugin upgrade, a lost artifact)."""
    with VaultCatalog.for_tenant(s.context) as cat:
        cat.update(cat.active(name).id, **changes)


def test_a_clean_vault_finds_nothing():
    with session() as s:
        three_profiles(s)
        report, found = doctor(s)
        assert (report["profiles"], report["found"], found) == (2, 0, {})
        assert report["secret_store"] == {"usable": True, "code": None, "why": None, "fix": None}


@pytest.mark.parametrize("plain", [0, 2])
def test_an_unusable_store_with_no_secret_to_keep_is_a_note_not_a_finding(plain):
    """A fresh headless machine (keyring's fail backend) whose profiles hold no secret: the
    report says so, and no warning makes `debox doctor` exit 5."""
    with session(secrets=BrokenSecrets()) as s:
        for i in range(plain):
            add_profile(s, f"plain{i}", "echo")
        res = s.dispatch("vault.doctor")
        assert res.status is Status.SUCCESS and res.warnings == ()
        assert res.report["found"] == 0
        store = res.report["secret_store"]
        assert (store["usable"], store["code"]) == (False, "SECRET_STORE_UNUSABLE")
        assert "keeps nothing" in store["why"] and "PYTHON_KEYRING_BACKEND" in store["fix"]


def test_a_keyring_that_does_not_load_is_a_note_too(monkeypatch):
    monkeypatch.setattr(keyring.core, "_keyring_backend", None)
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "no_such_module.Keyring")
    with session(secrets=KeyringStore()) as s:
        res = s.dispatch("vault.doctor")  # no crash
        assert res.status is Status.SUCCESS and res.warnings == ()
        assert res.report["secret_store"]["usable"] is False


def test_an_unusable_store_is_one_finding():
    with session(secrets=BrokenSecrets()) as s:
        add_profile(s, "erp", "echo")  # no secret: the store is never asked
        edit_row(s, "erp", has_secret=True)
        add_profile(s, "crm", "echo")
        edit_row(s, "crm", has_secret=True)
        report, found = doctor(s)
        (f,) = found["SECRET_STORE_UNUSABLE"]
        assert f["profile"] is None and "keeps nothing" in f["why"]
        assert "2 profile(s) have a secret" in f["why"]
        assert "PYTHON_KEYRING_BACKEND" in f["fix"]
        assert report["found"] == 1  # not one per profile
        assert report["secret_store"]["usable"] is False


@pytest.mark.parametrize("backend", [keyring.backends.fail.Keyring, keyring.backends.null.Keyring])
def test_keyrings_fail_and_null_backends_are_unusable(os_keyring, backend):
    keyring.set_keyring(backend())
    why = KeyringStore().unusable()
    assert why and backend.__module__ in why


@pytest.mark.parametrize(
    "named",
    [
        "no_such_module.Keyring",  # ModuleNotFoundError
        "keyring.backends.fail.NoSuchClass",  # AttributeError
        "nodot",  # ValueError: an empty module name
        "keyring.backends.macOS.Keyring" if sys.platform != "darwin" else "nodot",  # RuntimeError
    ],
)
def test_a_keyring_backend_that_does_not_load_is_unusable(monkeypatch, named):
    """PYTHON_KEYRING_BACKEND names a backend keyring can't load: keyring raises (its
    `load_env` catches only KeyError). The reason names the variable, never its value."""
    monkeypatch.setattr(keyring.core, "_keyring_backend", None)  # load it again, from the env
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", named)
    why = KeyringStore().unusable()
    assert why and "PYTHON_KEYRING_BACKEND" in why and named not in why


def test_a_real_keyring_and_the_memory_store_are_usable(os_keyring):
    assert KeyringStore().unusable() is None
    assert MemorySecrets().unusable() is None


def test_a_secret_whose_entry_is_gone():
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        erp = add_profile(s, "erp", "echo", secret=SECRET)
        add_profile(s, "crm", "echo", secret=SECRET)
        del secrets.entries[("debox/t", erp["id"])]
        _, found = doctor(s)
        (f,) = found["SECRET_UNAVAILABLE"]
        assert f["profile"] == "erp" and f["fix"] == "Set it again: debox vault edit erp --secret -"


def test_a_store_that_fails_to_answer_is_one_finding():
    secrets = RefusingSecrets()
    with session(secrets=secrets) as s:
        add_profile(s, "erp", "echo", secret=SECRET)
        add_profile(s, "crm", "echo", secret=SECRET)
        secrets.refuse.add("get")
        report, found = doctor(s)
        (f,) = found["KEYRING_UNAVAILABLE"]
        assert f["profile"] is None and "Unlock" in f["fix"] and report["found"] == 1


def test_a_platform_no_plugin_provides_any_more():
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        add_profile(s, "erp", "echo", secret=SECRET)
    with inline_session("t", modules=(ASKER,), secrets=secrets) as s:  # echo is gone
        _, found = doctor(s)
        (f,) = found["PROFILE_PLATFORM_UNOWNED"]
        assert f["profile"] == "erp" and "'echo'" in f["why"]
        assert "debox vault archive erp" in f["fix"]


def test_connector_values_the_plugin_refuses_now():
    with session() as s:
        add_profile(s, "erp", "echo", connector={"retries": 2})
        edit_row(s, "erp", connector={"retries": 2, "greting": "yo"})  # a plugin upgrade
        _, found = doctor(s)
        (f,) = found["PROFILE_CONNECTOR_INVALID"]
        assert f["profile"] == "erp" and "greting" in f["why"]
        assert "debox vault edit erp --connector" in f["fix"]


def test_a_profile_without_its_artifact():
    with session() as s:
        add_profile(s, "erp", "echo")
        add_profile(s, "crm", "echo")
        edit_row(s, "erp", artifact_id=None)
        edit_row(s, "crm", artifact_id=new_id())  # an artifact the catalog never had
        _, found = doctor(s)
        assert sorted(f["profile"] for f in found["PROFILE_ARTIFACT_MISSING"]) == ["crm", "erp"]
        assert all("debox artifacts doctor" in f["fix"] for f in found["PROFILE_ARTIFACT_MISSING"])


def test_the_doctor_reads_only_and_never_shows_a_secret():
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        three_profiles(s)
        before = (ok(s.dispatch("vault.list")), dict(secrets.entries))
        doctor(s)  # no_leak: no secret in the result or any run
        assert (ok(s.dispatch("vault.list")), dict(secrets.entries)) == before
