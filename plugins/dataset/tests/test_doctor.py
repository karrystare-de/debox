"""dataset.doctor, in main, and dataset.inspect_tables, which opens each table in a runtime
when the doctor is asked to (`deep=True`). Ported from the old lake doctor's tests
(tests/unit/test_lake_guard.py), then the catalog and artifact checks and their repair."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from plugins.dataset.tests.dataset_helpers import (
    artifact_ids,
    error,
    lake_folder,
    ok,
    orders,
    tables,
    write,
)

import debox_dataset
from debox.contracts import Issue, Status
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import debox_home
from debox.dispatch import InlineExecutor, Outcome
from debox.testing import inline_session
from debox_dataset.catalog import DatasetCatalog

SENTINEL = "ROW-SENTINEL-77d1"
REPAIR = "debox dataset doctor --repair"
UNIQUE_ID = {"type": "unique", "columns": ["id"]}


def doctor(s, **params):
    return ok(s.dispatch("dataset.doctor", **params))


def codes(res) -> list[str]:
    return sorted(w.code for w in res.warnings)


def found(res, code: str) -> list[Issue]:
    return [w for w in res.warnings if w.code == code]


def lake_id(s, scope: str = "work/sales") -> str:
    return str(ok(s.dispatch("storage.show", scope=scope)).report["id"])


def stored(s) -> list[tuple[str, str, str | None]]:
    """The dataset catalog's rows: (lake id, folder, trash id)."""
    with DatasetCatalog.for_tenant(s.dispatcher.tenant) as cat:
        return [(*row.key, row.trash_id) for row in cat.entries()]


def note_of(s, table: str = "sales.orders") -> str | None:
    return ok(s.dispatch("dataset.show", table=table)).report["note"]


def children(s, res) -> list[str]:
    run = ok(s.dispatch("runs.show", run_id=res.run_id)).report
    return [c["operation"].strip() for c in run["children"]]


@pytest.fixture
def runtime_calls(monkeypatch):
    """The runtime calls made from here on, by operation; each one fails the call as a
    runtime that cannot start would (uv missing)."""
    calls: list[str] = []

    def no_runtime(self, call):
        calls.append(call.request.operation)
        return Outcome(
            Status.FAILED,
            errors=(
                Issue(
                    "NOT_INSTALLED",
                    "uv is not installed",
                    "Install uv: https://docs.astral.sh/uv/",
                    ErrorCategory.UNSUPPORTED,
                ),
            ),
        )

    monkeypatch.setattr(InlineExecutor, "execute", no_runtime)
    return calls


# -- the lake's folder ------------------------------------------------------------------


def test_doctor_reports_what_is_not_a_table(s):
    ok(write(s, "sales.orders", orders()))
    lake = lake_folder(s)
    (lake / "notes.txt").write_text("x", encoding="utf-8")
    (lake / "empty").mkdir()
    (lake / "broken" / "_delta_log").mkdir(parents=True)  # a table: only --deep opens it
    (lake / "Bad Name" / "_delta_log").mkdir(parents=True)
    (lake / "lake.toml").write_text('alias = "other"\n', encoding="utf-8")  # storage's to check
    res = doctor(s)
    assert codes(res) == ["BAD_TABLE_NAME", "STRAY_ENTRY", "STRAY_ENTRY"]
    assert res.report["lakes"] == [
        {"lake": "sales", "scope": "work/sales", "tables": 2, "opened": 0, "issues": 3}
    ]
    assert res.metrics == {"lakes": 1, "tables": 2, "issues": 3}
    (bad,) = found(res, "BAD_TABLE_NAME")
    assert bad.message == "'work/sales/Bad Name' holds a Delta table, but its name is no table name"
    assert "a-z, 0-9" in bad.hint and "by hand" in bad.hint
    stray = sorted(found(res, "STRAY_ENTRY"), key=lambda w: w.message)
    assert [w.message for w in stray] == [
        "'work/sales/empty' is not a Delta table: a lake holds only tables",
        "'work/sales/notes.txt' is not a Delta table: a lake holds only tables",
    ]
    assert "debox storage show work/sales" in stray[0].hint
    # folders are never repaired: the user decides what a stray folder is
    fixed = doctor(s, repair=True)
    assert codes(fixed) == codes(res) and fixed.report["repaired"] == []
    assert (lake / "notes.txt").is_file() and (lake / "empty").is_dir()


def test_doctor_quotes_the_names_users_made(s):
    """A name in a lake's folder is whatever its maker typed: a finding quotes it, so a
    newline or a trailing space cannot change what the message says."""
    ok(write(s, "sales.orders", orders()))
    lake = lake_folder(s)
    (lake / "x y").mkdir()
    (stray,) = doctor(s).warnings
    assert stray.message.startswith("'work/sales/x y' is not a Delta table")
    try:
        (lake / "a\nb").mkdir()
    except OSError:  # Windows refuses the name; the quoting above is the same code
        pytest.skip("this platform refuses a newline in a file name")
    shown = [w.message for w in doctor(s).warnings]
    assert "'work/sales/a\\nb' is not a Delta table: a lake holds only tables" in shown
    assert not any("\n" in m for m in shown)


def test_doctor_lists_no_table_folders_contents(s, monkeypatch):
    """A table folder holds every Parquet file of every version: the folder check asks only
    whether it has a Delta log, and lists a folder only to tell a lock left behind from a
    stray folder, stopping at the first name that is neither."""
    ok(write(s, "sales.orders", orders()))
    lake = lake_folder(s)
    (lake / "half").mkdir()  # a lock and something else: a stray folder
    for name in ("_debox_write.lock", "a.parquet", "b.parquet"):
        (lake / "half" / name).write_bytes(b"")
    listed: list[Path] = []
    real = Path.iterdir

    def iterdir(self):
        listed.append(self)
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    (w,) = doctor(s).warnings
    assert w.code == "STRAY_ENTRY" and "half" in w.message
    assert lake / "orders" not in listed and lake / "half" in listed


def test_doctor_clean_lake(s):
    ok(write(s, "sales.orders", orders()))
    res = doctor(s, lake="sales")
    assert res.warnings == () and res.report["repaired"] == []
    assert res.report["lakes"] == [
        {"lake": "sales", "scope": "work/sales", "tables": 1, "opened": 0, "issues": 0}
    ]
    # main opened no table: the report says how many, and how to open them
    assert res.report["not_opened"] == 1 and "debox dataset doctor --deep" in res.report["note"]
    assert res.metrics == {"lakes": 1, "tables": 1, "issues": 0}


def test_doctor_ignores_os_litter_and_refuses_unknown_lake(s):
    ok(write(s, "sales.orders", orders()))
    lake = lake_folder(s)
    for name in (".DS_Store", "Thumbs.db", "desktop.ini"):
        (lake / name).write_bytes(b"x")
    (lake / "orders" / "_debox_write.lock").write_bytes(b"")  # inside a table: Delta skips it
    (lake / "gone").mkdir()  # a table removed by hand whose lock Windows kept open
    (lake / "gone" / "_debox_write.lock").write_bytes(b"")
    assert doctor(s).warnings == ()
    e = error(s.dispatch("dataset.doctor", lake="sale"))
    assert (e.code, e.category) == ("LAKE_NOT_FOUND", ErrorCategory.NOT_FOUND)
    assert "Did you mean `sales`?" in e.hint


def test_lake_folder_missing_blocks_its_repairs(s, tmp_path):
    """A lake whose folder was moved away holds no table the doctor can see, but its notes
    and contracts are not orphans: the doctor says the folder is missing, and repairs
    nothing of that lake until it is back."""
    ok(write(s, "sales.orders", orders()))
    ok(s.dispatch("dataset.annotate", table="sales.orders", note="kept"))
    ok(write(s, "sales.lines", orders()))
    ok(s.dispatch("dataset.drop", table="sales.lines"))
    ok(s.dispatch("storage.gc", older_than="0m"))  # its archived artifact's trash is gone
    lines = artifact_ids(s, "archived")["sales.lines"]
    lake, away = lake_folder(s), tmp_path / "away"
    lake.rename(away)
    res = doctor(s)
    assert codes(res) == ["ARTIFACT_TRASH_GONE", "CONTRACT_ORPHAN", "LAKE_FOLDER_MISSING"]
    (w,) = found(res, "LAKE_FOLDER_MISSING")
    assert w.message == "the folder of lake sales (work/sales) is missing"
    assert "debox storage show work/sales" in w.hint and "debox storage trash work/sales" in w.hint
    (orphan,) = found(res, "CONTRACT_ORPHAN")
    assert "LAKE_FOLDER_MISSING" in orphan.hint and REPAIR not in orphan.hint
    assert res.report["lakes"][0]["issues"] == 3
    fixed = doctor(s, repair=True)  # nothing of that lake: not even what its folder can't change
    assert codes(fixed) == codes(res) and fixed.report["repaired"] == []
    assert stored(s) == [(lake_id(s), "orders", None)]
    assert artifact_ids(s, "archived") == {"sales.lines": lines}
    away.rename(lake)
    assert codes(doctor(s)) == ["ARTIFACT_TRASH_GONE"] and note_of(s) == "kept"


@pytest.mark.parametrize("where", ["the lake's folder", "a folder in it", "what is in it"])
def test_a_lake_folder_that_cannot_be_read_is_that_lakes_finding(s, monkeypatch, where):
    """One lake whose folder debox cannot list (or look into) is LAKE_UNREADABLE, by the
    error's type only, never repaired, and nothing of that lake is repaired while it lasts;
    the doctor goes on with the other lakes, and repairs theirs."""
    ok(s.dispatch("storage.create", scope="work/hr", kind="lake"))
    for table in ("sales.lines", "hr.staff"):
        ok(write(s, table, orders()))
        ok(s.dispatch("dataset.annotate", table=table, note="dropped"))
        ok(s.dispatch("dataset.drop", table=table))
    ok(s.dispatch("storage.gc", older_than="0m"))  # neither can come back: both repairable
    hr = Path(ok(s.dispatch("storage.path", scope="work/hr")).report["path"])
    (hr / "notes").mkdir()  # not a table: listed to tell a lock left behind from a stray
    (lake_folder(s) / "notes.txt").write_text("x", encoding="utf-8")
    real_iterdir, real_stat = Path.iterdir, Path.stat
    unlisted = {"the lake's folder": hr, "a folder in it": hr / "notes"}.get(where)

    def iterdir(self):
        if self == unlisted:
            raise PermissionError(13, SENTINEL)
        return real_iterdir(self)

    def stat(self, **kw):  # a folder listed but not looked into (POSIX: r without x)
        if where == "what is in it" and hr in self.parents:
            raise PermissionError(13, SENTINEL)
        return real_stat(self, **kw)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr(Path, "stat", stat)
    res = doctor(s)
    assert codes(res) == [
        "ARTIFACT_TRASH_GONE",
        "ARTIFACT_TRASH_GONE",
        "ENTRY_TRASH_GONE",
        "ENTRY_TRASH_GONE",
        "LAKE_UNREADABLE",
        "STRAY_ENTRY",
    ]
    (w,) = found(res, "LAKE_UNREADABLE")
    assert w.message == "the folder of lake hr (work/hr) cannot be read (PermissionError)"
    assert "debox storage show work/hr" in w.hint and SENTINEL not in w.message + w.hint
    staff = [w for w in res.warnings if "hr.staff" in w.message]
    assert sorted(w.code for w in staff) == ["ARTIFACT_TRASH_GONE", "ENTRY_TRASH_GONE"]
    for w in staff:
        assert "(LAKE_UNREADABLE)" in w.hint and REPAIR not in w.hint, w.code
    assert [(r["lake"], r["tables"], r["issues"]) for r in res.report["lakes"]] == [
        ("hr", 0, 3),
        ("sales", 0, 3),
    ]
    fixed = doctor(s, repair=True)  # the other lake's are repaired
    assert sorted((r["code"], r["what"].split()[-1]) for r in fixed.report["repaired"]) == [
        ("ARTIFACT_TRASH_GONE", "(sales.lines)"),
        ("ENTRY_TRASH_GONE", "sales.lines"),
    ]
    assert codes(fixed) == [
        "ARTIFACT_TRASH_GONE",
        "ENTRY_TRASH_GONE",
        "LAKE_UNREADABLE",
        "STRAY_ENTRY",
    ]


def test_cli_doctor(s, cli):
    ok(write(s, "sales.orders", orders()))
    code, out, _ = cli("dataset", "doctor")
    assert code == 0 and "sales" in out
    (lake_folder(s) / "notes.txt").write_text("x", encoding="utf-8")
    code, out, err = cli("dataset", "doctor", "--lake", "sales")
    assert code == 0 and "STRAY_ENTRY" in err  # a warning: the call itself succeeded
    code, out, _ = cli("dataset", "doctor", "--lake", "sales", "--json")
    doc = json.loads(out)
    assert code == 0 and [w["code"] for w in doc["warnings"]] == ["STRAY_ENTRY"]
    assert doc["report"]["lakes"] == [
        {"lake": "sales", "scope": "work/sales", "tables": 1, "opened": 0, "issues": 1}
    ]
    code, out, err = cli("dataset", "doctor", "--lake", "nope")
    assert code == 3 and "LAKE_NOT_FOUND" in err


# -- deep: the tables opened in a runtime -----------------------------------------------


def test_doctor_does_not_start_a_runtime_without_deep(s, runtime_calls):
    ok(s.dispatch("storage.create", scope="work/hr", kind="lake"))
    (lake_folder(s) / "orders" / "_delta_log").mkdir(parents=True)
    res = doctor(s)
    assert runtime_calls == [] and "dataset.inspect_tables" not in children(s, res)
    assert res.report["not_opened"] == 1 and res.warnings == ()


def test_doctor_dispatches_inspect_tables(s):
    ok(s.dispatch("storage.create", scope="work/hr", kind="lake"))  # no table: nothing to open
    ok(write(s, "sales.orders", orders()))
    ok(write(s, "sales.lines", orders(1)))
    res = doctor(s, deep=True)
    assert res.warnings == ()
    assert res.report["lakes"] == [
        {"lake": "hr", "scope": "work/hr", "tables": 0, "opened": 0, "issues": 0},
        {"lake": "sales", "scope": "work/sales", "tables": 2, "opened": 2, "issues": 0},
    ]
    assert res.report["not_opened"] == 0 and "note" not in res.report
    assert children(s, res).count("dataset.inspect_tables") == 1  # one per lake with tables
    run = ok(s.dispatch("runs.show", run_id=res.run_id)).report
    (child,) = [c for c in run["children"] if c["operation"].strip() == "dataset.inspect_tables"]
    kept = ok(s.dispatch("runs.show", run_id=child["run_id"])).report
    assert kept["params"] == {"lake": "sales"}
    summary = kept["result"]["summary"]
    assert {k: summary[k] for k in ("lake", "tables", "opened")} == {
        "lake": "sales",
        "tables": 2,
        "opened": 2,
    }


def test_bad_table_found_deep(s):
    ok(write(s, "sales.orders", orders()))
    lake = lake_folder(s)
    (lake / "broken" / "_delta_log").mkdir(parents=True)  # a log with no commit
    torn = lake / "torn" / "_delta_log"
    torn.mkdir(parents=True)
    (torn / "00000000000000000000.json").write_text(SENTINEL + "{not json", encoding="utf-8")
    plain = doctor(s)
    assert plain.warnings == () and plain.report["not_opened"] == 3
    res = doctor(s, deep=True)
    bad = sorted(found(res, "BAD_TABLE"), key=lambda w: w.message)
    assert [w.message.split(" (")[0] for w in bad] == [
        "sales.broken cannot be opened",
        "sales.torn cannot be opened",
    ]
    for w in bad:  # the exception's type only, never deltalake's text
        assert w.message.endswith(")") and SENTINEL not in w.message + w.hint
        assert "debox dataset drop sales." in w.hint
    assert res.report["lakes"] == [
        {"lake": "sales", "scope": "work/sales", "tables": 3, "opened": 1, "issues": 2}
    ]
    history = ok(s.dispatch("runs.list", all=True, limit=200)).report
    assert SENTINEL not in str(history)


def test_deep_without_a_runtime_is_a_warning(s, runtime_calls):
    """A runtime that cannot start (offline, no uv) is a warning: the checks main made
    stand, and the tables are counted as not opened."""
    (lake_folder(s) / "orders" / "_delta_log").mkdir(parents=True)
    ok(s.dispatch("storage.create", scope="work/hr", kind="lake"))
    hr = Path(ok(s.dispatch("storage.path", scope="work/hr")).report["path"])
    (hr / "staff" / "_delta_log").mkdir(parents=True)
    (lake_folder(s) / "notes.txt").write_text("x", encoding="utf-8")
    res = doctor(s, deep=True)
    assert runtime_calls == ["dataset.inspect_tables"]  # the first failure: no lake tries again
    assert codes(res) == ["INSPECT_SKIPPED", "STRAY_ENTRY"]
    (w,) = found(res, "INSPECT_SKIPPED")
    assert w.message == "the tables of lake(s) hr, sales were not opened (NOT_INSTALLED)"
    assert w.hint.startswith("Install uv") and "debox dataset doctor --deep" in w.hint
    assert [row["opened"] for row in res.report["lakes"]] == [0, 0]
    assert res.report["not_opened"] == 2


def two_lakes_with_tables(s) -> Path:
    """Lakes hr (inspected first) and sales, a table each; hr's folder."""
    ok(write(s, "sales.orders", orders()))
    ok(s.dispatch("storage.create", scope="work/hr", kind="lake"))
    ok(write(s, "hr.staff", orders()))
    return Path(ok(s.dispatch("storage.path", scope="work/hr")).report["path"])


def test_a_lake_that_cannot_be_listed_is_its_own_finding(s, monkeypatch):
    """The runtime ran, but one lake's folder could not be listed: that lake is
    INSPECT_FAILED (the error's type only), and the next lake is still opened."""
    from debox_dataset import refs

    hr = two_lakes_with_tables(s)
    real = refs.table_names

    def table_names(root):
        if Path(root) == hr:
            raise PermissionError(13, SENTINEL)
        return real(root)

    monkeypatch.setattr(refs, "table_names", table_names)
    res = doctor(s, deep=True)
    (w,) = res.warnings
    assert w.code == "INSPECT_FAILED"
    assert w.message == "the tables of lake hr were not opened (PermissionError)"
    assert "debox storage show work/hr" in w.hint and SENTINEL not in w.message + w.hint
    assert [(r["lake"], r["opened"], r["issues"]) for r in res.report["lakes"]] == [
        ("hr", 0, 1),
        ("sales", 1, 0),
    ]


@pytest.mark.parametrize(
    ("code", "runtime", "stops"),
    [
        ("RUNTIME_CRASHED", "default", False),  # its worker ran: this lake's failure
        ("SPAWN_FAILED", "default", True),  # no worker could start in the runtime
        ("UV_FAILED", None, True),  # the runtime could not be made ready
    ],
)
def test_only_a_runtime_that_cannot_start_ends_the_deep_pass(s, monkeypatch, code, runtime, stops):
    two_lakes_with_tables(s)
    real, calls = InlineExecutor.execute, []

    def execute(self, call):
        calls.append(call.request.params.lake)
        if call.request.params.lake != "hr":
            return real(self, call)
        failed = Issue(code, "it failed", "Fix it like this.", ErrorCategory.EXTERNAL)
        return Outcome(
            Status.FAILED, errors=(failed,), execution={"runtime": runtime} if runtime else {}
        )

    monkeypatch.setattr(InlineExecutor, "execute", execute)
    res = doctor(s, deep=True)
    (w,) = res.warnings
    opened = {r["lake"]: r["opened"] for r in res.report["lakes"]}
    if stops:
        assert calls == ["hr"] and w.code == "INSPECT_SKIPPED"
        assert w.message == f"the tables of lake(s) hr, sales were not opened ({code})"
        assert opened == {"hr": 0, "sales": 0}
    else:
        assert calls == ["hr", "sales"] and w.code == "INSPECT_FAILED"
        assert w.message == f"the tables of lake hr were not opened ({code})"
        assert w.hint.startswith("Fix it like this.") and "--deep --lake hr" in w.hint
        assert opened == {"hr": 0, "sales": 1}


# -- the dataset catalog ----------------------------------------------------------------


def test_contract_orphan(s, monkeypatch):
    """A note or contract whose table is gone: a drop that could not mark it (it stayed
    live), or a lake that is gone. A lake in the trash may come back, so nothing of it is
    repaired until the trash is emptied; then --repair removes it. A live one stays."""
    for table in ("sales.orders", "sales.lines"):
        ok(write(s, table, orders()))
        ok(s.dispatch("dataset.annotate", table=table, note="kept"))
    ok(s.dispatch("storage.create", scope="work/hr", kind="lake"))
    ok(write(s, "hr.staff", orders(1)))
    ok(s.dispatch("dataset.annotate", table="hr.staff", note="kept"))
    sales, hr = lake_id(s), lake_id(s, "work/hr")
    dropped_artifact = artifact_ids(s)["sales.orders"]

    def broken(self, key, trash_id):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as m:
        m.setattr(DatasetCatalog, "mark", broken)
        dropped = ok(s.dispatch("dataset.drop", table="sales.orders"))
        assert [w.code for w in dropped.warnings] == ["ENTRY_NOT_MARKED"]
    tid = ok(s.dispatch("storage.trash", scope="work/hr")).report["trash_id"]  # the whole lake

    res = doctor(s)
    # hr.staff's artifact is named after an alias no lake has now
    assert codes(res) == ["ALIAS_ORPHAN", "CONTRACT_ORPHAN", "CONTRACT_ORPHAN"]
    orphans = sorted(found(res, "CONTRACT_ORPHAN"), key=lambda w: w.message)
    assert orphans[0].message == "sales.orders has a note or contract, but its folder is gone"
    assert REPAIR in orphans[0].hint
    in_trash = (
        f"Its lake work/hr (scope id {hr}) is in the trash: restore it (debox storage restore "
        f"{tid}), or wait until the trash is emptied (debox storage gc); then run the doctor "
        "again. Until then the repair leaves this."
    )
    assert orphans[1].message == (
        f"table staff of lake work/hr (scope id {hr}), which is in the trash, has a note or "
        "contract"
    )
    assert orphans[1].hint == in_trash
    (alias,) = found(res, "ALIAS_ORPHAN")
    staff = artifact_ids(s)["hr.staff"]
    assert alias.message == (
        f"artifact {staff} is named hr.staff, but no lake has the alias hr, and its lake "
        f"work/hr (scope id {hr}) is in the trash"
    )
    assert alias.hint == in_trash
    assert sorted(stored(s)) == sorted(
        [(hr, "staff", None), (sales, "lines", None), (sales, "orders", None)]
    )  # listing changes nothing
    # a named lake lists its own only: the trashed lake's entry is no listed lake's
    only = doctor(s, lake="sales")
    assert [w.message for w in only.warnings] == [orphans[0].message]
    assert only.report["lakes"][0]["issues"] == 1

    fixed = doctor(s, repair=True)  # only what is of no lake in the trash
    assert sorted(w.message for w in fixed.warnings) == sorted([alias.message, orphans[1].message])
    assert [(r["code"], r["what"], r["done"]) for r in fixed.report["repaired"]] == [
        ("CONTRACT_ORPHAN", "sales.orders", "removed")
    ]
    assert sorted(stored(s)) == sorted([(hr, "staff", None), (sales, "lines", None)])
    assert artifact_ids(s)["hr.staff"] == staff

    ok(s.dispatch("storage.gc", older_than="0m"))  # the lake is gone for good now
    res = doctor(s)
    # the drop of sales.orders whose trash went with it left its archived artifact
    assert codes(res) == ["ALIAS_ORPHAN", "ARTIFACT_TRASH_GONE", "CONTRACT_ORPHAN"]
    (orphan,) = found(res, "CONTRACT_ORPHAN")
    assert orphan.message == (
        f"table staff of a lake that is gone (scope id {hr}) has a note or contract"
    )
    assert orphan.hint == f"Its lake is gone for good (not in the trash): {REPAIR} removes them."
    (alias,) = found(res, "ALIAS_ORPHAN")
    assert alias.message == (
        f"artifact {staff} is named hr.staff, but no lake has the alias hr, and its lake "
        f"(scope id {hr}) is gone"
    )
    assert alias.hint == f"Its lake is gone for good (not in the trash): {REPAIR} archives it."
    fixed = doctor(s, repair=True)
    assert fixed.warnings == ()
    assert sorted((r["code"], r["what"], r["done"]) for r in fixed.report["repaired"]) == [
        ("ALIAS_ORPHAN", f"{staff} (hr.staff)", "archived"),
        ("ARTIFACT_TRASH_GONE", f"{dropped_artifact} (sales.orders)", "removed"),
        ("CONTRACT_ORPHAN", f"staff (scope id {hr})", "removed"),
    ]
    assert fixed.metrics["repaired"] == 3 and fixed.metrics["issues"] == 3
    assert stored(s) == [(sales, "lines", None)] and note_of(s, "sales.lines") == "kept"
    assert doctor(s).warnings == ()


def test_a_lake_in_the_trash_keeps_its_notes_contracts_and_artifacts(s):
    """A trashed lake (its scope artifact archived) can be restored with its tables: the
    repair changes nothing of it, the hint names the trash item to restore, and after the
    restore the table has its note, contract and artifact."""
    ok(write(s, "sales.orders", orders()))
    ok(s.dispatch("dataset.contract", table="sales.orders", rules=[UNIQUE_ID]))
    ok(s.dispatch("dataset.annotate", table="sales.orders", note="kept"))
    ok(write(s, "sales.lines", orders()))
    ok(s.dispatch("dataset.annotate", table="sales.lines", note="dropped"))
    ok(s.dispatch("dataset.drop", table="sales.lines"))
    ok(s.dispatch("storage.gc", older_than="0m"))  # sales.lines can never come back
    artifact = artifact_ids(s)["sales.orders"]
    sales = lake_id(s)
    tid = ok(s.dispatch("storage.trash", scope="work")).report["trash_id"]  # the lake with it
    res = doctor(s)
    assert codes(res) == [
        "ALIAS_ORPHAN",
        "ARTIFACT_TRASH_GONE",
        "CONTRACT_ORPHAN",
        "ENTRY_TRASH_GONE",
    ]
    for w in res.warnings:
        assert f"Its lake work/sales (scope id {sales}) is in the trash" in w.hint, w.code
        assert f"debox storage restore {tid}" in w.hint and REPAIR not in w.hint, w.code
    fixed = doctor(s, repair=True)
    assert codes(fixed) == codes(res) and fixed.report["repaired"] == []
    assert [row[:2] for row in stored(s)] == [(sales, "lines"), (sales, "orders")]

    ok(s.dispatch("storage.restore", trash_id=tid))
    shown = ok(s.dispatch("dataset.show", table="sales.orders")).report
    assert (shown["note"], shown["contract"]["count"]) == ("kept", 1)
    assert shown["artifact_id"] == artifact
    assert error(write(s, "sales.orders", orders(1))).code == "CONTRACT_FAILED"  # still kept
    # the lake is back: what its gone drop left is repaired now
    assert codes(doctor(s)) == ["ARTIFACT_TRASH_GONE", "ENTRY_TRASH_GONE"]
    assert len(ok(s.dispatch("dataset.doctor", repair=True)).report["repaired"]) == 2
    assert doctor(s).warnings == ()


def test_a_trashed_lake_whose_trash_item_is_unclear_points_to_trash_list(s):
    """Two trash items could hold the lake (itself, and its parent trashed later): the hint
    names no trash id rather than a wrong one."""
    ok(write(s, "sales.orders", orders()))
    ok(s.dispatch("dataset.annotate", table="sales.orders", note="kept"))
    ok(s.dispatch("storage.trash", scope="work/sales"))
    ok(s.dispatch("storage.trash", scope="work"))
    for w in doctor(s).warnings:
        assert "restore it (debox storage restore TRASH_ID; debox storage trash_list " in w.hint
    assert ok(s.dispatch("dataset.doctor", repair=True)).report["repaired"] == []


def test_entry_trash_gone_repair_leaves_a_new_table_no_old_note_or_contract(s):
    """A dropped table's note and contract stay marked with its trash item. Once the trash
    is emptied, a new table of the name is ordinary: --repair removes the old ones, never
    gives them to the new table, and its hint says how to set them again."""
    rule = {"type": "unique", "columns": ["id"]}
    ok(write(s, "sales.orders", orders()))
    ok(s.dispatch("dataset.annotate", table="sales.orders", note="kept"))
    ok(s.dispatch("dataset.contract", table="sales.orders", rules=[rule]))
    tid = ok(s.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    ok(s.dispatch("storage.gc", older_than="0m"))
    ok(write(s, "sales.orders", orders()))  # a new table of the name: its folder is there
    assert note_of(s) is None and stored(s) == [(lake_id(s), "orders", tid)]
    res = doctor(s)
    assert codes(res) == ["ARTIFACT_TRASH_GONE", "ENTRY_TRASH_GONE"]
    (w,) = found(res, "ENTRY_TRASH_GONE")
    assert w.message == (
        f"sales.orders keeps the note or contract of a dropped table whose trash item {tid} is gone"
    )
    assert w.hint == (
        f"{REPAIR} removes them. If the table was restored, set them again: debox dataset "
        "annotate sales.orders NOTE, and debox dataset contract sales.orders --rules-scope "
        "SCOPE --rules-file FILE."
    )
    fixed = doctor(s, repair=True)
    assert fixed.warnings == ()
    assert sorted((r["code"], r["done"]) for r in fixed.report["repaired"]) == [
        ("ARTIFACT_TRASH_GONE", "removed"),
        ("ENTRY_TRASH_GONE", "removed"),
    ]
    assert stored(s) == [] and note_of(s) is None
    ok(write(s, "sales.orders", orders()))  # duplicate ids: no old contract refuses them
    assert doctor(s).warnings == ()


def test_contract_target_gone_after_alias_change(s):
    """A relationship rule names its other table by alias: after that lake's alias changes,
    every write is refused until the contract is updated. The doctor says so, and never
    changes a contract."""
    ok(write(s, "sales.orders", orders()))
    ok(s.dispatch("storage.create", scope="work/hr", kind="lake"))
    ok(write(s, "hr.people", orders()))
    rel = {"type": "relationship", "column": "id", "to": "hr.people", "to_column": "id"}
    ok(s.dispatch("dataset.contract", table="sales.orders", rules=[rel]))
    assert doctor(s).warnings == ()
    ok(s.dispatch("storage.mark", scope="work/hr", alias="staff"))
    res = doctor(s)
    (w,) = found(res, "CONTRACT_TARGET_GONE")
    assert "rule 1:relationship of sales.orders's contract names hr.people" in w.message
    assert "debox dataset contract sales.orders --rules-scope SCOPE" in w.hint
    assert REPAIR not in w.hint
    fixed = doctor(s, repair=True)  # the artifact hr.people is renamed; the contract stays
    assert [w.code for w in fixed.warnings] == ["CONTRACT_TARGET_GONE"]
    assert [r["code"] for r in fixed.report["repaired"]] == ["ALIAS_ORPHAN"]
    rules = ok(s.dispatch("dataset.show", table="sales.orders")).report["contract"]["rules"]
    assert [r["to"] for r in rules] == ["hr.people"]


def test_contract_unreadable_is_a_finding_and_the_doctor_goes_on(s):
    """A contract the catalog cannot read (its JSON damaged, or rules no write would store)
    is a finding on its table, never repaired; the other checks still run, and setting the
    contract again (or clearing it) puts it right."""
    rule = [{"type": "unique", "columns": ["id"]}]
    for table in ("sales.orders", "sales.lines", "sales.items"):
        ok(write(s, table, orders()))
        ok(s.dispatch("dataset.contract", table=table, rules=rule))
    (lake_folder(s) / "notes.txt").write_text("x", encoding="utf-8")
    with DatasetCatalog.for_tenant(s.dispatcher.tenant) as cat:
        damage = "UPDATE entries SET rules_json = ? WHERE folder = ?"
        cat.execute(damage, (SENTINEL + "[{not json", "orders"))
        cat.execute(damage, (f'[{{"type": "{SENTINEL}"}}]', "lines"))
        cat.execute(damage, ("null", "items"))  # JSON, but no contract: never "none"
    res = doctor(s)
    assert codes(res) == [
        "CONTRACT_UNREADABLE",
        "CONTRACT_UNREADABLE",
        "CONTRACT_UNREADABLE",
        "STRAY_ENTRY",
    ]
    unreadable = sorted(found(res, "CONTRACT_UNREADABLE"), key=lambda w: w.message)
    assert [w.message for w in unreadable] == [
        "sales.items's contract cannot be read (INVALID_RULES)",
        "sales.lines's contract cannot be read (INVALID_RULES)",
        "sales.orders's contract cannot be read (JSONDecodeError)",
    ]
    assert unreadable[2].hint == (
        "Set it again: debox dataset contract sales.orders --rules-scope SCOPE --rules-file "
        "FILE, or remove it: debox dataset contract sales.orders --clear."
    )
    assert SENTINEL not in str([(w.message, w.hint) for w in res.warnings])
    fixed = doctor(s, repair=True)
    assert codes(fixed) == codes(res) and fixed.report["repaired"] == []
    ok(s.dispatch("dataset.contract", table="sales.orders", rules=rule))
    ok(s.dispatch("dataset.contract", table="sales.lines", clear=True))
    ok(s.dispatch("dataset.contract", table="sales.items", clear=True))
    assert codes(doctor(s)) == ["STRAY_ENTRY"]


# -- artifacts --------------------------------------------------------------------------


def test_entry_and_artifact_whose_trash_is_gone(s):
    """A dropped table's entry is marked and its artifact archived, both tied to its trash
    item; once the trash is emptied neither can come back: --repair removes both."""
    ok(write(s, "sales.orders", orders()))
    ok(s.dispatch("dataset.annotate", table="sales.orders", note="kept"))
    artifact = artifact_ids(s)["sales.orders"]
    tid = ok(s.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    assert doctor(s).warnings == ()  # in the trash: restorable, nothing to say
    ok(s.dispatch("storage.gc", older_than="0m"))
    res = doctor(s)
    assert codes(res) == ["ARTIFACT_TRASH_GONE", "ENTRY_TRASH_GONE"]
    (entry,) = found(res, "ENTRY_TRASH_GONE")
    assert entry.hint.startswith(f"{REPAIR} removes them.")
    (art,) = found(res, "ARTIFACT_TRASH_GONE")
    assert art.message == (
        f"artifact {artifact} (sales.orders) of a dropped table is archived, but its trash "
        f"item {tid} is gone"
    )
    assert REPAIR in art.hint
    fixed = doctor(s, repair=True)
    assert fixed.warnings == ()
    assert sorted((r["code"], r["done"]) for r in fixed.report["repaired"]) == [
        ("ARTIFACT_TRASH_GONE", "removed"),
        ("ENTRY_TRASH_GONE", "removed"),
    ]
    assert stored(s) == []
    gone = ok(s.dispatch("artifacts.find", type="lake_table", status="all")).report
    assert gone["artifacts"] == []
    ok(write(s, "sales.orders", orders(1)))  # a new table of the name inherits nothing
    assert note_of(s) is None and doctor(s).warnings == ()


def test_an_artifact_another_drop_still_needs_is_kept(s):
    """An artifact tagged by two drops (its restore could not untag the first) belongs to
    the second while that trash item is there."""
    ok(write(s, "sales.orders", orders()))
    artifact = artifact_ids(s)["sales.orders"]
    first = ok(s.dispatch("dataset.drop", table="sales.orders")).report["trash_id"]
    ok(s.dispatch("dataset.restore", trash_id=first))
    ok(s.dispatch("artifacts.tag", id=artifact, tags=[f"trash-{first}"]))  # the tag left
    ok(s.dispatch("dataset.drop", table="sales.orders"))
    assert doctor(s).warnings == ()


def test_alias_change_renames_artifact_on_repair(s):
    """`storage mark --alias` leaves the tables' artifacts under the old alias. The doctor
    follows a tagged artifact's lake id, and an older untagged one's folder name, and
    renames each to the new name."""
    ok(write(s, "sales.orders", orders()))
    ok(write(s, "sales.lines", orders()))
    ids = artifact_ids(s)
    old = f"lake-{lake_id(s)}"
    ok(s.dispatch("artifacts.untag", id=ids["sales.lines"], tags=[old]))  # an older artifact
    ok(s.dispatch("storage.mark", scope="work/sales", alias="shop"))
    assert [t["registered"] for t in tables(s)] == [False, False]
    res = doctor(s)
    assert codes(res) == ["ALIAS_ORPHAN", "ALIAS_ORPHAN"]
    (w,) = [w for w in res.warnings if "sales.orders" in w.message]
    assert w.message == (
        f"artifact {ids['sales.orders']} is named sales.orders, but no lake has the alias "
        "sales: its table is shop.orders"
    )
    assert w.hint == f"{REPAIR} renames it to shop.orders."
    assert res.report["lakes"][0]["issues"] == 2
    fixed = doctor(s, repair=True)
    assert sorted((r["what"], r["done"]) for r in fixed.report["repaired"]) == sorted(
        [
            (f"{ids['sales.lines']} (sales.lines)", "renamed to shop.lines"),
            (f"{ids['sales.orders']} (sales.orders)", "renamed to shop.orders"),
        ]
    )
    assert artifact_ids(s) == {"shop.orders": ids["sales.orders"], "shop.lines": ids["sales.lines"]}
    assert [t["registered"] for t in tables(s)] == [True, True]
    assert ok(write(s, "shop.orders", orders())).report["created"] is False
    assert doctor(s).warnings == ()


def test_tagged_alias_orphan_whose_table_is_gone_is_archived(s):
    """An artifact tagged with its lake, whose table was removed by hand: renaming it would
    name a table that is not there, so the repair archives it, and the message says the
    table is gone."""
    ok(write(s, "sales.orders", orders()))
    artifact = artifact_ids(s)["sales.orders"]
    ok(s.dispatch("storage.mark", scope="work/sales", alias="shop"))
    shutil.rmtree(lake_folder(s) / "orders")
    (w,) = doctor(s).warnings
    assert w.code == "ALIAS_ORPHAN"
    assert w.message == (
        f"artifact {artifact} is named sales.orders, but no lake has the alias sales, and its "
        "lake shop holds no table orders"
    )
    assert w.hint == f"{REPAIR} archives it."
    fixed = doctor(s, repair=True)
    assert [(r["code"], r["done"]) for r in fixed.report["repaired"]] == [
        ("ALIAS_ORPHAN", "archived")
    ]
    assert artifact_ids(s) == {} and artifact_ids(s, "archived") == {"sales.orders": artifact}


def test_user_tags_shaped_like_debox_tags_are_not_taken_for_them(s):
    """`trash-<id>` and `lake-<id>` are debox's only with an id after the dash: a user's
    `trash-later` does not make an archived artifact a dropped table's, and `lake-x` does
    not name a lake."""
    ok(write(s, "sales.orders", orders()))
    ok(write(s, "sales.lines", orders()))
    ids = artifact_ids(s)
    ok(s.dispatch("artifacts.set_status", id=ids["sales.lines"], status="archived"))
    ok(s.dispatch("artifacts.tag", id=ids["sales.lines"], tags=["trash-later"]))
    assert doctor(s).warnings == ()  # not a drop's: nothing to remove
    ok(s.dispatch("artifacts.untag", id=ids["sales.orders"], tags=[f"lake-{lake_id(s)}"]))
    ok(s.dispatch("artifacts.tag", id=ids["sales.orders"], tags=["lake-x"]))
    ok(s.dispatch("storage.mark", scope="work/sales", alias="shop"))
    (w,) = doctor(s).warnings  # found by its folder name, as an untagged one is
    assert w.code == "ALIAS_ORPHAN" and w.hint == f"{REPAIR} renames it to shop.orders."


def test_alias_change_archives_when_name_taken(s):
    """A write under the new alias registered the table again: the old artifact is
    archived. After two changes, the newest of two left behind takes the name."""
    ok(write(s, "sales.orders", orders()))
    first = artifact_ids(s)["sales.orders"]
    ok(s.dispatch("storage.mark", scope="work/sales", alias="shop"))
    assert ok(write(s, "shop.orders", orders())).report["created"] is True
    second = artifact_ids(s)["shop.orders"]
    (w,) = doctor(s).warnings
    assert w.code == "ALIAS_ORPHAN" and "shop.orders has an active artifact" in w.hint
    ok(s.dispatch("storage.mark", scope="work/sales", alias="store"))
    res = doctor(s)
    by_id = {w.message.split()[1]: w for w in res.warnings}
    assert by_id[second].hint == f"{REPAIR} renames it to store.orders."
    assert "archives this one" in by_id[first].hint
    fixed = doctor(s, repair=True)
    assert sorted((r["what"], r["done"]) for r in fixed.report["repaired"]) == sorted(
        [
            (f"{first} (sales.orders)", "archived"),
            (f"{second} (shop.orders)", "renamed to store.orders"),
        ]
    )
    assert artifact_ids(s) == {"store.orders": second}
    assert artifact_ids(s, "archived") == {"sales.orders": first}
    assert doctor(s).warnings == ()


def test_ambiguous_alias_orphan_never_repaired(s):
    """An untagged artifact whose alias is gone, and two lakes hold a table of its name:
    the doctor cannot tell which is its own, says so, and leaves it."""
    ok(write(s, "sales.orders", orders()))
    ok(s.dispatch("storage.create", scope="work/hr", kind="lake"))
    ok(write(s, "hr.orders", orders()))
    artifact = artifact_ids(s)["sales.orders"]
    ok(s.dispatch("artifacts.untag", id=artifact, tags=[f"lake-{lake_id(s)}"]))
    ok(s.dispatch("storage.mark", scope="work/sales", alias="shop"))
    res = doctor(s)
    (w,) = res.warnings
    assert w.code == "ALIAS_ORPHAN_AMBIGUOUS"
    assert w.message == (
        f"artifact {artifact} is named sales.orders, but no lake has the alias sales, and "
        "lakes hr, shop each hold a table orders"
    )
    assert f"debox artifacts set_status {artifact} archived" in w.hint
    assert [row["issues"] for row in res.report["lakes"]] == [1, 1]
    fixed = doctor(s, repair=True)
    assert [w.code for w in fixed.warnings] == ["ALIAS_ORPHAN_AMBIGUOUS"]
    assert fixed.report["repaired"] == [] and artifact_ids(s)["sales.orders"] == artifact


def test_a_repair_that_fails_is_reported_and_the_others_still_run(s, monkeypatch):
    """A repair's child dispatch that fails is REPAIR_FAILED (its code, and its hint), and
    the doctor goes on with the rest."""
    from debox.artifacts import handlers as artifacts

    ok(write(s, "sales.orders", orders()))
    ok(write(s, "sales.lines", orders()))
    ok(s.dispatch("dataset.annotate", table="sales.lines", note="kept"))
    ids = artifact_ids(s)
    shutil.rmtree(lake_folder(s) / "lines")
    ok(s.dispatch("storage.mark", scope="work/sales", alias="shop"))

    def taken(self, cat, p, r):
        raise DeboxError(ErrorCategory.CONFLICT, "NAME_TAKEN", "the name is taken", "Pick one.")

    monkeypatch.setattr(artifacts.Rename, "run", taken)
    fixed = doctor(s, repair=True)
    (w,) = fixed.warnings
    assert w.code == "REPAIR_FAILED" and w.hint.startswith("Pick one.")
    assert w.message == (
        f"ALIAS_ORPHAN of {ids['sales.orders']} (sales.orders) was not repaired (NAME_TAKEN)"
    )
    assert sorted((r["code"], r["what"], r["done"]) for r in fixed.report["repaired"]) == [
        ("ALIAS_ORPHAN", f"{ids['sales.lines']} (sales.lines)", "archived"),
        ("CONTRACT_ORPHAN", "shop.lines", "removed"),
    ]
    assert fixed.metrics["repaired"] == 2 and stored(s) == []
    assert artifact_ids(s) == {"sales.orders": ids["sales.orders"]}  # left as it was


def test_repair_on_archived_tenant_refused():
    from debox.tenants import service

    with inline_session("arch", modules=(debox_dataset.MODULE,)) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        ok(write(s, "sales.orders", orders()))
        ok(s.dispatch("storage.mark", scope="work/sales", alias="shop"))
    service.archive(debox_home(), "arch")
    with inline_session("arch", modules=(debox_dataset.MODULE,)) as s:
        assert codes(doctor(s)) == ["ALIAS_ORPHAN"]  # S0: an archived tenant still lists
        e = error(s.dispatch("dataset.doctor", repair=True))
        assert (e.code, e.category) == ("TENANT_ARCHIVED", ErrorCategory.PERMISSION)
        assert e.hint == "debox tenant unarchive arch"
        assert list(artifact_ids(s)) == ["sales.orders"]  # nothing changed


def test_doctor_list_cut_warns(s, monkeypatch):
    from debox_dataset import manage

    for name in ("a", "b", "c"):
        ok(write(s, f"sales.{name}", orders(1)))
    assert doctor(s).warnings == ()
    before = artifact_ids(s)
    monkeypatch.setattr(manage, "FIND_LIMIT", 2)
    (w,) = doctor(s).warnings
    assert w.code == "DOCTOR_LIST_CUT"
    assert w.message == "only the 2 newest active lake_table artifacts were checked"
    assert "debox artifacts find --type lake_table" in w.hint
    fixed = doctor(s, repair=True)  # the part it read is fine: nothing live changes
    assert [w.code for w in fixed.warnings] == ["DOCTOR_LIST_CUT"]
    assert fixed.report["repaired"] == [] and artifact_ids(s) == before


def test_debox_doctor_runs_dataset_doctor_offline(s, capsys, monkeypatch):
    """`debox doctor` runs every doctor with no params, in a real session: the dataset's
    stays in main and makes no runtime call."""
    from debox.cli import main
    from debox.runtimes.executor import RuntimeExecutor

    calls: list[str] = []

    def no_runtime(self, call):
        calls.append(call.request.operation)
        raise AssertionError("debox doctor made a runtime call")

    monkeypatch.setattr(RuntimeExecutor, "execute", no_runtime)
    (lake_folder(s) / "orders" / "_delta_log").mkdir(parents=True)
    code, out = main(["--tenant", "t", "doctor"]), capsys.readouterr().out
    assert code == 0 and "dataset.doctor: ok" in out, out
    (lake_folder(s) / "notes.txt").write_text("x", encoding="utf-8")
    code, out = main(["--tenant", "t", "doctor"]), capsys.readouterr().out
    assert code == 5 and "dataset.doctor: found" in out and "STRAY_ENTRY" in out
    assert calls == []
