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
    assert shown["made_for"] is None and shown["session_id"] is None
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
    err(d.dispatch("storage.trash", scope="runtimes"), "ENV_MANAGED")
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
