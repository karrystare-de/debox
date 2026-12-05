"""Connection vault (``vault.*``) and ``profile=`` resolution for ``db.*``, with a fake adapter."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

import pytest

from debox.cli import main
from debox.contracts import Status, Target
from debox.handlers import build_dispatcher
from debox.modules.database import (
    AdapterRegistry,
    ConnectionReport,
    DatabaseAdapter,
    Diagnosis,
    Stage,
)
from debox.state import inventory


@dataclass
class FakeSettings:
    params: dict

    def target(self) -> dict:
        return {"platform": "fake", "user": self.params.get("user")}

    def result_target(self) -> Target:
        return Target(
            platform="fake", profile=self.params.get("profile"), user=self.params.get("user")
        )


class RecordingProbe:
    def __init__(self) -> None:
        self.seen: list[dict] = []

    def run(self, settings):
        self.seen.append(settings.params)
        return ConnectionReport([Stage("login", "passed", 1.0)])


class FakeAdapter(DatabaseAdapter):
    platform = "fake"
    connection_params = frozenset({"host", "user", "password_env", "timeout", "profile"})

    def __init__(self) -> None:
        self.connection_probe = RecordingProbe()

    def check_driver(self):
        pass

    def resolve_settings(self, params):
        return FakeSettings(dict(params))

    def connect(self, settings):
        raise AssertionError("not used")

    def diagnose(self, exc, settings=None):
        return Diagnosis("FAKE", "unknown", type(exc).__name__, None)


@pytest.fixture
def adapter():
    return FakeAdapter()


@pytest.fixture
def run(tmp_path, adapter):
    home = tmp_path / "home"

    def run(operation, **params):
        with build_dispatcher({"home": str(home)}, adapters=AdapterRegistry([adapter])) as d:
            return d.dispatch(operation, params)

    run.home = home
    return run


def add(run, name="dev", **extra):
    params = {"host": "db1", "user": "reader", "password_env": "DEV_PW"}
    out = run("vault.add", name=name, platform="fake", params=params, **extra)
    assert out.result.status is Status.SUCCESS, out.result.errors
    return out.report


def code(out):
    return out.result.errors[0].code


def test_add_show_and_list(run):
    created = add(run, environment="dev", tags=["team-a"])
    shown = run("vault.show", name="dev").report
    assert shown["id"] == created["id"]
    assert shown["params"] == {"host": "db1", "user": "reader", "password_env": "DEV_PW"}
    assert (shown["secret_ref"], shown["classification"], shown["tags"]) == (
        None,
        "internal",
        ["team-a"],
    )
    listed = run("vault.list", tag="team-a").report["profiles"]
    assert [p["name"] for p in listed] == ["dev"]
    assert run("vault.list", tag="other").report["profiles"] == []


@pytest.mark.parametrize("key", ["password", "PWD", "secret", "secret_key"])
def test_secret_keys_are_refused(run, key):
    out = run("vault.add", name="dev", platform="fake", params={"user": "u", key: "hunter2"})
    assert code(out) == "SECRET_IN_SETTINGS"
    assert "hunter2" not in out.result.to_json()


@pytest.mark.parametrize(
    "params, expected",
    [
        ({"colour": "red"}, "UNKNOWN_PARAMS"),
        ({"profile": "x"}, "UNKNOWN_PARAMS"),
        ({"user": ["a"]}, "INVALID_PARAMS"),
    ],
)
def test_params_are_checked_against_the_adapter(run, params, expected):
    assert code(run("vault.add", name="dev", platform="fake", params=params)) == expected


def test_unknown_platform_and_bad_names_are_refused(run):
    assert code(run("vault.add", name="dev", platform="db2")) == "UNKNOWN_PLATFORM"
    assert code(run("vault.add", name="../x", platform="fake")) == "BAD_PROFILE_NAME"
    add(run)
    assert code(run("vault.add", name="dev", platform="fake")) == "PROFILE_EXISTS"


def test_rename_keeps_the_id_and_the_old_name_as_an_alias(run):
    created = add(run)
    renamed = run("vault.rename", name="dev", new_name="dev-main").report
    assert (renamed["id"], renamed["name"], renamed["aliases"]) == (
        created["id"],
        "dev-main",
        ["dev"],
    )
    for ref in ("dev", "dev-main", created["id"]):
        assert run("vault.show", name=ref).report["id"] == created["id"]
    # The alias still reserves the name, but its own profile can take it back.
    assert code(run("vault.add", name="dev", platform="fake")) == "PROFILE_EXISTS"
    back = run("vault.rename", name="dev-main", new_name="dev").report
    assert (back["name"], back["aliases"]) == ("dev", ["dev-main"])


def test_clone_gets_a_new_id_and_no_secret(run):
    created = add(run, environment="dev")
    clone = run("vault.clone", name="dev", new_name="dev2").report
    assert clone["id"] != created["id"]
    assert (clone["params"], clone["environment"], clone["secret_ref"]) == (
        created["params"],
        "dev",
        None,
    )


def test_edit_merges_params_and_none_removes_a_key(run):
    add(run)
    out = run("vault.edit", name="dev", params={"host": "db2", "password_env": None})
    assert out.report["params"] == {"host": "db2", "user": "reader"}
    assert code(run("vault.edit", name="dev", params={"pwd": "x"})) == "SECRET_IN_SETTINGS"
    assert code(run("vault.edit", name="dev")) == "MISSING_PARAMS"


def test_search_matches_every_word_across_fields_and_aliases(run):
    add(run, name="books", environment="prod", tags=["finance"])
    add(run, name="other")
    run("vault.rename", name="books", new_name="ledger")

    def names(text):
        return [p["name"] for p in run("vault.search", text=text).report["profiles"]]

    assert names("FINANCE prod") == ["ledger"]
    assert names("books") == ["ledger"]  # through the alias
    assert names("finance staging") == []
    assert names("reader") == ["ledger", "other"]


def test_classification_defaults_from_settings_by_environment(run):
    run("state.init")
    assert add(run, environment="prod")["classification"] == "confidential"
    assert add(run, name="x", environment="lab")["classification"] == "internal"
    assert (
        add(run, name="y", environment="prod", classification="public")["classification"]
        == "public"
    )


def test_db_profile_merges_stored_params_under_explicit_ones(run, adapter):
    created = add(run)
    run("vault.rename", name="dev", new_name="dev-main")
    out = run("db.connection_test", profile="dev", host="override")  # by alias, no platform
    assert out.result.status is Status.SUCCESS
    assert adapter.connection_probe.seen[-1] == {
        "host": "override",
        "user": "reader",
        "password_env": "DEV_PW",
        "profile": "dev-main",
    }
    assert out.result.target == Target(platform="fake", profile="dev-main", user="reader")

    con = sqlite3.connect(run.home / "vault" / "credentials.sqlite")
    rows = con.execute("SELECT profile_id, operation, run_id FROM access_history").fetchall()
    con.close()
    assert rows == [(created["id"], "db.connection_test", out.result.run_id)]


def test_db_profile_failures(run):
    assert code(run("db.connection_test", profile="dev")) == "PROFILE_NOT_FOUND"
    assert not (run.home / "vault").exists()  # resolving never creates the vault
    add(run)
    assert code(run("db.connection_test", profile="nope")) == "PROFILE_NOT_FOUND"
    out = run("db.connection_test", profile="dev", platform="oracle")
    assert code(out) == "PROFILE_PLATFORM_MISMATCH"
    run("vault.archive", name="dev")
    assert code(run("db.connection_test", profile="dev")) == "PROFILE_ARCHIVED"
    assert run("vault.list").report["profiles"] == []
    assert [p["name"] for p in run("vault.list", include_archived=True).report["profiles"]] == [
        "dev"
    ]


def test_vault_files_are_classified_state():
    assert inventory.classify("vault/credentials.sqlite").cls == inventory.PRIMARY
    assert inventory.classify("vault/credentials.sqlite-wal").cls == inventory.REBUILDABLE


def test_cli_add_show_and_db_profile(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "home"))
    argv = ["vault", "add", "dev", "--platform", "oracle", "--param", "dsn=db1/svc"]
    assert main([*argv, "--param", "user=reader", "--tag", "t", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "success"
    assert main(["vault", "edit", "dev", "--unset", "dsn", "--env", "dev"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert (shown["params"], shown["environment"], shown["tags"]) == (
        {"user": "reader"},
        "dev",
        ["t"],
    )
    assert main(["vault", "add", "bad", "--platform", "oracle", "--param", "password=x"]) == 2
