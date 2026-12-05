"""Storage scopes: containment, metadata, search, trash and the ``storage.*`` handlers."""

from __future__ import annotations

import json
import os
import time

import pytest

import debox
from debox.cli import main
from debox.contracts import Status
from debox.modules.database import AdapterRegistry
from debox.runtime import HandlerError
from debox.state import inventory
from debox.storage import StorageProvider, open_scope


@pytest.fixture
def home(tmp_path):
    return tmp_path / "Công Việc's home"  # non-ASCII and an apostrophe on purpose


@pytest.fixture
def run(home):
    def run(operation, **params):
        return debox.run(
            operation, params, settings={"home": str(home)}, adapters=AdapterRegistry([])
        )

    return run


def code(out):
    return out.result.errors[0].code


def refused(fn, *args, **kwargs):
    with pytest.raises(HandlerError) as exc:
        fn(*args, **kwargs)
    return exc.value.code


# -- the scope handle -----------------------------------------------------------------


def test_path_is_a_plain_checked_path_with_parents(home):
    scope = open_scope(home, "downloads/bank", create=True, purpose="statements")
    p = scope.path("2026-12/stmt.csv")
    assert type(p).__name__ in ("PosixPath", "WindowsPath")
    assert p.parent.is_dir()
    p.write_text("IBAN,amount\n")
    assert p == home / "files" / "downloads" / "bank" / "2026-12" / "stmt.csv"
    # the parent became a scope too, so listing finds it
    assert open_scope(home, "downloads").record()["status"] == "open"


@pytest.mark.parametrize(
    "relative",
    ["../x", "a/../../x", "/etc/passwd", "C:/x", "a\\b", "", "con.txt", "a/nul", "x. "],
)
def test_escapes_and_unportable_names_are_refused(home, relative):
    scope = open_scope(home, "s", create=True)
    assert refused(scope.path, relative) == "PATH_OUTSIDE_SCOPE"


def test_a_symlink_out_of_the_scope_is_refused(home, tmp_path):
    scope = open_scope(home, "s", create=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("x")
    try:
        os.symlink(outside, scope.root / "link", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks need extra rights on this platform")
    assert refused(scope.path, "link/secret.txt") == "PATH_OUTSIDE_SCOPE"
    assert refused(scope.path, "link/new.txt") == "PATH_OUTSIDE_SCOPE"
    assert list(scope.files()) == []  # search and listing skip it too


@pytest.mark.parametrize("name", ["Upper", "a//b", "/a", "a/", ".hidden", "a/../b", "-x"])
def test_bad_scope_names(home, name):
    assert refused(open_scope, home, name, create=True) == "BAD_SCOPE_NAME"


def test_home_inside_a_worktree_is_refused(tmp_path):
    (tmp_path / ".git").mkdir()
    assert refused(open_scope, tmp_path / "home", "s", create=True) == "PATH_IN_SOURCE_TREE"


def test_children_inherit_classification_unless_they_set_their_own(home):
    open_scope(home, "mail", create=True, classification="confidential")
    child = open_scope(home, "mail/bank/2026-12", create=True)
    assert child.classification() == "confidential"
    own = open_scope(home, "mail/public", create=True, classification="public")
    assert own.classification() == "public"
    assert refused(open_scope, home, "x", create=True, classification="secret") == "INVALID_PARAMS"


def test_duckdb_reads_a_scope_under_an_awkward_path(home):
    pq = pytest.importorskip("pyarrow.parquet")
    pa = pytest.importorskip("pyarrow")
    duckdb = pytest.importorskip("duckdb")
    scope = open_scope(home, "dumps/demo", create=True)
    pq.write_table(pa.table({"x": [1, 2]}), scope.path("a/part-0.parquet"))
    pq.write_table(pa.table({"x": [3]}), scope.path("b/it's.parquet"))
    source = scope.duckdb_source("**/*.parquet")
    assert duckdb.sql(f"SELECT sum(x) FROM {source}").fetchall() == [(6,)]
    assert refused(scope.duckdb_source, "**/*.csv") == "NO_FILES"


def test_provider_gives_each_run_its_own_scope(home):
    provider = StorageProvider(home)
    scope = provider.for_run(None, "transfer.fetch", "ABCDEF1234567890")
    assert scope.name.startswith("transfer/") and scope.name.endswith("/abcdef12")
    assert scope.record()["created_by"] == "transfer.fetch ABCDEF1234567890"
    assert provider.for_run(None, "transfer.fetch", "r", scope="mine").name == "mine"


# -- handlers -------------------------------------------------------------------------


def make_files(home):
    a = open_scope(home, "downloads", create=True)
    a.path("stmt-1.csv").write_text("IBAN VN123\n")
    a.path("bank/stmt-2.csv").write_text("nothing here\n")
    open_scope(home, "downloads/bank", create=True)
    b = open_scope(home, "dumps", create=True)
    b.path("big.bin").write_bytes(b"\0" * 2048)
    old = b.path("old.txt")
    old.write_text("IBAN old\n")
    stamp = time.time() - 10 * 86400
    os.utime(old, (stamp, stamp))


def test_create_list_show_and_mark(run, home):
    out = run("storage.create", scope="downloads/bank", purpose="statements")
    assert out.result.status is Status.SUCCESS
    assert code(run("storage.create", scope="downloads/bank")) == "SCOPE_EXISTS"
    open_scope(home, "downloads/bank").path("x.csv").write_text("12345")
    run("storage.mark", scope="downloads", status="done")
    listed = run("storage.list").report["scopes"]
    assert [(s["scope"], s["status"]) for s in listed] == [
        ("downloads/bank", "open"),  # open first
        ("downloads", "done"),
    ]
    assert listed[0]["files"] == 1 and listed[0]["bytes"] == 5
    shown = run("storage.show", scope="downloads").report
    assert shown["children"] == ["downloads/bank"] and shown["files"] == 1
    assert code(run("storage.show", scope="nope")) == "SCOPE_NOT_FOUND"
    assert code(run("storage.mark", scope="downloads", status="lost")) == "INVALID_PARAMS"


def test_search_across_scopes_and_children(run, home):
    make_files(home)

    def found(**params):
        return sorted(
            f"{f['scope']}:{f['path']}" for f in run("storage.search", **params).report["files"]
        )

    assert found(name="stmt*") == ["downloads:bank/stmt-2.csv", "downloads:stmt-1.csv"]
    assert found(text="iban") == ["downloads:stmt-1.csv", "dumps:old.txt"]
    assert found(text="iban", newer_than="7d") == ["downloads:stmt-1.csv"]
    assert found(older_than="7d") == ["dumps:old.txt"]
    assert found(min_bytes=1000) == ["dumps:big.bin"]
    assert found(scope="downloads/bank") == ["downloads/bank:stmt-2.csv"]
    limited = run("storage.search", limit=1).report
    assert len(limited["files"]) == 1 and limited["truncated"] is True
    assert code(run("storage.search", newer_than="soon")) == "INVALID_PARAMS"


def test_ls_mkdir_and_move(run, home):
    make_files(home)
    run("storage.mkdir", scope="downloads", path="archive")
    names = [e["name"] for e in run("storage.ls", scope="downloads").report["entries"]]
    assert names == ["archive", "bank", "stmt-1.csv"]
    run("storage.move", scope="downloads", path="stmt-1.csv", to_path="archive/stmt-1.csv")
    out = run(
        "storage.move",
        scope="dumps",
        path="big.bin",
        to_scope="downloads",
        to_path="archive/big.bin",
    )
    assert out.result.status is Status.SUCCESS
    assert [
        e["name"] for e in run("storage.ls", scope="downloads", path="archive").report["entries"]
    ] == [
        "big.bin",
        "stmt-1.csv",
    ]
    assert (
        code(
            run(
                "storage.move", scope="downloads", path="archive/big.bin", to_path="bank/stmt-2.csv"
            )
        )
        == "FILE_EXISTS"
    )
    assert (
        code(run("storage.move", scope="downloads", path="../x", to_path="y"))
        == "PATH_OUTSIDE_SCOPE"
    )


def test_delete_and_restore_a_file_and_a_whole_scope(run, home):
    make_files(home)
    trash_id = run("storage.delete", scope="downloads", path="stmt-1.csv").report["trash_id"]
    assert not (home / "files" / "downloads" / "stmt-1.csv").exists()
    run("storage.restore", trash_id=trash_id)
    assert (home / "files" / "downloads" / "stmt-1.csv").read_text() == "IBAN VN123\n"

    run("storage.mark", scope="downloads/bank", status="done")
    trash_id = run("storage.delete", scope="downloads").report["trash_id"]
    assert [s["scope"] for s in run("storage.list").report["scopes"]] == ["dumps"]
    assert [t["trash_id"] for t in run("storage.restore").report["trash"]] == [trash_id]
    run("storage.restore", trash_id=trash_id)
    restored = {s["scope"]: s["status"] for s in run("storage.list").report["scopes"]}
    assert restored == {"downloads": "open", "downloads/bank": "done", "dumps": "open"}
    assert (home / "files" / "downloads" / "bank" / "stmt-2.csv").exists()
    assert code(run("storage.restore", trash_id="../../etc")) == "NOT_FOUND"


def test_gc_empties_only_old_trash(run, home):
    make_files(home)
    trash_id = run("storage.delete", scope="dumps", path="old.txt").report["trash_id"]
    assert run("storage.gc").report["removed"] == []
    item = home / "files" / ".trash" / trash_id / "item.json"
    data = json.loads(item.read_text())
    data["deleted_at"] = "2020-01-01T00:00:00+00:00"
    item.write_text(json.dumps(data))
    assert run("storage.gc", dry_run=True).report["removed"] == [trash_id]
    assert item.exists()
    assert run("storage.gc").report["removed"] == [trash_id]
    assert not item.exists()


def test_state_items_classify_scope_files(home):
    assert inventory.classify("state/scopes/downloads/bank.toml").cls == inventory.PRIMARY
    assert inventory.classify("files/downloads/bank/x.csv").cls == inventory.DATA
    assert inventory.classify("files/.trash/123/item.json").cls == inventory.REBUILDABLE


def test_cli_round_trip(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "home"))
    assert main(["storage", "create", "notes", "--purpose", "scratch"]) == 0
    assert main(["storage", "mkdir", "notes", "a/b"]) == 0
    capsys.readouterr()
    assert main(["storage", "ls", "notes", "a"]) == 0
    assert json.loads(capsys.readouterr().out)["entries"][0]["name"] == "b"
    assert main(["storage", "mark", "notes", "done"]) == 0
    assert main(["storage", "ls", "notes", "../.."]) == 2
