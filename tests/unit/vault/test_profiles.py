"""Profiles through the Dispatcher: add, edit, show, list, archive; settings and connector checks;
the profile artifact; and that a secret is never in a report, an error or a run."""

from __future__ import annotations

import pytest
from tests.unit.vault.vault_helpers import SECRET, failed, ok, run_rows, session

from debox.contracts import Status
from debox.testing import MemorySecrets, add_profile


@pytest.fixture
def s():
    with session() as s:
        yield s


def test_add_show_list_and_archive(s):
    rep = ok(
        s.dispatch(
            "vault.add",
            name="erp-dev",
            platform="echo",
            settings={"host": "db1", "port": 1521, "ssl": True},
            secret=SECRET,
            tag="dev",
            connector={"greeting": "hello"},
        )
    )
    assert (rep["name"], rep["platform"], rep["environment"]) == ("erp-dev", "echo", "dev")
    assert rep["settings"] == {"host": "db1", "port": 1521, "ssl": True}
    assert rep["connector"] == {"greeting": "hello"}
    assert rep["has_secret"] is True and rep["classification"] == "internal"
    assert rep["artifact_id"] and "note" not in rep
    assert ok(s.dispatch("vault.show", name="erp-dev")) == {
        k: v for k, v in rep.items() if k != "note"
    }
    add_profile(s, "warehouse", "echo", tag="prod")
    listed = ok(s.dispatch("vault.list"))["profiles"]
    assert [(r["name"], r["environment"], r["classification"]) for r in listed] == [
        ("erp-dev", "dev", "internal"),
        ("warehouse", "prod", "confidential"),  # VaultConfig.classification_by_environment
    ]
    assert [r["name"] for r in ok(s.dispatch("vault.list", tag="prod"))["profiles"]] == [
        "warehouse"
    ]
    gone = ok(s.dispatch("vault.archive", name="erp-dev"))
    assert gone["name"] == "erp-dev" and gone["archived_at"]
    assert [r["name"] for r in ok(s.dispatch("vault.list"))["profiles"]] == ["warehouse"]
    e = failed(s.dispatch("vault.show", name="erp-dev"), "PROFILE_ARCHIVED")
    assert "debox vault add erp-dev --platform echo" in e.hint
    found = ok(s.dispatch("artifacts.find", type="profile", status="all"))["artifacts"]
    assert {(a["name"], a["status"]) for a in found} == {
        ("erp-dev", "archived"),
        ("warehouse", "active"),
    }


def test_a_profile_without_a_secret_says_how_to_give_one(s):
    rep = ok(s.dispatch("vault.add", name="plain", platform="echo"))
    assert rep["has_secret"] is False
    assert "debox vault edit plain --secret -" in rep["note"]


def test_add_refuses_a_taken_name_and_a_bad_one(s):
    add_profile(s, "erp", "echo")
    e = failed(s.dispatch("vault.add", name="erp", platform="echo"), "PROFILE_EXISTS")
    assert "vault edit erp" in e.hint and "vault archive erp" in e.hint
    failed(s.dispatch("vault.add", name="no spaces", platform="echo"), "INVALID_NAME")
    failed(s.dispatch("vault.add", name="x", platform="echo", tag="Prod!"), "INVALID_NAME")
    e = failed(s.dispatch("vault.add", name="x", platform="echo", secret=""), "INVALID_PARAMS")
    assert "--secret" in e.hint


def test_a_name_is_free_again_after_archive_with_a_new_id():
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        old = add_profile(s, "erp", "echo", secret="old-one")
        ok(s.dispatch("vault.archive", name="erp"))
        new = add_profile(s, "erp", "echo", secret="new-one")
    assert new["id"] != old["id"] and new["artifact_id"] != old["artifact_id"]
    # archive deleted the old entry (nothing reads an archived profile's secret); each entry
    # is keyed by its own profile's id
    assert secrets.entries == {("debox/t", new["id"]): "new-one"}


def test_unknown_profile_has_a_close_name(s):
    add_profile(s, "warehouse", "echo")
    e = failed(s.dispatch("vault.show", name="warehose"), "PROFILE_NOT_FOUND")
    assert "'warehouse'" in e.hint and "debox vault list" in e.hint


SECRET_NAMES = (
    *("password", "PWD", "passwd", "secret", "secret_key", "Secret2"),
    *("passphrase", "token", "access_token", "API_KEY", "apikey", "private_key", "PrivateKey"),
    *("credential", "Credentials"),
)


@pytest.mark.parametrize("key", SECRET_NAMES)
def test_secret_in_settings_is_refused_naming_the_key_never_the_value(s, key):
    for res in (
        s.dispatch("vault.add", name="erp", platform="echo", settings={key: SECRET}),
        s.dispatch(
            "vault.edit",
            name=add_profile(s, f"e{len(key)}", "echo")["name"],
            settings={key: SECRET},
        ),
    ):
        e = failed(res, "SECRET_IN_SETTINGS")
        assert key in e.message and "--secret" in e.hint
        assert SECRET not in res.to_json()
    assert SECRET not in run_rows(s)


@pytest.mark.parametrize("key", SECRET_NAMES)
def test_a_secret_name_deep_in_a_param_is_redacted_in_run_history(s, key):
    """The run is recorded before the connector check refuses it: no value under a secret's
    name reaches it, at any depth."""
    connector = {"auth": [{"user": "reader", key: SECRET}]}
    res = s.dispatch("vault.add", name="erp", platform="echo", connector=connector)
    assert res.status is Status.FAILED
    rows = run_rows(s)
    assert SECRET not in rows and "reader" in rows


def test_names_that_only_look_like_a_secret_are_settings(s):
    settings = {"token_url": "https://idp/token", "keyspace": "ks1", "tokens_per_call": 5}
    rep = ok(s.dispatch("vault.add", name="api", platform="echo", settings=settings))
    assert rep["settings"] == settings


def test_settings_take_scalars_and_plain_names(s):
    e = failed(
        s.dispatch("vault.add", name="x", platform="echo", settings={"hosts": ["a", "b"]}),
        "INVALID_PARAMS",
    )
    assert "hosts" in e.message
    e = failed(
        s.dispatch("vault.add", name="x", platform="echo", settings={"service-name": "a"}),
        "INVALID_PARAMS",
    )
    assert "'service-name'" in e.message and "<PREFIX>_<SETTING>" in e.hint


def test_connector_values_validated_via_schema_op(s):
    rep = ok(
        s.dispatch(
            "vault.add", name="good", platform="echo", connector={"greeting": "yo", "retries": 2}
        )
    )
    assert rep["connector"] == {"greeting": "yo", "retries": 2}
    res = s.dispatch("vault.add", name="bad", platform="echo", connector={"greting": "yo"})
    e = failed(res, "INVALID_CONFIG")
    assert "greting" in e.message and "greeting" in e.hint  # the core's close name
    res = s.dispatch("vault.add", name="bad", platform="echo", connector={"retries": "x"})
    failed(res, "INVALID_CONFIG")
    assert ok(s.dispatch("vault.list"))["profiles"][0]["name"] == "good"  # nothing else added
    # the check ran as a child of vault, in the module that owns the platform
    rows = run_rows(s)
    assert '"echo.connector_schema"' in rows
    # edit checks the merged values too
    failed(s.dispatch("vault.edit", name="good", connector={"retries": "many"}), "INVALID_CONFIG")
    rep = ok(s.dispatch("vault.edit", name="good", connector={"retries": None}))
    assert rep["connector"] == {"greeting": "yo"} and rep["changed"] == ["connector"]


def test_an_unowned_platform_names_the_owned_ones(s):
    e = failed(s.dispatch("vault.add", name="x", platform="ecco"), "PROFILE_PLATFORM_UNOWNED")
    assert "`echo`" in e.hint and "Platforms available: echo" in e.hint
    assert ok(s.dispatch("vault.list"))["profiles"] == []


def test_edit_merges_settings_and_changes_the_secret():
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        old = add_profile(s, "erp", "echo", settings={"host": "db1", "port": 1})
        rep = ok(
            s.dispatch(
                "vault.edit", name="erp", settings={"host": "db2", "port": None}, secret=SECRET
            )
        )
        assert rep["settings"] == {"host": "db2"} and rep["has_secret"] is True
        assert rep["changed"] == ["secret", "settings"]
        assert rep["id"] == old["id"] and rep["updated_at"] >= old["updated_at"]
        assert secrets.entries == {("debox/t", old["id"]): SECRET}
        e = failed(s.dispatch("vault.edit", name="erp"), "INVALID_PARAMS")
        assert "--settings host=db2" in e.hint
        e = failed(s.dispatch("vault.edit", name="erp", secret=""), "INVALID_PARAMS")
        assert "keep" in e.hint and "without one" not in e.hint  # edit can't remove one
        assert SECRET not in run_rows(s)


def test_a_new_tag_raises_the_classification_never_lowers_it(s):
    add_profile(s, "erp", "echo")
    rep = ok(s.dispatch("vault.edit", name="erp", tag="prod"))
    assert (rep["environment"], rep["classification"]) == ("prod", "confidential")
    artifact = ok(s.dispatch("artifacts.get", id=rep["artifact_id"]))
    assert artifact["classification"] == "confidential"
    rep = ok(s.dispatch("vault.edit", name="erp", tag=""))
    assert (rep["environment"], rep["classification"]) == (None, "confidential")
    rep = ok(s.dispatch("vault.edit", name="erp", classification="internal"))
    assert rep["classification"] == "internal"
    assert ok(s.dispatch("artifacts.get", id=rep["artifact_id"]))["classification"] == "internal"


def test_a_failed_register_undoes_the_profile_and_its_secret():
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        add_profile(s, "taken", "echo")
        ok(s.dispatch("vault.archive", name="taken"))
        # its artifact made active again: the next register of that name is refused
        (art,) = ok(s.dispatch("artifacts.find", type="profile", status="all"))["artifacts"]
        ok(s.dispatch("artifacts.set_status", id=art["id"], status="active"))
        res = s.dispatch("vault.add", name="taken", platform="echo", secret=SECRET)
        assert res.status is Status.FAILED and res.errors[0].hint
        assert ok(s.dispatch("vault.list"))["profiles"] == []
        assert secrets.entries == {}  # the stored secret was undone too
        assert SECRET not in res.to_json() and SECRET not in run_rows(s)


def test_last_names_the_newest_profile(s):
    add_profile(s, "first", "echo")
    add_profile(s, "second", "echo")
    assert ok(s.dispatch("vault.show", name="@last"))["name"] == "second"


def test_profile_secret_never_in_output_or_runs(s):
    results = [
        s.dispatch("vault.add", name="erp", platform="echo", secret=SECRET, settings={"h": 1}),
        s.dispatch("vault.show", name="erp"),
        s.dispatch("vault.list"),
        s.dispatch("vault.edit", name="erp", secret=SECRET + "-2"),
        s.dispatch("vault.add", name="erp", platform="echo", secret=SECRET),  # fails: exists
        s.dispatch("vault.add", name="x", platform="ecco", secret=SECRET),  # fails: unowned
        s.dispatch("vault.archive", name="erp"),
    ]
    for res in results:
        text = res.to_json() + repr(res)
        assert SECRET not in text
        assert all(SECRET not in f"{i.message} {i.hint}" for i in (*res.errors, *res.warnings))
    assert SECRET not in run_rows(s)
    assert SECRET not in repr(s.dispatcher)
