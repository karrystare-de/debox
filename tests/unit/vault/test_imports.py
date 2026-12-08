"""`vault import` through the Dispatcher: the round trip, the child's bytes, conflicts, the dry
run, refusals per profile, and main's old metadata-only export."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest
from tests.unit.vault.vault_helpers import (
    PASSPHRASE,
    SECRET,
    RefusingSecrets,
    ask,
    failed,
    no_leak,
    ok,
    run_rows,
    session,
    three_profiles,
)

from debox.contracts import Status
from debox.runs.catalog import RunCatalog
from debox.testing import MemorySecrets, add_profile
from debox.vault import portable
from debox.vault.portable import Entry

pytestmark = pytest.mark.usefixtures("fast_kdf")


def export(tmp_path: Path, *entries: Entry, name: str = "v.dbxvault") -> Path:
    """An export file holding `entries`, as `vault export` writes one."""
    path = tmp_path / name
    path.write_bytes(portable.seal(portable.document(entries, exported_at="t"), PASSPHRASE))
    return path


def entry(name: str, **changes: Any) -> Entry:
    base: dict[str, Any] = {
        "name": name,
        "platform": "echo",
        "tag": None,
        "settings": {"host": "db1"},
        "connector": {},
        "classification": None,
        "secret": f"{SECRET}-{name}",
    }
    return Entry(**{**base, **changes})


def state(s, secrets: MemorySecrets) -> tuple:
    """Everything an import could write: profiles (archived too), artifacts, keyring."""
    with_archived = ok(s.dispatch("artifacts.find", type="profile", status="all"))["artifacts"]
    return (
        ok(s.dispatch("vault.list"))["profiles"],
        sorted((a["name"], a["status"]) for a in with_archived),
        dict(secrets.entries),
    )


def params_of(s, operation: str) -> dict[str, Any]:
    """The params run history kept for the one run of `operation`."""
    with RunCatalog.for_tenant(s.context) as cat:
        (row,) = cat.rows("SELECT params_json FROM runs WHERE operation = ?", (operation,))
    return json.loads(row["params_json"])


def import_(s, path: Path, **params: Any):
    return s.dispatch("vault.import", path=str(path), passphrase=PASSPHRASE, **params)


def test_export_import_round_trip(tmp_path):
    """Into a fresh tenant: settings, connector values, tag, classification and the secret
    survive; each profile is a new artifact there, and its secret is in that tenant's store."""
    out = tmp_path / "v.dbxvault"
    with session("acme") as s:
        three_profiles(s)
        ok(s.dispatch("vault.edit", name="plain", classification="restricted"))
        before = {p["name"]: p for p in ok(s.dispatch("vault.list"))["profiles"]}
        shown = {n: ok(s.dispatch("vault.show", name=n)) for n in before}
        ok(s.dispatch("vault.export", passphrase=PASSPHRASE, path=str(out)))
    secrets = MemorySecrets()
    with session("bravo", environment="dev", secrets=secrets) as s:  # erp is tagged dev
        res = import_(s, out)
        report = ok(res)
        assert (report["added"], report["needs_secret"], report["refused"]) == (
            ["erp", "plain"],
            [],
            [],
        )
        for name, old in shown.items():
            new = ok(s.dispatch("vault.show", name=name))
            keep = ("platform", "environment", "classification", "settings", "connector")
            assert {k: new[k] for k in keep} == {k: old[k] for k in keep}
            assert new["has_secret"] is old["has_secret"] and new["id"] != old["id"]
        erp = ok(s.dispatch("vault.show", name="erp"))
        assert secrets.entries == {("debox/bravo", erp["id"]): SECRET}
        artifacts = ok(s.dispatch("artifacts.find", type="profile"))["artifacts"]
        assert sorted(a["name"] for a in artifacts) == ["erp", "plain"]
        assert set(res.artifacts) == {a["id"] for a in artifacts}
        assert ok(s.dispatch("vault.test", name="erp"))["has_secret"] is True
        assert s.vault.import_  # the facade's name for the keyword op
        no_leak(res, s)


def test_the_facade_imports_too(tmp_path):
    path = export(tmp_path, entry("erp"))
    with session() as s:
        item = s.vault.import_(path=str(path), passphrase=PASSPHRASE)
        assert item["added"] == ["erp"] and item.result.status is Status.SUCCESS


def test_a_child_imports_the_bytes_a_child_export_gave():
    """Backup (Task 35): export's value goes back in through `data`, a child-only param."""
    with session("acme") as s:
        three_profiles(s)
        blob = ask(s, "vault.export", passphrase=PASSPHRASE).value
    with session("bravo") as s:
        res = ask(s, "vault.import", data=blob, passphrase=PASSPHRASE)
        assert ok(res)["added"] == ["erp", "plain"]
        kept = params_of(s, "vault.import")
        assert (kept["data"], kept["passphrase"]) == ("<redacted>", "<redacted>")
        no_leak(res, s)
        e = failed(s.dispatch("vault.import", data=blob, passphrase=PASSPHRASE), "INVALID_PARAMS")
        assert "internal" in e.message  # a person passes a file


def test_import_takes_exactly_one_of_path_and_data(tmp_path):
    path = export(tmp_path, entry("erp"))
    with session() as s:
        e = failed(s.dispatch("vault.import", passphrase=PASSPHRASE), "INVALID_PARAMS")
        assert "--path FILE" in e.hint
        both = ask(s, "vault.import", path=str(path), data=path.read_bytes())
        failed(both, "INVALID_PARAMS")
        e = failed(import_(s, tmp_path / "nope.dbxvault"), "FILE_NOT_FOUND")
        assert "nope.dbxvault" in e.message
        assert ok(s.dispatch("vault.list"))["profiles"] == []


def test_a_file_that_cannot_be_read_is_import_not_read(tmp_path, monkeypatch):
    """A file another program holds open, or a protected folder: IMPORT_NOT_READ names the
    file and the error's type, and nothing is imported."""
    path = export(tmp_path, entry("erp"))
    real_open = Path.open

    def held(self, *args, **kwargs):
        if self == path:
            raise PermissionError(13, f"held open {SECRET}")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", held)
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        res = import_(s, path)
        e = failed(res, "IMPORT_NOT_READ")
        assert path.name in e.message and "PermissionError" in e.message
        assert "another program" in e.hint
        assert state(s, secrets) == ([], [], {})
        no_leak(res, s)


def test_a_file_larger_than_the_cap_is_refused_unread(tmp_path, monkeypatch):
    monkeypatch.setattr(portable, "MAX_IMPORT_BYTES", 100)
    big = tmp_path / "big"
    big.write_bytes(b"x" * 101)
    with session() as s:
        e = failed(import_(s, big), "EXPORT_INVALID")
        assert "larger than" in e.message


def test_an_encrypted_import_without_a_passphrase_is_passphrase_required(tmp_path):
    path = export(tmp_path, entry("erp"))
    with session() as s:
        e = failed(s.dispatch("vault.import", path=str(path)), "PASSPHRASE_REQUIRED")
        assert "--passphrase -" in e.hint


def test_a_wrong_passphrase_imports_nothing(tmp_path):
    path = export(tmp_path, entry("erp"))
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        res = s.dispatch("vault.import", path=str(path), passphrase="not it")
        e = failed(res, "EXPORT_NOT_DECRYPTED")
        assert "passphrase" in e.hint
        assert state(s, secrets) == ([], [], {})
        no_leak(res, s)


OLD = {
    "format": "debox.vault.profiles",
    "schema_version": 1,
    "exported_at": "2026-01-02T03:04:05+00:00",
    "profiles": [
        {"id": "1", "name": "dev", "platform": "echo", "environment": "dev",
         "params": {"dsn": "db1/svc", "user": "reader", "password_env": "DEV_PW"},
         "classification": "internal", "tags": ["team"], "aliases": ["d"],
         "archived_at": None, "secret_ref": None, "rebind_required": True},
        {"id": "2", "name": "files", "platform": "local", "params": {"root": "/data"}},
        {"id": "3", "name": "ora", "platform": "oracle", "params": {}},
        {"id": "4", "name": "gone", "platform": "echo", "archived_at": "2026-01-01T00:00:00"},
        {"id": "5", "name": "leaky", "platform": "echo", "params": {"password": "hunter2"}},
    ],
}  # fmt: skip


def test_mains_old_export_imports_without_a_passphrase_needing_a_secret_where_it_had_one(tmp_path):
    path = tmp_path / "old.json"
    path.write_text(json.dumps(OLD), encoding="utf-8")
    with session() as s:
        res = s.dispatch("vault.import", path=str(path))  # no passphrase: it is plain JSON
        assert res.status is Status.PARTIAL, res.errors
        report = res.report
        assert report["added"] == ["dev"] and report["needs_secret"] == ["dev"]
        refused = {r["name"]: r["code"] for r in report["refused"]}
        assert refused == {
            "files": "PLATFORM_REMOVED",
            "ora": "PROFILE_PLATFORM_UNOWNED",
            "gone": "PROFILE_ARCHIVED",
            "leaky": "SECRET_IN_SETTINGS",
        }
        by_code = {w.code: w for w in res.warnings}
        assert "debox storage copy-in SCOPE PATH" in by_code["PLATFORM_REMOVED"].hint
        assert "echo" in by_code["PROFILE_PLATFORM_UNOWNED"].hint
        assert "debox vault edit dev --secret -" in by_code["NEEDS_SECRET"].hint
        assert all("hunter2" not in f"{w.message} {w.hint}" for w in res.warnings)
        dev = ok(s.dispatch("vault.show", name="dev"))
        assert dev["settings"] == {"dsn": "db1/svc", "user": "reader", "password_env": "DEV_PW"}
        assert (dev["environment"], dev["classification"], dev["has_secret"]) == (
            "dev",
            "internal",
            True,  # rebind_required: it had a secret, which no old export holds
        )
        assert "hunter2" not in res.to_json() + run_rows(s)


def test_a_renamed_profile_needs_its_secret_under_its_new_name(tmp_path):
    path = tmp_path / "old.json"
    path.write_text(json.dumps({**OLD, "profiles": OLD["profiles"][:1]}), encoding="utf-8")
    with session() as s:
        add_profile(s, "dev", "echo")
        res = s.dispatch("vault.import", path=str(path), on_conflict="rename")
        assert ok(res)["renamed"] == [{"from": "dev", "to": "dev-2"}]
        assert res.report["needs_secret"] == ["dev-2"]
        (w,) = res.warnings
        assert "debox vault edit dev-2 --secret -" in w.hint


def test_a_profile_the_vault_would_refuse_is_refused_on_its_own(tmp_path):
    path = export(
        tmp_path,
        entry("good"),
        entry("bad-connector", connector={"greting": "yo"}),
        entry("bad name!"),
        entry("bad-level", classification="secret-ish"),
        entry("bad-tag", tag="Prod!"),
        entry("bad-setting", settings={"service-name": "x"}),
        entry("empty-secret", secret=""),
    )
    with session() as s:
        res = import_(s, path)
        assert res.status is Status.PARTIAL
        assert res.report["added"] == ["good"]
        assert {r["name"]: r["code"] for r in res.report["refused"]} == {
            "bad-connector": "INVALID_CONFIG",
            "bad name!": "INVALID_NAME",
            "bad-level": "INVALID_PARAMS",
            "bad-tag": "INVALID_NAME",
            "bad-setting": "INVALID_PARAMS",
            "empty-secret": "INVALID_PARAMS",
        }
        assert all(w.hint for w in res.warnings)
        (empty,) = [w for w in res.warnings if "'empty-secret'" in w.message]
        assert "debox vault edit empty-secret --secret -" in empty.hint
        assert [p["name"] for p in ok(s.dispatch("vault.list"))["profiles"]] == ["good"]
        no_leak(res, s)


def test_a_profile_that_needs_its_secret_keeps_saying_so(tmp_path):
    """An entry exported without the secret it needs is added with has_secret and no keyring
    entry: vault.secret says how to set it, and vault doctor lists it. An entry with a secret
    keeps it; one with neither has none."""
    path = export(
        tmp_path,
        entry("lost", secret=None, needs_secret=True),
        entry("plain", secret=None),
        entry("erp"),
    )
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        res = import_(s, path)
        assert ok(res)["needs_secret"] == ["lost"]
        shown = {n: ok(s.dispatch("vault.show", name=n)) for n in ("lost", "plain", "erp")}
        assert {n: p["has_secret"] for n, p in shown.items()} == {
            "lost": True,
            "plain": False,
            "erp": True,
        }
        assert secrets.entries == {("debox/t", shown["erp"]["id"]): f"{SECRET}-erp"}
        e = failed(ask(s, "vault.secret", name="lost"), "SECRET_UNAVAILABLE")
        assert "debox vault edit lost --secret -" in e.hint
        assert ok(ask(s, "vault.secret", name="plain")) == {"secret": None}
        found = ok(s.dispatch("vault.doctor"))["findings"]
        assert [(f["profile"], f["code"]) for f in found] == [("lost", "SECRET_UNAVAILABLE")]
        no_leak(res, s)


def test_an_old_export_needs_a_secret_only_where_it_had_one(tmp_path):
    """Main's old export flags each profile that had a secret with `rebind_required`."""
    old = {
        **OLD,
        "profiles": [
            {"name": "had", "platform": "echo", "rebind_required": True},
            {"name": "never", "platform": "echo", "rebind_required": False},
            {"name": "unsaid", "platform": "echo"},
        ],
    }
    path = tmp_path / "old.json"
    path.write_text(json.dumps(old), encoding="utf-8")
    with session() as s:
        res = s.dispatch("vault.import", path=str(path))
        assert ok(res)["needs_secret"] == ["had"]
        has = {n: ok(s.dispatch("vault.show", name=n))["has_secret"] for n in ("had", "never")}
        assert has == {"had": True, "never": False}
        assert ok(s.dispatch("vault.show", name="unsaid"))["has_secret"] is False


def test_an_entry_that_has_its_secret_needs_none(tmp_path):
    path = export(tmp_path, entry("erp", needs_secret=True))  # a file that says both
    with session() as s:
        assert ok(import_(s, path))["needs_secret"] == []
        assert ok(s.dispatch("vault.show", name="erp"))["has_secret"] is True


def _conflicted(tmp_path: Path, s) -> Path:
    """`erp` and `erp-2` exist; the file has erp, erp-2 (both conflict) and new."""
    add_profile(s, "erp", "echo", secret="the-old-secret", settings={"host": "old"})
    add_profile(s, "erp-2", "echo")
    return export(
        tmp_path,
        entry("erp", settings={"host": "new"}),
        entry("erp-2"),
        entry("new"),
    )


def test_conflicts_without_on_conflict_write_nothing(tmp_path):
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        path = _conflicted(tmp_path, s)
        before = state(s, secrets)
        res = import_(s, path)
        e = failed(res, "PROFILE_EXISTS")
        assert "erp, erp-2" in e.message and "--on-conflict skip|rename|replace" in e.hint
        assert state(s, secrets) == before
        no_leak(res, s)


def test_on_conflict_skip(tmp_path):
    with session() as s:
        path = _conflicted(tmp_path, s)
        report = ok(import_(s, path, on_conflict="skip"))
        assert (report["added"], report["skipped"]) == (["new"], ["erp", "erp-2"])
        assert report["conflicts"] == ["erp", "erp-2"]
        assert ok(s.dispatch("vault.show", name="erp"))["settings"] == {"host": "old"}


def test_on_conflict_rename(tmp_path):
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        path = _conflicted(tmp_path, s)
        report = ok(import_(s, path, on_conflict="rename"))
        assert report["added"] == ["new"]
        assert report["renamed"] == [
            {"from": "erp", "to": "erp-3"},  # erp-2 is taken
            {"from": "erp-2", "to": "erp-2-2"},
        ]
        names = [p["name"] for p in ok(s.dispatch("vault.list"))["profiles"]]
        assert names == ["erp", "erp-2", "erp-2-2", "erp-3", "new"]
        renamed = ok(s.dispatch("vault.show", name="erp-3"))
        assert renamed["settings"] == {"host": "new"}
        assert secrets.entries[("debox/t", renamed["id"])] == f"{SECRET}-erp"


def test_on_conflict_replace_archives_the_old_profile(tmp_path):
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        path = _conflicted(tmp_path, s)
        old = ok(s.dispatch("vault.show", name="erp"))
        report = ok(import_(s, path, on_conflict="replace"))
        assert (report["added"], report["replaced"]) == (["new"], ["erp", "erp-2"])
        new = ok(s.dispatch("vault.show", name="erp"))
        assert new["id"] != old["id"] and new["settings"] == {"host": "new"}
        assert secrets.entries[("debox/t", new["id"])] == f"{SECRET}-erp"
        assert ("debox/t", old["id"]) not in secrets.entries  # as an archive deletes it
        artifacts = state(s, secrets)[1]
        assert artifacts.count(("erp", "archived")) == 1 and ("erp", "active") in artifacts


def test_a_replace_that_needs_a_secret_keeps_the_working_one(tmp_path):
    """The incoming entry needs a secret it does not have: the profile it replaces gives its
    own, under the new profile's id. An entry without a secret on purpose replaces it with
    none."""
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        add_profile(s, "erp", "echo", secret="the-old-secret")
        add_profile(s, "crm", "echo", secret="crm-old-secret")
        old = {n: ok(s.dispatch("vault.show", name=n))["id"] for n in ("erp", "crm")}
        path = export(
            tmp_path,
            entry("erp", secret=None, needs_secret=True),
            entry("crm", secret=None),  # no secret, on purpose
        )
        dry = ok(import_(s, path, on_conflict="replace", dry_run=True))
        assert (dry["replaced"], dry["needs_secret"]) == (["erp", "crm"], [])
        res = import_(s, path, on_conflict="replace")
        report = ok(res)
        assert (report["replaced"], report["needs_secret"]) == (["erp", "crm"], [])
        new = {n: ok(s.dispatch("vault.show", name=n)) for n in ("erp", "crm")}
        assert (new["erp"]["has_secret"], new["crm"]["has_secret"]) == (True, False)
        assert secrets.entries == {("debox/t", new["erp"]["id"]): "the-old-secret"}
        assert ok(ask(s, "vault.secret", name="erp")) == {"secret": "the-old-secret"}
        assert all(("debox/t", i) not in secrets.entries for i in old.values())
        assert "the-old-secret" not in res.to_json() + run_rows(s)


def test_a_replace_that_needs_a_secret_the_old_one_lost_still_needs_it(tmp_path):
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        old = add_profile(s, "erp", "echo", secret="the-old-secret")
        del secrets.entries[("debox/t", old["id"])]
        path = export(tmp_path, entry("erp", secret=None, needs_secret=True))
        res = import_(s, path, on_conflict="replace")
        assert ok(res)["needs_secret"] == ["erp"]
        assert ok(s.dispatch("vault.show", name="erp"))["has_secret"] is True
        assert secrets.entries == {}
        failed(ask(s, "vault.secret", name="erp"), "SECRET_UNAVAILABLE")


def test_a_replace_whose_old_secret_cannot_be_deleted_warns(tmp_path):
    secrets = RefusingSecrets()
    with session(secrets=secrets) as s:
        old = add_profile(s, "erp", "echo", secret="the-old-secret")
        secrets.refuse.add("delete")
        res = import_(s, export(tmp_path, entry("erp")), on_conflict="replace")
        assert res.status is Status.SUCCESS and res.report["replaced"] == ["erp"]
        (warn,) = res.warnings
        assert warn.code == "SECRET_NOT_DELETED"
        assert f"service debox/t, user {old['id']}" in warn.hint
        new = ok(s.dispatch("vault.show", name="erp"))
        assert secrets.entries[("debox/t", new["id"])] == f"{SECRET}-erp"
        no_leak(res, s)


def test_a_dry_run_writes_nothing(tmp_path):
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        path = _conflicted(tmp_path, s)
        before = state(s, secrets)
        for on_conflict in ("skip", "rename", "replace"):
            res = import_(s, path, on_conflict=on_conflict, dry_run=True)
            assert res.status is Status.SUCCESS and res.report["dry_run"] is True
            assert res.report["added"] == ["new"]
            assert state(s, secrets) == before
        assert res.report["replaced"] == ["erp", "erp-2"]
        res = import_(s, path, dry_run=True)  # no choice made: the conflicts are reported
        assert res.status is Status.PARTIAL
        assert res.report["conflicts"] == ["erp", "erp-2"] and res.report["added"] == ["new"]
        (w,) = res.warnings
        assert w.code == "PROFILE_EXISTS" and "--on-conflict" in w.hint
        assert state(s, secrets) == before
        no_leak(res, s)


def test_a_dry_run_lists_what_would_be_refused_and_needs_a_secret(tmp_path):
    path = tmp_path / "old.json"
    path.write_text(json.dumps(OLD), encoding="utf-8")
    with session() as s:
        res = s.dispatch("vault.import", path=str(path), dry_run=True)
        assert res.status is Status.PARTIAL
        assert (res.report["added"], res.report["needs_secret"]) == (["dev"], ["dev"])
        assert len(res.report["refused"]) == 4
        assert ok(s.dispatch("vault.list"))["profiles"] == []


def test_a_profile_that_fails_to_import_is_undone_and_the_rest_import(tmp_path):
    secrets = RefusingSecrets("set")
    path = export(tmp_path, entry("with-secret"), entry("without", secret=None))
    with session(secrets=secrets) as s:
        res = import_(s, path)
        assert res.status is Status.PARTIAL
        assert res.report["added"] == ["without"]
        assert res.report["refused"] == [{"name": "with-secret", "code": "KEYRING_UNAVAILABLE"}]
        assert [p["name"] for p in ok(s.dispatch("vault.list"))["profiles"]] == ["without"]
        names = [a["name"] for a in ok(s.dispatch("artifacts.find", type="profile"))["artifacts"]]
        assert names == ["without"]  # the failed one left no artifact


def test_a_replace_that_fails_keeps_the_old_profile(tmp_path):
    secrets = RefusingSecrets()
    with session(secrets=secrets) as s:
        add_profile(s, "erp", "echo", secret="the-old-secret")
        old = ok(s.dispatch("vault.show", name="erp"))
        secrets.refuse.add("set")
        res = import_(s, export(tmp_path, entry("erp")), on_conflict="replace")
        assert res.status is Status.PARTIAL and res.report["replaced"] == []
        assert ok(s.dispatch("vault.show", name="erp")) == old  # active again, unchanged
        art = ok(s.dispatch("artifacts.get", id=old["artifact_id"]))
        assert art["status"] == "active"


def test_secrets_and_the_passphrase_never_in_output_runs_or_logs(tmp_path, caplog):
    """The export/import sibling of test_profile_secret_never_in_output_or_runs."""
    caplog.set_level(logging.DEBUG)
    out = tmp_path / "v.dbxvault"
    with session() as s:
        three_profiles(s)
        results = [
            s.dispatch("vault.export", passphrase=PASSPHRASE, path=str(out)),
            s.dispatch("vault.export", passphrase=PASSPHRASE, path=str(out)),  # exists
            s.dispatch("vault.export", passphrase=PASSPHRASE),  # no path
            ask(s, "vault.export", passphrase=PASSPHRASE),
            import_(s, out),  # conflicts
            import_(s, out, dry_run=True),
            import_(s, out, on_conflict="rename"),
            s.dispatch("vault.import", path=str(out), passphrase=PASSPHRASE + "x"),
            s.dispatch("vault.import", path=str(out)),
            s.dispatch("vault.test", name="erp"),
        ]
        for res in results:
            no_leak(res, s)
            for issue in (*res.errors, *res.warnings):
                assert SECRET not in f"{issue.message} {issue.hint}"
                assert PASSPHRASE not in f"{issue.message} {issue.hint}"
        assert SECRET not in repr(s.dispatcher) and PASSPHRASE not in repr(s.dispatcher)
    assert SECRET not in caplog.text and PASSPHRASE not in caplog.text
