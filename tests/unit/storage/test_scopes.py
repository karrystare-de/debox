from __future__ import annotations

import os
import sys
import tomllib
from pathlib import Path

import pytest

from debox.contracts import Status
from debox.core.errors import DeboxError
from debox.core.tenant import debox_home, resolve_tenant
from debox.dispatch import Dispatcher, NullRunStore
from debox.storage import MODULE
from debox.storage.configs import LakeConfig, ProjectConfig, StorageConfig
from debox.tenants import service


@pytest.fixture
def d():
    service.create(debox_home(), "acme")
    disp = Dispatcher(resolve_tenant(debox_home(), "acme"), {}, NullRunStore())
    disp.register(MODULE)
    yield disp
    disp.close()


def files() -> Path:
    return debox_home() / "tenants/acme/files"


def ok(res):
    assert res.status is Status.SUCCESS, res.errors
    return res.report


def err(res, code):
    assert res.status is Status.FAILED and res.errors[0].code == code, res.errors
    assert res.errors[0].hint
    return res.errors[0]


# -- create ---------------------------------------------------------------------------


def test_create_each_kind(d):
    folder = ok(d.dispatch("storage.create", scope="work/notes", purpose="notes"))
    assert folder["path"] == str(files() / "work" / "notes") and Path(folder["path"]).is_dir()
    assert folder["kind"] == "folder" and folder["status"] == "open" and folder["owner"] is None
    if sys.platform != "win32":
        assert (Path(folder["path"]).stat().st_mode & 0o777) == 0o700
    parent = ok(d.dispatch("storage.show", scope="work"))
    assert parent["kind"] == "folder" and "work/notes" in parent["children"]

    lake = ok(d.dispatch("storage.create", scope="lakes/sales", kind="lake"))
    assert lake["kind"] == "lake" and lake["owner"] == "dataset" and lake["alias"] == "sales"

    proj = ok(
        d.dispatch(
            "storage.create",
            scope="proj",
            kind="project",
            project=ProjectConfig(dependencies=("polars",), purpose="analysis"),
        )
    )
    assert proj["kind"] == "project" and proj["purpose"] == "analysis"
    assert proj["id"] and proj["created_at"] and proj["updated_at"]


def test_show_counts_a_scopes_bytes_on_request(d):
    """`--size` adds `bytes`, the sizes of every file under the scope's folder (child scopes
    included); without it show walks nothing, as a big scope would take a while."""
    ok(d.dispatch("storage.create", scope="work/notes"))
    (files() / "work" / "a.txt").write_bytes(b"12345")
    (files() / "work" / "sub").mkdir()
    (files() / "work" / "sub" / "b.bin").write_bytes(b"123")
    (files() / "work" / "notes" / "c.txt").write_bytes(b"12")
    assert "bytes" not in ok(d.dispatch("storage.show", scope="work"))
    assert ok(d.dispatch("storage.show", scope="work", size=True))["bytes"] == 10
    assert ok(d.dispatch("storage.show", scope="work/notes", size=True))["bytes"] == 2
    (files() / "work" / "notes" / "c.txt").unlink()
    (files() / "work" / "notes").rmdir()  # a scope whose folder is gone holds nothing
    assert ok(d.dispatch("storage.show", scope="work/notes", size=True))["bytes"] == 0


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_show_size_counts_a_link_not_what_it_points_at(d, tmp_path):
    ok(d.dispatch("storage.create", scope="work"))
    big = tmp_path / "big"
    big.mkdir()
    (big / "x.bin").write_bytes(b"x" * 1000)
    (files() / "work" / "link").symlink_to(big, target_is_directory=True)
    assert ok(d.dispatch("storage.show", scope="work", size=True))["bytes"] < 1000


def test_create_existing_scope_refused(d):
    ok(d.dispatch("storage.create", scope="work"))
    e = err(d.dispatch("storage.create", scope="work"), "SCOPE_EXISTS")
    assert "storage show work" in e.hint


def test_kind_is_fixed(d):
    ok(d.dispatch("storage.create", scope="work"))
    e = err(d.dispatch("storage.mark", scope="work", kind="lake"), "KIND_FIXED")
    assert "create" in e.hint
    assert ok(d.dispatch("storage.show", scope="work"))["kind"] == "folder"


@pytest.mark.parametrize("sealed", ["lake", "project"])
def test_nothing_nests_under_a_project_or_lake(d, sealed):
    ok(d.dispatch("storage.create", scope="box", kind=sealed))
    err(d.dispatch("storage.create", scope="box/inner"), "INSIDE_PROJECT")
    ok(d.dispatch("storage.create", scope="other"))
    err(d.dispatch("storage.move", scope="other", under="box"), "INSIDE_PROJECT")
    assert not (files() / "box" / "inner").exists() and (files() / "other").is_dir()


@pytest.mark.parametrize(
    "name",
    ["Work", "-x", "a//b", "con", "work/aux.txt", "lpt1", "/".join("abcdefghi"), "a" * 101, "../x"],
)
def test_bad_scope_names_refused(d, name):
    e = err(d.dispatch("storage.create", scope=name), "INVALID_NAME")
    assert "a-z0-9" in e.hint or "8" in e.hint or "reserved" in e.hint
    assert list(files().iterdir()) == []


def test_bad_name_hint_suggests_a_fix(d):
    e = err(d.dispatch("storage.create", scope="My Work/Q3"), "INVALID_NAME")
    assert "my-work/q3" in e.hint


def test_options_for_the_wrong_kind_refused(d):
    err(d.dispatch("storage.create", scope="w", alias="w"), "INVALID_PARAMS")
    err(d.dispatch("storage.create", scope="w", lake=LakeConfig()), "INVALID_PARAMS")
    err(d.dispatch("storage.create", scope="w", project=ProjectConfig()), "INVALID_PARAMS")


# -- lakes ----------------------------------------------------------------------------


def test_lake_alias_default_and_uniqueness(d):
    assert ok(d.dispatch("storage.create", scope="a/q3.sales", kind="lake"))["alias"] == "q3_sales"
    e = err(d.dispatch("storage.create", scope="b/q3.sales", kind="lake"), "ALIAS_TAKEN")
    assert "q3_sales-2" in e.hint
    assert not (files() / "b" / "q3.sales").exists()
    assert ok(d.dispatch("storage.create", scope="b/q3.sales", kind="lake", alias="other"))
    err(d.dispatch("storage.mark", scope="b/q3.sales", alias="q3_sales"), "ALIAS_TAKEN")


@pytest.mark.parametrize("alias", ["main", "information_schema", "Bad", "a.b"])
def test_lake_alias_reserved_or_bad_refused(d, alias):
    err(d.dispatch("storage.create", scope="x", kind="lake", alias=alias), "INVALID_ALIAS")


def test_lake_named_main_needs_an_alias(d):
    e = err(d.dispatch("storage.create", scope="main", kind="lake"), "INVALID_ALIAS")
    assert "--alias" in e.hint


def test_lake_toml_written_and_rewritten(d):
    ok(
        d.dispatch(
            "storage.create",
            scope="sales",
            kind="lake",
            lake=LakeConfig(classification="internal", purpose='Sales "core"'),
        )
    )
    toml = files() / "sales" / "lake.toml"
    assert tomllib.loads(toml.read_text(encoding="utf-8")) == {
        "alias": "sales",
        "classification": "internal",
        "purpose": 'Sales "core"',
    }
    ok(d.dispatch("storage.mark", scope="sales", alias="sales2", classification="restricted"))
    data = tomllib.loads(toml.read_text(encoding="utf-8"))
    assert data["alias"] == "sales2" and data["classification"] == "restricted"
    assert [p.name for p in toml.parent.iterdir()] == ["lake.toml"]  # no temp left


def test_lake_toml_drift_found_by_storage_doctor(d):
    """`lake.toml` mirrors a lake's alias and classification, so its folder describes
    itself. storage.doctor finds a mirror that is missing, unreadable or out of step with the
    scope, one warning per lake, and its hint is the mark that rewrites it."""
    ok(d.dispatch("storage.create", scope="lakes/sales", kind="lake", classification="internal"))
    ok(d.dispatch("storage.create", scope="lakes/hr", kind="lake"))
    ok(d.dispatch("storage.create", scope="lakes/ops", kind="lake"))
    ok(d.dispatch("storage.create", scope="lakes/web", kind="lake", classification="public"))
    ok(d.dispatch("storage.create", scope="docs"))  # a folder has no lake.toml: never checked
    clean = d.dispatch("storage.doctor")
    assert clean.status is Status.SUCCESS and not clean.warnings, clean.warnings
    assert clean.report["lake_toml_drift"] == []

    lakes = files() / "lakes"
    (lakes / "sales/lake.toml").write_text(
        'alias = "other"\nclassification = "internal"\n', encoding="utf-8"
    )
    (lakes / "hr/lake.toml").unlink()
    (lakes / "ops/lake.toml").write_bytes(b"alias = [")  # not TOML
    (lakes / "web/lake.toml").write_text('alias = "web"\n', encoding="utf-8")  # no level
    found = d.dispatch("storage.doctor")
    assert found.status is Status.SUCCESS
    assert [w.code for w in found.warnings] == ["LAKE_TOML_DRIFT"] * 4
    assert [(r["scope"], r["alias"]) for r in found.report["lake_toml_drift"]] == [
        ("lakes/hr", "hr"),
        ("lakes/ops", "ops"),
        ("lakes/sales", "sales"),
        ("lakes/web", "web"),
    ]
    hr = found.warnings[0]
    assert hr.message == "lakes/hr/lake.toml is missing or does not match the lake's scope"
    assert hr.hint == "Rewrite it: debox storage mark lakes/hr --alias hr"

    for row in found.report["lake_toml_drift"]:  # the hint's fix
        ok(d.dispatch("storage.mark", scope=row["scope"], alias=row["alias"]))
    fixed = d.dispatch("storage.doctor")
    assert not fixed.warnings and fixed.report["lake_toml_drift"] == []
    data = tomllib.loads((lakes / "web/lake.toml").read_text(encoding="utf-8"))
    assert data == {"alias": "web", "classification": "public"}


def test_lake_in_folder_with_files_refused(d):
    (files() / "full").mkdir()
    (files() / "full" / "x.csv").write_text("a\n", encoding="utf-8")
    err(d.dispatch("storage.create", scope="full", kind="lake"), "LAKE_FOLDER_NOT_EMPTY")


# -- mark, rename, move ---------------------------------------------------------------


def test_mark_status(d):
    ok(d.dispatch("storage.create", scope="work"))
    assert ok(d.dispatch("storage.mark", scope="work", status="done"))["status"] == "done"
    err(d.dispatch("storage.mark", scope="work"), "INVALID_PARAMS")
    err(d.dispatch("storage.mark", scope="work", alias="w"), "NOT_A_LAKE")


def test_unknown_scope_suggests_close_name(d):
    ok(d.dispatch("storage.create", scope="work"))
    e = err(d.dispatch("storage.show", scope="wrok"), "SCOPE_NOT_FOUND")
    assert "work" in e.hint


def test_rename_carries_children(d):
    ok(d.dispatch("storage.create", scope="work/a/b"))
    (files() / "work" / "a" / "b" / "f.txt").write_text("x", encoding="utf-8")
    preview = ok(d.dispatch("storage.rename", scope="work", new="job", dry_run=True))
    assert [m["from"] for m in preview["moves"]] == ["work", "work/a", "work/a/b"]
    assert preview["moves"][2]["to"] == "job/a/b" and preview["count"] == 3
    assert (files() / "work").is_dir()
    report = ok(d.dispatch("storage.rename", scope="work", new="job"))
    assert report["to"] == "job" and report["path"] == str(files() / "job")
    assert (files() / "job" / "a" / "b" / "f.txt").read_text(encoding="utf-8") == "x"
    assert not (files() / "work").exists()
    names = [r["name"] for r in ok(d.dispatch("storage.list"))["scopes"]]
    assert names == ["job", "job/a", "job/a/b"]


def test_rename_conflict_suggests_free_names(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.create", scope="job"))
    ok(d.dispatch("storage.create", scope="job-2"))
    e = err(d.dispatch("storage.rename", scope="work", new="job"), "SCOPE_EXISTS")
    assert "job-3" in e.hint and "job-4" in e.hint and "job-5" in e.hint and "job-2," not in e.hint


def test_rename_takes_one_segment(d):
    ok(d.dispatch("storage.create", scope="work"))
    err(d.dispatch("storage.rename", scope="work", new="a/b"), "INVALID_NAME")


def test_move_under_and_to_top(d):
    ok(d.dispatch("storage.create", scope="work/a"))
    ok(d.dispatch("storage.create", scope="archive"))
    assert ok(d.dispatch("storage.move", scope="work", under="archive"))["to"] == "archive/work"
    assert (files() / "archive" / "work" / "a").is_dir()
    assert ok(d.dispatch("storage.move", scope="archive/work/a", under=""))["to"] == "a"
    err(d.dispatch("storage.move", scope="archive", under="archive/work"), "INVALID_PARAMS")


def test_move_creates_missing_parent_scopes(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.move", scope="work", under="old/2026"))
    assert ok(d.dispatch("storage.show", scope="old/2026"))["kind"] == "folder"


def test_rename_rolls_back_rows_on_filesystem_error(d, monkeypatch):
    ok(d.dispatch("storage.create", scope="work/a"))

    def boom(*a):
        raise PermissionError("locked")

    with monkeypatch.context() as m:
        m.setattr(os, "rename", boom)
        err(d.dispatch("storage.rename", scope="work", new="job"), "SCOPE_MOVE_FAILED")
    names = [r["name"] for r in ok(d.dispatch("storage.list"))["scopes"]]
    assert names == ["work", "work/a"] and (files() / "work" / "a").is_dir()


def test_owned_scopes_cannot_be_renamed_by_users(d):
    ok(d.dispatch("storage.create", scope="pipelines"))
    with d._lock:  # stand in for Task 9's module scopes
        from debox.storage.catalog import StorageCatalog

        with StorageCatalog.for_tenant(d.tenant) as cat:
            cat.execute("UPDATE scopes SET owner = 'pipeline', kind = 'module'")
    err(d.dispatch("storage.rename", scope="pipelines", new="x"), "SCOPE_OWNED")


def test_lake_rename_keeps_alias(d):
    ok(d.dispatch("storage.create", scope="sales", kind="lake"))
    ok(d.dispatch("storage.rename", scope="sales", new="sales-old"))
    row = ok(d.dispatch("storage.show", scope="sales-old"))
    assert row["alias"] == "sales"
    assert tomllib.loads((files() / "sales-old" / "lake.toml").read_text(encoding="utf-8"))


# -- list -----------------------------------------------------------------------------


def test_list_filters(d):
    ok(d.dispatch("storage.create", scope="work/a"))
    ok(d.dispatch("storage.create", scope="sales", kind="lake", classification="internal"))
    ok(d.dispatch("storage.mark", scope="work/a", status="done"))
    rows = ok(d.dispatch("storage.list"))["scopes"]
    assert set(rows[0]) >= {"name", "kind", "status", "classification", "updated_at"}
    names = lambda **kw: [r["name"] for r in ok(d.dispatch("storage.list", **kw))["scopes"]]  # noqa: E731
    assert names(kind="lake") == ["sales"]
    assert names(status="done") == ["work/a"]
    assert names(under="work") == ["work", "work/a"]
    e = err(d.dispatch("storage.list", under="wrk"), "SCOPE_NOT_FOUND")
    assert "work" in e.hint


def test_show_and_list_report_the_effective_level_next_to_the_raw_one(d):
    """A lake inside a confidential folder holds confidential data, whatever its own column
    says: `level` is the strictest over the scope and its ancestors (internal if none)."""
    ok(d.dispatch("storage.create", scope="hr", classification="confidential"))
    ok(d.dispatch("storage.create", scope="hr/staff", kind="lake", classification="internal"))
    ok(d.dispatch("storage.create", scope="open"))
    shown = ok(d.dispatch("storage.show", scope="hr/staff"))
    assert shown["classification"] == "internal" and shown["level"] == "confidential"
    assert ok(d.dispatch("storage.show", scope="open"))["level"] == "internal"
    rows = {r["name"]: r for r in ok(d.dispatch("storage.list"))["scopes"]}
    assert {n: (r["classification"], r["level"]) for n, r in rows.items()} == {
        "hr": ("confidential", "confidential"),
        "hr/staff": ("internal", "confidential"),
        "open": (None, "internal"),
    }


def test_list_reads_the_levels_with_one_query_whatever_the_number_of_scopes(d):
    from debox.storage import scopes
    from debox.storage.catalog import StorageCatalog

    ok(d.dispatch("storage.create", scope="hr", classification="confidential"))
    for n in range(6):
        ok(d.dispatch("storage.create", scope=f"hr/team{n}/deep/lake{n}", kind="lake"))
    with StorageCatalog.for_tenant(resolve_tenant(debox_home(), "acme")) as cat:
        statements: list[str] = []
        cat.open().set_trace_callback(statements.append)
        lakes = scopes.list_scopes(cat, kind="lake")  # their ancestors are not listed
    assert {r["name"]: r["level"] for r in lakes} == {
        f"hr/team{n}/deep/lake{n}": "confidential" for n in range(6)
    }
    assert len(statements) == 2, statements  # the rows, then every scope's own level


def test_operations_have_tiers_and_complete_scope_names():
    from debox.core.params import describe

    tiers = {h.name: h.safety_tier for h in MODULE.handlers}
    assert tiers["storage.list"] == "S0" and tiers["storage.show"] == "S0"
    assert tiers["storage.create"] == "S1" and tiers["storage.rename"] == "S1"
    for h in MODULE.handlers:
        scope = [f for f in describe(h.params_cls) if f.name == "scope"]
        assert all(f.complete == "scope" for f in scope)


def test_archived_tenant_refuses_writes(d):
    service.archive(debox_home(), "acme")
    disp = Dispatcher(resolve_tenant(debox_home(), "acme"), {}, NullRunStore())
    disp.register(MODULE)
    err(disp.dispatch("storage.create", scope="w"), "TENANT_ARCHIVED")
    assert ok(disp.dispatch("storage.list"))["scopes"] == []


# -- configs --------------------------------------------------------------------------


def test_storage_config_defaults():
    c = StorageConfig()
    assert (c.trash_days, c.open_warn_days, c.max_unpack_bytes) == (7, 14, 10 * 2**30)


def test_project_config_validation():
    assert ProjectConfig.from_dict({"dependencies": ["polars"]}).dependencies == ("polars",)
    for bad in (
        {"python": "3"},
        {"dependencies": [""]},
        {"tasks": {"bad name": "x"}},
        {"env": {"DEBOX_HOME": "x"}},
        {"env": {"PATH": "x"}},
        {"secrets": {"UV": "p"}},
        {"env": {"DB_HOST": "x"}, "secrets": {"DB": "p"}},
        {"classification": "secret"},
    ):
        with pytest.raises(DeboxError) as exc:
            ProjectConfig.from_dict(bad)
        assert exc.value.code in ("INVALID_CONFIG", "INVALID_PARAMS") and exc.value.hint


def test_project_config_from_cli_json(d):
    res = d.dispatch(
        "storage.create",
        from_cli=True,
        scope="p",
        kind="project",
        project='{"python": "3.12", "dependencies": ["polars"]}',
    )
    assert ok(res)["kind"] == "project"


# -- review fixes ---------------------------------------------------------------------


def test_move_refuses_children_deeper_than_eight(d):
    ok(d.dispatch("storage.create", scope="a/b/c/d/e/f/g/h"))
    ok(d.dispatch("storage.create", scope="deep"))
    e = err(d.dispatch("storage.move", scope="a", under="deep"), "INVALID_NAME")
    assert "deep/a/b/c/d/e/f/g/h" in e.message
    assert (files() / "a").is_dir() and not (files() / "deep" / "a").exists()


def test_failed_move_removes_parent_folders_it_made(d, monkeypatch):
    ok(d.dispatch("storage.create", scope="work"))

    def boom(*a):
        raise PermissionError("locked")

    with monkeypatch.context() as m:
        m.setattr(os, "rename", boom)
        err(d.dispatch("storage.move", scope="work", under="new/sub"), "SCOPE_MOVE_FAILED")
    assert not (files() / "new").exists()
    err(d.dispatch("storage.show", scope="new"), "SCOPE_NOT_FOUND")


def test_create_adopts_a_hand_made_folder(d):
    (files() / "hand").mkdir(mode=0o755)
    (files() / "hand" / "f.txt").write_text("x", encoding="utf-8")
    row = ok(d.dispatch("storage.create", scope="hand"))
    assert row["adopted"] is True and "existing" in row["note"]
    if sys.platform != "win32":
        assert ((files() / "hand").stat().st_mode & 0o777) == 0o700
    assert "adopted" not in ok(d.dispatch("storage.create", scope="fresh"))


def test_lake_toml_failure_cleans_up(d, monkeypatch):
    real = os.replace

    def boom(src, dst):
        if str(dst).endswith("lake.toml"):
            raise PermissionError("locked")
        return real(src, dst)

    with monkeypatch.context() as m:
        m.setattr(os, "replace", boom)
        res = d.dispatch("storage.create", scope="x/sales", kind="lake")
    assert res.status is Status.FAILED
    assert not (files() / "x").exists()
    err(d.dispatch("storage.show", scope="x/sales"), "SCOPE_NOT_FOUND")


def test_lone_surrogate_purpose_refused(d):
    err(d.dispatch("storage.create", scope="w", purpose="bad\ud800"), "INVALID_PARAMS")
    lake = LakeConfig(purpose="bad\ud800")
    err(d.dispatch("storage.create", scope="l", kind="lake", lake=lake), "INVALID_PARAMS")
    ok(d.dispatch("storage.create", scope="w"))
    err(d.dispatch("storage.mark", scope="w", purpose="bad\ud800"), "INVALID_PARAMS")


def test_move_conflict_hint_fits_move(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.create", scope="arch/work"))
    e = err(d.dispatch("storage.move", scope="work", under="arch"), "SCOPE_EXISTS")
    assert "debox storage rename work work-2" in e.hint
    assert "debox storage move work-2 --under arch" in e.hint


def test_reserved_name_message(d):
    e = err(d.dispatch("storage.create", scope="data/con"), "INVALID_NAME")
    assert "is a Windows reserved name" in e.message


def test_move_lists_created_parents_and_suggests_close_names(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.create", scope="archive"))
    plan = ok(d.dispatch("storage.move", scope="work", under="old/2026", dry_run=True))
    assert plan["creates"] == ["old", "old/2026"]
    res = ok(d.dispatch("storage.move", scope="work", under="archve"))
    assert res["creates"] == ["archve"] and "Did you mean `archive`?" in res["note"]


def test_mark_clears_with_empty_string(d):
    ok(d.dispatch("storage.create", scope="w", purpose="p", classification="internal"))
    row = ok(d.dispatch("storage.mark", scope="w", purpose="", classification=""))
    assert row["purpose"] is None and row["classification"] is None
    res = d.dispatch("storage.mark", from_cli=True, scope="w", classification="")
    assert ok(res)["classification"] is None


def test_move_defaults_to_top_level(d):
    ok(d.dispatch("storage.create", scope="a/b"))
    assert ok(d.dispatch("storage.move", scope="a/b"))["to"] == "b"


def test_lake_rename_notes_alias(d):
    ok(d.dispatch("storage.create", scope="sales", kind="lake"))
    note = ok(d.dispatch("storage.rename", scope="sales", new="s2"))["note"]
    assert "sales" in note and "storage mark s2 --alias" in note


def test_move_report_renders_as_table(d):
    from debox.cli.render import plain

    ok(d.dispatch("storage.create", scope="work/a"))
    text = plain(ok(d.dispatch("storage.rename", scope="work", new="job")))
    assert "count: 2" in text and "[" not in text and "work/a" in text and "job/a" in text
