"""The runtime, store and temp scope kinds and their separation from projects (Task 10)."""

from __future__ import annotations

import pytest
from tests.unit.storage.storage_helpers import (  # noqa: F401 (pytest fixture)
    as_,
    err,
    fake_module,
    files,
    make_d_fixture,
    ok,
)

from debox.core.errors import DeboxError
from debox.storage import scopes
from debox.storage.catalog import StorageCatalog


@pytest.fixture(name="d")
def d_fixture(make_d):
    disp = make_d()
    disp.register(fake_module("runtimes"))
    return disp


def make_envs(d):
    """What the runtimes module does: its module scope, a runtime and the store."""
    ok(as_(d, "runtimes", "storage.ensure_module_scope", module="runtimes"))
    ok(as_(d, "runtimes", "storage.create", scope="runtimes/dev", kind="runtime"))
    ok(as_(d, "runtimes", "storage.create", scope="runtimes/store", kind="store"))


@pytest.mark.parametrize("kind", ["runtime", "store", "temp"])
def test_top_level_create_runtime_refused_with_hint(d, kind):
    e = err(d.dispatch("storage.create", scope="runtimes/dev", kind=kind), "KIND_RESERVED")
    if kind == "runtime":
        assert "debox runtimes create NAME" in e.hint
    # another module is refused too; only runtimes may create these
    other = as_(d, "dataset", "storage.create", scope="work/dev", kind=kind)
    err(other, "KIND_RESERVED")
    assert not (files() / "runtimes").exists()


def test_runtimes_creates_runtime_and_store(d):
    make_envs(d)
    run = ok(d.dispatch("storage.show", scope="runtimes/dev"))
    store = ok(d.dispatch("storage.show", scope="runtimes/store"))
    assert (run["kind"], run["owner"]) == ("runtime", "runtimes")
    assert (store["kind"], store["owner"]) == ("store", "runtimes")
    assert (files() / "runtimes" / "dev").is_dir() and (files() / "runtimes" / "store").is_dir()
    # names have one shape each
    bad = as_(d, "runtimes", "storage.create", scope="work/dev", kind="runtime")
    assert "runtimes/NAME" in err(bad, "INVALID_NAME").hint
    err(as_(d, "runtimes", "storage.create", scope="runtimes/other", kind="store"), "INVALID_NAME")
    err(
        as_(d, "runtimes", "storage.create", scope="runtimes/store", kind="runtime"), "INVALID_NAME"
    )
    # sealed: no scopes inside a runtime
    err(as_(d, "runtimes", "storage.create", scope="runtimes/dev/x"), "INSIDE_PROJECT")


def test_user_write_into_runtime_refused_env_managed(d, tmp_path):
    make_envs(d)
    src = tmp_path / "a.txt"
    src.write_text("x")
    for scope in ("runtimes/dev", "runtimes/store"):
        for who in (None, "runtimes", "dataset"):

            def call(op, value=None, who=who, scope=scope, **kw):
                if who is None:
                    return d.dispatch(op, value, scope=scope, **kw)
                return as_(d, who, op, value, scope=scope, **kw)

            e = err(call("storage.path", relative="x", write=True), "ENV_MANAGED")
            assert "runtimes" in e.hint
            err(call("storage.write_file", b"x", path="a.txt"), "ENV_MANAGED")
            err(call("storage.mkdir", path="sub"), "ENV_MANAGED")
            err(call("storage.copy_in", source=str(src)), "ENV_MANAGED")
    err(d.dispatch("storage.write_file", b"x", scope="runtimes", path="dev/a.txt"), "ENV_MANAGED")
    assert not any((files() / "runtimes" / "dev").iterdir())
    # reading the path is fine
    ok(d.dispatch("storage.path", scope="runtimes/dev"))


def test_project_ops_refuse_runtime(d):
    make_envs(d)
    for op, args in (
        ("storage.run", {"task": "x"}),
        ("storage.notebook", {}),
        ("storage.approve_secrets", {"confirm": True}),
    ):
        for scope in ("runtimes/dev", "runtimes/store"):
            e = err(d.dispatch(op, scope=scope, **args), "NOT_A_PROJECT")
            assert "--kind project" in e.hint


def test_list_and_show_runtime(d):
    make_envs(d)
    ok(d.dispatch("storage.create", scope="work"))
    names = lambda **kw: [s["name"] for s in ok(d.dispatch("storage.list", **kw))["scopes"]]  # noqa: E731
    assert names(kind="runtime") == ["runtimes/dev"]
    assert names(kind="store") == ["runtimes/store"]
    assert names(kind="temp") == []
    assert "runtimes/dev" in names() and "work" in names()
    shown = ok(d.dispatch("storage.show", scope="runtimes/dev"))
    assert shown["kind"] == "runtime" and shown["path"] == str(files() / "runtimes" / "dev")
    assert "made_for" not in shown and "session_id" not in shown  # temp-only fields
    e = err(d.dispatch("storage.show", scope="runtimes/dve"), "SCOPE_NOT_FOUND")
    assert "runtimes/dev" in e.hint


def test_only_runtimes_trashes_runtime(d):
    make_envs(d)
    (files() / "runtimes" / "dev" / "runtime.toml").write_text("x", encoding="utf-8")
    for scope in ("runtimes/dev", "runtimes/store"):
        err(d.dispatch("storage.trash", scope=scope), "ENV_MANAGED")
        err(as_(d, "dataset", "storage.trash", scope=scope), "ENV_MANAGED")
    err(d.dispatch("storage.trash", scope="runtimes/dev", path="runtime.toml"), "ENV_MANAGED")
    assert (files() / "runtimes" / "dev" / "runtime.toml").exists()
    # nor the module scope that holds them
    err(d.dispatch("storage.trash", scope="runtimes"), "SCOPE_OWNED")
    got = ok(as_(d, "runtimes", "storage.trash", scope="runtimes/dev"))
    assert got["kind"] == "scope"
    assert not (files() / "runtimes" / "dev").exists()
    ok(as_(d, "runtimes", "storage.trash", scope="runtimes/store"))


def test_migration_keeps_projects_and_widens_kinds(tmp_path):
    from debox.core.catalog import Catalog
    from debox.storage.catalog import MIGRATIONS

    path = tmp_path / "storage.sqlite"
    with Catalog(path, MIGRATIONS[:2]) as old:
        old.execute(
            "INSERT INTO scopes (id, name, kind, created_at, updated_at) "
            "VALUES ('a', 'proj', 'project', 'now', 'now')"
        )
        old.execute("INSERT INTO project_state (scope, scaffold_commit) VALUES ('proj', 'abc')")
    with Catalog(path, MIGRATIONS) as cat:
        assert cat.one("SELECT scaffold_commit FROM project_state WHERE scope = 'proj'")
        row = cat.one("SELECT made_for, session_id FROM scopes WHERE name = 'proj'")
        assert dict(row) == {"made_for": None, "session_id": None}
        for kind in ("runtime", "store", "temp"):
            cat.execute(
                "INSERT INTO scopes (id, name, kind, created_at, updated_at) "
                f"VALUES ('{kind}', '{kind}', '{kind}', 'now', 'now')"
            )
        cat.execute("UPDATE scopes SET name = 'renamed' WHERE name = 'proj'")  # FK still cascades
        assert cat.one("SELECT 1 FROM project_state WHERE scope = 'renamed'")


def test_restore_of_a_runtime_is_refused_for_the_user(d):
    make_envs(d)
    (files() / "runtimes" / "dev" / "runtime.toml").write_text("x", encoding="utf-8")
    ok(d.dispatch("storage.create", scope="work"))
    tid = ok(as_(d, "runtimes", "storage.trash", scope="runtimes/dev"))["trash_id"]
    e = err(d.dispatch("storage.restore", trash_id=tid, to="work"), "KIND_RESERVED")
    assert "runtimes" in e.hint
    err(d.dispatch("storage.restore", trash_id=tid), "SCOPE_OWNED")
    assert not (files() / "work" / "dev").exists() and not (files() / "runtimes" / "dev").exists()
    names = [s["name"] for s in ok(d.dispatch("storage.list"))["scopes"]]
    assert "work/dev" not in names and "runtimes/dev" not in names
    # runtimes restores it in place, but not under a name that breaks the rule
    err(as_(d, "runtimes", "storage.restore", trash_id=tid, to="work"), "INVALID_NAME")
    ok(as_(d, "runtimes", "storage.restore", trash_id=tid))
    assert (files() / "runtimes" / "dev" / "runtime.toml").exists()


def test_restore_of_a_file_into_a_runtime_is_env_managed(d):
    make_envs(d)
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="a.txt"))
    tid = ok(d.dispatch("storage.trash", scope="work", path="a.txt"))["trash_id"]
    err(d.dispatch("storage.restore", trash_id=tid, to="runtimes/dev"), "ENV_MANAGED")
    assert not (files() / "runtimes" / "dev" / "a.txt").exists()


def test_user_trashing_runtimes_scope_is_scope_owned_either_way(d):
    ok(as_(d, "runtimes", "storage.ensure_module_scope", module="runtimes"))
    err(d.dispatch("storage.trash", scope="runtimes"), "SCOPE_OWNED")
    make_envs(d)
    e = err(d.dispatch("storage.trash", scope="runtimes"), "SCOPE_OWNED")
    assert "runtimes" in e.hint


def test_wrong_name_hints_fit_the_kind(d):
    ok(as_(d, "runtimes", "storage.ensure_module_scope", module="runtimes"))
    e = err(
        as_(d, "runtimes", "storage.create", scope="runtimes/other", kind="store"), "INVALID_NAME"
    )
    assert "runtimes/store" in e.hint and "taken" not in e.hint
    e = err(
        as_(d, "runtimes", "storage.create", scope="runtimes/store", kind="runtime"), "INVALID_NAME"
    )
    assert "taken by the package store" in e.hint
    make_envs(d)
    e = err(as_(d, "runtimes", "storage.create", scope="runtimes/dev/x"), "INSIDE_PROJECT")
    assert "plain folder" not in e.hint and "environment" in e.hint


def test_runtimes_trashes_a_path_inside_a_runtime(d):
    make_envs(d)
    (files() / "runtimes" / "dev" / "runtime.toml").write_text("x", encoding="utf-8")
    ok(as_(d, "runtimes", "storage.trash", scope="runtimes/dev", path="runtime.toml"))
    assert not (files() / "runtimes" / "dev" / "runtime.toml").exists()


def test_write_parquet_into_a_runtime_is_env_managed(d):
    import pyarrow as pa

    make_envs(d)
    table = pa.table({"a": [1]})
    err(
        d.dispatch("storage.write_parquet", table, scope="runtimes/dev", path="a.parquet"),
        "ENV_MANAGED",
    )
    err(
        as_(d, "runtimes", "storage.write_parquet", table, scope="runtimes/dev", path="a.parquet"),
        "ENV_MANAGED",
    )


def test_migration_keeps_a_lake_and_the_trash():
    import tempfile
    from pathlib import Path

    from debox.core.catalog import Catalog
    from debox.storage.catalog import MIGRATIONS

    path = Path(tempfile.mkdtemp()) / "storage.sqlite"
    with Catalog(path, MIGRATIONS[:3]) as old:
        old.execute(
            "INSERT INTO scopes (id, name, kind, status, alias, classification, owner, "
            "created_at, updated_at) VALUES ('l', 'sales', 'lake', 'done', 'sales_a', "
            "'restricted', 'dataset', 'c', 'u')"
        )
        old.execute(
            "INSERT INTO trash (id, scope, kind, deleted_at, bytes) "
            "VALUES ('t', 'sales', 'scope', 'now', 7)"
        )
    with Catalog(path, MIGRATIONS) as cat:
        row = dict(cat.one("SELECT * FROM scopes WHERE name = 'sales'"))
        assert (row["kind"], row["status"], row["alias"]) == ("lake", "done", "sales_a")
        assert (row["classification"], row["owner"]) == ("restricted", "dataset")
        assert cat.one("SELECT bytes FROM trash WHERE id = 't'")["bytes"] == 7


# -- gate(env_write=True): only the runtimes module, only runtime and store scopes -------------


def gate_result(d, scope, caller, env_write):
    t = d.tenant
    with StorageCatalog.for_tenant(t) as cat:
        try:
            scopes.gate(cat, t, t.files_root, scope, "x.txt", caller, env_write=env_write)
        except DeboxError as exc:
            return exc.code
    return "ok"


@pytest.mark.parametrize("scope", ["runtimes/dev", "runtimes/store"])
def test_env_write_lets_only_runtimes_into_an_env_scope(d, scope):
    make_envs(d)
    got = {
        (caller, flag): gate_result(d, scope, caller, flag)
        for caller in ("runtimes", None, "dataset")
        for flag in (False, True)
    }
    assert got == {
        ("runtimes", False): "ENV_MANAGED",
        (None, False): "ENV_MANAGED",
        ("dataset", False): "ENV_MANAGED",
        ("runtimes", True): "ok",
        (None, True): "SCOPE_OWNED",
        ("dataset", True): "SCOPE_OWNED",
    }


def test_env_write_changes_nothing_outside_env_scopes(d):
    make_envs(d)
    ok(as_(d, "dataset", "storage.ensure_module_scope", module="dataset"))
    ok(d.dispatch("storage.create", scope="mine"))
    for scope, caller in (("dataset", "runtimes"), ("dataset", None), ("mine", "runtimes")):
        assert gate_result(d, scope, caller, True) == gate_result(d, scope, caller, False)
    assert gate_result(d, "dataset", "runtimes", True) == "SCOPE_OWNED"
    assert gate_result(d, "mine", "runtimes", True) == "ok"
