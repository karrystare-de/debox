"""Metadata-only profile export and import (``vault.export``, ``vault.import``)."""

from __future__ import annotations

import json

import pytest

from debox.cli import main
from debox.contracts import Status
from debox.handlers import build_dispatcher
from debox.modules.database import AdapterRegistry, DatabaseAdapter, Diagnosis
from debox.vault.profiles import ProfileStore


class FakeAdapter(DatabaseAdapter):
    platform = "fake"
    connection_params = frozenset({"host", "user", "password_env", "profile"})

    def check_driver(self):
        pass

    def resolve_settings(self, params, *, secret=None, prompt=True):
        raise AssertionError("not used")

    def connect(self, settings):
        raise AssertionError("not used")

    def diagnose(self, exc, settings=None):
        return Diagnosis("FAKE", "unknown", type(exc).__name__, None)


def machine(home):
    def run(operation, **params):
        with build_dispatcher({"home": str(home)}, adapters=AdapterRegistry([FakeAdapter()])) as d:
            return d.dispatch(operation, params)

    run.home = home
    return run


@pytest.fixture
def a(tmp_path):
    return machine(tmp_path / "a")


@pytest.fixture
def b(tmp_path):
    return machine(tmp_path / "b")


def add(run, name, host="db1", **extra):
    out = run("vault.add", name=name, platform="fake", params={"host": host, "user": "u"}, **extra)
    assert out.result.status is Status.SUCCESS, out.result.errors
    return out.report


def bind_ref(run, name):
    """Pretend a secret is bound (the keyring itself is covered by test_vault_secrets)."""
    with ProfileStore.open(run.home) as store:
        profile = store.get(name)
        store.update(profile.id, secret_ref=f"keyring:debox/{profile.id}")


def code(out):
    return out.result.errors[0].code


def names(run, **params):
    return [p["name"] for p in run("vault.list", **params).report["profiles"]]


def test_round_trip_keeps_ids_aliases_and_flags_rebinding(a, b, tmp_path):
    dev = add(a, "dev", environment="dev", tags=["t"])
    a("vault.rename", name="dev", new_name="dev-main")
    add(a, "qa")
    bind_ref(a, "dev-main")

    path = tmp_path / "out" / "profiles.json"
    out = a("vault.export", path=str(path))
    assert out.result.status is Status.SUCCESS
    assert out.report["rebind_required"] == ["dev-main"]
    text = path.read_text()
    assert "keyring:" not in text
    document = json.loads(text)
    assert {p["secret_ref"] for p in document["profiles"]} == {None}

    out = b("vault.import", path=str(path))
    assert out.result.status is Status.SUCCESS
    assert sorted(out.report["added"]) == ["dev-main", "qa"]
    assert out.result.warnings[0].code == "REBIND_REQUIRED"
    shown = b("vault.show", name="dev").report  # the alias came along
    assert (shown["id"], shown["name"], shown["environment"], shown["tags"]) == (
        dev["id"],
        "dev-main",
        "dev",
        ["t"],
    )
    assert shown["secret_ref"] is None


def test_export_refuses_existing_files_and_worktrees(a, tmp_path):
    add(a, "dev")
    path = tmp_path / "p.json"
    assert a("vault.export", path=str(path)).result.status is Status.SUCCESS
    assert code(a("vault.export", path=str(path))) == "FILE_EXISTS"
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    assert code(a("vault.export", path=str(tmp_path / "repo" / "p.json"))) == "PATH_IN_SOURCE_TREE"
    assert code(a("vault.export", path=str(tmp_path / "x.json"), tag="none")) == "NO_PROFILES"


@pytest.fixture
def conflicted(a, b, tmp_path):
    add(a, "dev", host="from-a")
    add(a, "qa")
    path = tmp_path / "p.json"
    a("vault.export", path=str(path))
    existing = add(b, "dev", host="from-b")
    bind_ref(b, "dev")
    return path, existing


def test_conflicts_without_a_choice_import_nothing(b, conflicted):
    path, _ = conflicted
    out = b("vault.import", path=str(path))
    assert code(out) == "IMPORT_CONFLICTS"
    assert names(b) == ["dev"]  # qa, which did not conflict, was not imported either


def test_skip_rename_and_replace(b, conflicted):
    path, existing = conflicted
    out = b("vault.import", path=str(path), on_conflict="skip")
    assert (out.report["added"], out.report["skipped"]) == (["qa"], ["dev"])
    assert b("vault.show", name="dev").report["params"]["host"] == "from-b"

    out = b("vault.import", path=str(path), on_conflict="rename")
    assert out.report["renamed"] == [
        {"from": "dev", "to": "dev-imported"},
        {"from": "qa", "to": "qa-imported"},
    ]
    assert b("vault.show", name="dev-imported").report["params"]["host"] == "from-a"

    out = b("vault.import", path=str(path), on_conflict="replace")
    assert sorted(out.report["replaced"]) == ["dev", "qa"]
    replaced = b("vault.show", name="dev").report
    assert (replaced["id"], replaced["params"]["host"]) == (existing["id"], "from-a")
    assert replaced["secret_ref"] is not None  # same platform: the binding still applies


@pytest.mark.parametrize(
    "change, expected",
    [
        (lambda p: p["params"].update(password="x"), "SECRET_IN_SETTINGS"),
        (lambda p: p.update(platform="db2"), "UNKNOWN_PLATFORM"),
        (lambda p: p.update(secret_ref="keyring:debox/x"), "BAD_IMPORT"),
        (lambda p: p.update(name="../x"), "BAD_IMPORT"),
    ],
)
def test_one_bad_entry_imports_nothing(a, b, tmp_path, change, expected):
    add(a, "dev")
    add(a, "qa")
    path = tmp_path / "p.json"
    a("vault.export", path=str(path))
    document = json.loads(path.read_text())
    change(document["profiles"][1])
    path.write_text(json.dumps(document))
    assert code(b("vault.import", path=str(path))) == expected
    assert names(b) == []


@pytest.mark.parametrize(
    "document",
    [
        {"format": "other", "schema_version": 1, "profiles": []},
        {"format": "debox.vault.profiles", "schema_version": 2, "profiles": []},
        {"format": "debox.vault.profiles", "schema_version": 1, "profiles": {}},
    ],
)
def test_foreign_or_newer_files_are_refused(b, tmp_path, document):
    path = tmp_path / "p.json"
    path.write_text(json.dumps(document))
    assert code(b("vault.import", path=str(path))) == "BAD_IMPORT"
    path.write_text("not json")
    assert code(b("vault.import", path=str(path))) == "BAD_IMPORT"
    assert code(b("vault.import", path=str(tmp_path / "missing.json"))) == "FILE_NOT_FOUND"


def test_cli_export_and_import(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "a"))
    assert main(["vault", "add", "dev", "--platform", "oracle", "--param", "user=u"]) == 0
    assert main(["vault", "export", str(tmp_path / "p.json")]) == 0
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "b"))
    assert main(["vault", "import", str(tmp_path / "p.json")]) == 0
    assert main(["vault", "import", str(tmp_path / "p.json")]) == 2  # now it conflicts
    assert main(["vault", "import", str(tmp_path / "p.json"), "--on-conflict", "skip"]) == 0
