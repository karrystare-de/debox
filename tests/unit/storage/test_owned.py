"""Module scopes, owner-only write paths, file and Parquet writes, classification (Task 9)."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from debox.contracts import Status
from debox.core.config import ModuleConfig
from debox.core.params import Params
from debox.core.tenant import case_insensitive, debox_home, resolve_tenant
from debox.dispatch import Dispatcher, Handler, ModuleSpec, NullRunStore, Outcome, Request
from debox.storage import MODULE
from debox.tenants import service

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and symlinks")


@dataclass(frozen=True, kw_only=True)
class CallParams(Params):
    op: str = field(metadata={"help": "Operation."})
    args: dict[str, Any] = field(default_factory=dict, metadata={"help": "Its params."})


def fake_module(name: str, owns_scope: bool = True) -> ModuleSpec:
    """A module whose `<name>.call` child-dispatches a storage op, so `caller` is real."""

    class Call(Handler):
        module = name
        params_cls = CallParams
        safety_tier = "S1"

        def on_handle(self, request: Request) -> Outcome:
            p = request.params
            res = self.context.dispatch(p.op, value=request.value, **p.args)
            return Outcome(report=res.report)

    Call.name = f"{name}.call"
    return ModuleSpec(name, ModuleConfig, (Call,), owns_scope=owns_scope)


@pytest.fixture
def d():
    service.create(debox_home(), "acme")
    disp = Dispatcher(resolve_tenant(debox_home(), "acme"), {}, NullRunStore())
    disp.register(MODULE)
    disp.register(fake_module("pipeline"))
    disp.register(fake_module("dataset"))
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


def as_(d, who, op, value=None, **args):
    return d.dispatch(f"{who}.call", value=value, op=op, args=args)


def ensure(d, module="pipeline"):
    return ok(as_(d, module, "storage.ensure_module_scope", module=module))


# -- module scopes and write paths -----------------------------------------------------


def test_owner_gets_write_path(d):
    made = ensure(d)
    assert made["path"] == str(files() / "pipeline") and Path(made["path"]).is_dir()
    assert made["kind"] == "module" and made["owner"] == "pipeline"
    if sys.platform != "win32":
        assert (Path(made["path"]).stat().st_mode & 0o777) == 0o700
    assert ensure(d)["path"] == made["path"]  # idempotent

    got = ok(as_(d, "pipeline", "storage.path", scope="pipeline", relative="runs/1", write=True))
    assert got["path"] == str(files() / "pipeline" / "runs" / "1")
    ok(d.dispatch("storage.create", scope="lakes/sales", kind="lake"))
    got = ok(as_(d, "dataset", "storage.path", scope="lakes/sales", relative="t", write=True))
    assert got["path"] == str(files() / "lakes" / "sales" / "t")
    # reads are open to everyone
    got = ok(d.dispatch("storage.path", scope="pipeline", relative="runs"))
    assert got["path"] == str(files() / "pipeline" / "runs")

    e = err(d.dispatch("storage.ensure_module_scope", module="pipeline"), "SCOPE_OWNED")
    assert "only pipeline" in e.message
    e = err(as_(d, "dataset", "storage.ensure_module_scope", module="pipeline"), "SCOPE_OWNED")


def test_non_owner_write_refused_with_hint(d):
    ensure(d)
    e = err(d.dispatch("storage.path", scope="pipeline", write=True), "SCOPE_OWNED")
    assert "pipeline" in e.hint
    err(as_(d, "dataset", "storage.path", scope="pipeline", write=True), "SCOPE_OWNED")
    ok(d.dispatch("storage.create", scope="lakes/sales", kind="lake"))
    e = err(d.dispatch("storage.path", scope="lakes/sales", write=True), "LAKE_READ_ONLY")
    assert "debox dataset write" in e.hint
    # write_file / write_parquet refuse owned scopes and lakes for every caller
    e = err(
        as_(d, "pipeline", "storage.write_file", b"x", scope="pipeline", path="a.txt"),
        "SCOPE_OWNED",
    )
    assert "storage.path" in e.hint
    err(d.dispatch("storage.write_file", b"x", scope="lakes/sales", path="a"), "LAKE_READ_ONLY")
    # a lake reached through its parent folder is still the lake
    err(d.dispatch("storage.write_file", b"x", scope="lakes", path="sales/a"), "LAKE_READ_ONLY")
    err(d.dispatch("storage.mkdir", scope="lakes", path="sales/t"), "LAKE_READ_ONLY")
    assert not (files() / "lakes" / "sales" / "a").exists()

    ok(d.dispatch("storage.create", scope="work"))
    for bad in ("../x", "a/../../x", str(files() / "elsewhere")):
        err(d.dispatch("storage.path", scope="work", relative=bad), "PATH_OUTSIDE_SCOPE")
        err(d.dispatch("storage.write_file", b"x", scope="work", path=bad), "PATH_OUTSIDE_SCOPE")
    # a user scope gives anyone a write path
    assert ok(d.dispatch("storage.path", scope="work", relative="a", write=True))["path"]


@POSIX
def test_symlink_escape_refused(d, tmp_path):
    ok(d.dispatch("storage.create", scope="work"))
    (files() / "work" / "out").symlink_to(tmp_path)
    err(d.dispatch("storage.path", scope="work", relative="out/x"), "PATH_OUTSIDE_SCOPE")
    err(d.dispatch("storage.write_file", b"x", scope="work", path="out/x"), "PATH_OUTSIDE_SCOPE")
    assert not (tmp_path / "x").exists()


def test_user_cannot_rename_or_trash_module_scope(d):
    # the name is reserved before the module made its scope
    e = err(d.dispatch("storage.create", scope="pipeline"), "SCOPE_RESERVED")
    assert "pipeline-2" in e.hint
    ok(d.dispatch("storage.create", scope="work"))
    err(d.dispatch("storage.rename", scope="work", new="pipeline"), "SCOPE_RESERVED")
    ensure(d)
    err(d.dispatch("storage.rename", scope="pipeline", new="x"), "SCOPE_OWNED")
    err(d.dispatch("storage.move", scope="pipeline", under="work"), "SCOPE_OWNED")
    err(d.dispatch("storage.mark", scope="pipeline", purpose="mine"), "SCOPE_OWNED")
    e = err(d.dispatch("storage.create", scope="pipeline/sub"), "SCOPE_OWNED")
    assert "pipeline" in e.hint
    err(d.dispatch("storage.mkdir", scope="pipeline", path="x"), "SCOPE_OWNED")
    err(d.dispatch("storage.move", scope="work", under="pipeline"), "SCOPE_OWNED")
    # another module is refused too
    err(as_(d, "dataset", "storage.rename", scope="pipeline", new="x"), "SCOPE_OWNED")
    # the user still renames and marks a whole lake
    ok(d.dispatch("storage.create", scope="sales", kind="lake"))
    ok(d.dispatch("storage.mark", scope="sales", purpose="q3"))
    ok(d.dispatch("storage.rename", scope="sales", new="sales-old"))
    # storage.trash (Task 10) uses the same guard
    assert ok(d.dispatch("storage.show", scope="pipeline"))["owner"] == "pipeline"


def test_user_folder_with_reserved_name_blocks_module_scope(d):
    with d._lock:  # a folder made before the module was installed
        from debox.storage.catalog import StorageCatalog

        with StorageCatalog.for_tenant(d.tenant) as cat:
            cat.execute(
                "INSERT INTO scopes (id, name, kind, created_at, updated_at) "
                "VALUES ('x', 'pipeline', 'folder', 'now', 'now')"
            )
    e = err(as_(d, "pipeline", "storage.ensure_module_scope", module="pipeline"), "SCOPE_EXISTS")
    assert "debox storage rename pipeline" in e.hint


# -- writes ---------------------------------------------------------------------------


def test_write_file_and_mkdir(d, tmp_path):
    ok(d.dispatch("storage.create", scope="work"))
    got = ok(d.dispatch("storage.write_file", b"hello", scope="work", path="a/b/c.txt"))
    target = files() / "work" / "a" / "b" / "c.txt"
    assert got["path"] == str(target) and got["size"] == 5
    assert target.read_bytes() == b"hello"
    if sys.platform != "win32":
        assert (target.parent.stat().st_mode & 0o777) == 0o700
    src = tmp_path / "in.bin"
    src.write_bytes(b"\x00\x01")
    ok(d.dispatch("storage.write_file", scope="work", path="in.bin", from_file=str(src)))
    assert (files() / "work" / "in.bin").read_bytes() == b"\x00\x01"
    e = err(d.dispatch("storage.write_file", scope="work", path="x"), "INVALID_PARAMS")
    assert "--from-file" in e.hint
    e = err(d.dispatch("storage.write_file", "text", scope="work", path="x"), "INVALID_PARAMS")
    assert "encode" in e.hint
    err(
        d.dispatch("storage.write_file", scope="work", path="x", from_file=str(tmp_path / "no")),
        "FILE_NOT_FOUND",
    )

    made = ok(d.dispatch("storage.mkdir", scope="work", path="raw/2026"))
    assert made["path"] == str(files() / "work" / "raw" / "2026") and made["created"] is True
    assert ok(d.dispatch("storage.mkdir", scope="work", path="raw/2026"))["created"] is False


def test_overwrite_needs_flag(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"one", scope="work", path="a.txt"))
    e = err(d.dispatch("storage.write_file", b"two", scope="work", path="a.txt"), "FILE_EXISTS")
    assert "--if-exists overwrite" in e.hint and "a-2.txt" in e.hint
    table = pa.table({"x": [1]})
    err(d.dispatch("storage.write_parquet", table, scope="work", path="a.txt"), "FILE_EXISTS")
    assert (files() / "work" / "a.txt").read_bytes() == b"one"
    ok(d.dispatch("storage.write_file", b"two", scope="work", path="a.txt", if_exists="overwrite"))
    assert (files() / "work" / "a.txt").read_bytes() == b"two"
    assert sorted(p.name for p in (files() / "work").iterdir()) == ["a.txt"]  # no temp left


def test_busy_target_is_resource_busy(d, monkeypatch):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"one", scope="work", path="a.txt"))

    def busy(src, dst):
        exc = PermissionError(13, "in use")
        exc.winerror = 32
        raise exc

    with monkeypatch.context() as m:
        m.setattr(os, "replace", busy)
        e = err(
            d.dispatch(
                "storage.write_file", b"two", scope="work", path="a.txt", if_exists="overwrite"
            ),
            "RESOURCE_BUSY",
        )
        assert "Close" in e.hint
    assert sorted(p.name for p in (files() / "work").iterdir()) == ["a.txt"]


def test_write_parquet_table_and_batches(d):
    ok(d.dispatch("storage.create", scope="work"))
    table = pa.table({"id": [1, 2, 3], "name": ["a", "b", "c"]})
    got = ok(d.dispatch("storage.write_parquet", table, scope="work", path="t/one.parquet"))
    target = files() / "work" / "t" / "one.parquet"
    assert got["path"] == str(target) and got["rows"] == 3
    assert got["size"] == target.stat().st_size > 0
    assert pq.read_table(target).equals(table)

    pulled = []

    def batches():
        for i in range(3):
            pulled.append(i)
            yield pa.record_batch({"id": [i, i + 10]})

    reader = pa.RecordBatchReader.from_batches(pa.schema({"id": pa.int64()}), batches())
    got = ok(d.dispatch("storage.write_parquet", reader, scope="work", path="two.parquet"))
    assert got["rows"] == 6 and pulled == [0, 1, 2]
    assert pq.read_table(files() / "work" / "two.parquet").num_rows == 6

    e = err(d.dispatch("storage.write_parquet", scope="work", path="x.parquet"), "INVALID_PARAMS")
    assert "Python" in e.hint
    err(d.dispatch("storage.write_parquet", b"x", scope="work", path="x"), "INVALID_PARAMS")


# -- classification -------------------------------------------------------------------


def test_write_parquet_classification_blocked_and_override_recorded(d):
    ok(d.dispatch("storage.create", scope="open", classification="public"))
    table = pa.table({"x": [1]})

    def write(**kw):
        return as_(d, "dataset", "storage.write_parquet", table, scope="open", **kw)

    e = err(write(path="a.parquet", classification="confidential"), "CLASSIFICATION_BLOCKED")
    assert "allow_classification=confidential" in e.hint
    assert "debox storage mark open --classification confidential" in e.hint
    err(
        write(path="a.parquet", classification="confidential", allow_classification="internal"),
        "CLASSIFICATION_BLOCKED",
    )
    assert not (files() / "open" / "a.parquet").exists()
    got = ok(
        write(path="a.parquet", classification="confidential", allow_classification="restricted")
    )
    assert got["classification_override"] == {
        "value": "confidential",
        "scope": "public",
        "allowed": "restricted",
    }
    assert "classification_override" not in ok(write(path="b.parquet", classification="public"))

    # a user's own value counts as internal: stricter than public
    err(
        d.dispatch("storage.write_parquet", table, scope="open", path="c"), "CLASSIFICATION_BLOCKED"
    )
    ok(
        d.dispatch(
            "storage.write_file", b"x", scope="open", path="c", allow_classification="internal"
        )
    )
    err(
        d.dispatch("storage.write_file", b"x", scope="open", path="d", classification="public"),
        "INVALID_PARAMS",
    )  # internal param: child dispatch only

    # the strictest level up the chain counts; none set anywhere means internal
    ok(d.dispatch("storage.create", scope="vault", classification="restricted"))
    ok(d.dispatch("storage.create", scope="vault/pub", classification="public"))
    ok(d.dispatch("storage.create", scope="plain"))
    restricted = {"classification": "restricted"}
    ok(as_(d, "dataset", "storage.write_parquet", table, scope="vault/pub", path="x", **restricted))
    ok(d.dispatch("storage.write_parquet", table, scope="plain", path="x"))
    confidential = {"classification": "confidential"}
    res = as_(d, "dataset", "storage.write_file", b"x", scope="plain", path="y", **confidential)
    err(res, "CLASSIFICATION_BLOCKED")


# -- other tenants --------------------------------------------------------------------


def test_other_tenant_path_refused(d):
    service.create(debox_home(), "other")
    theirs = debox_home() / "tenants" / "other" / "files" / "secret.txt"
    theirs.write_bytes(b"theirs")
    ok(d.dispatch("storage.create", scope="work"))
    sneaky = "../../../other/files/x.txt"
    err(d.dispatch("storage.write_file", b"x", scope="work", path=sneaky), "OTHER_TENANT_PATH")
    err(d.dispatch("storage.path", scope="work", relative=sneaky), "OTHER_TENANT_PATH")
    err(
        d.dispatch("storage.mkdir", scope="work", path="../../../other/files/d"),
        "OTHER_TENANT_PATH",
    )
    err(
        d.dispatch("storage.write_file", scope="work", path="a", from_file=str(theirs)),
        "OTHER_TENANT_PATH",
    )
    assert not (files() / "work" / "a").exists()
    assert not (theirs.parent / "x.txt").exists()


# -- review fixes ---------------------------------------------------------------------


def _link_scope(d, name: str, target: Path) -> None:
    """A user scope whose folder was swapped for a link."""
    ok(d.dispatch("storage.create", scope=name))
    (files() / name).rmdir()
    (files() / name).symlink_to(target, target_is_directory=True)


@POSIX
def test_symlinked_scope_folder_cannot_reach_owned_scopes(d, tmp_path):
    ensure(d)
    ok(d.dispatch("storage.create", scope="lakes/sales", kind="lake"))
    _link_scope(d, "ln-mod", files() / "pipeline")
    _link_scope(d, "ln-lake", files() / "lakes" / "sales")
    _link_scope(d, "ln-out", tmp_path)
    _link_scope(d, "ln-parent", files() / "lakes")  # the lake is a child of the link
    for scope, path, code in (
        ("ln-mod", "x", "SCOPE_OWNED"),
        ("ln-lake", "x", "LAKE_READ_ONLY"),
        ("ln-out", "x", "PATH_OUTSIDE_SCOPE"),
        ("ln-parent", "sales/x", "LAKE_READ_ONLY"),
    ):
        err(d.dispatch("storage.write_file", b"x", scope=scope, path=path), code)
        err(d.dispatch("storage.mkdir", scope=scope, path=path), code)
        err(d.dispatch("storage.path", scope=scope, relative=path, write=True), code)
    assert not (files() / "pipeline" / "x").exists() and not (tmp_path / "x").exists()


def test_module_gets_no_write_path_on_user_scope(d):
    ok(d.dispatch("storage.create", scope="work"))
    e = err(as_(d, "dataset", "storage.path", scope="work", write=True), "SCOPE_NOT_OWNED")
    assert "storage.write_file" in e.hint and "storage.write_parquet" in e.hint
    assert ok(as_(d, "dataset", "storage.path", scope="work"))["path"]  # reading is fine
    assert ok(d.dispatch("storage.path", scope="work", write=True))["path"]  # the user may


def test_case_folding_follows_the_volume(d):
    ok(d.dispatch("storage.create", scope="lakes/sales", kind="lake"))
    res = d.dispatch("storage.write_file", b"x", scope="lakes", path="SALES/x")
    if case_insensitive(files()):
        err(res, "LAKE_READ_ONLY")
    else:
        assert ok(res)["path"] == str(files() / "lakes" / "SALES" / "x")


def test_classification_uses_the_deepest_scope_of_the_target(d):
    ok(d.dispatch("storage.create", scope="pub"))
    ok(d.dispatch("storage.create", scope="pub/low", classification="public"))
    e = err(
        d.dispatch("storage.write_file", b"x", scope="pub", path="low/x"), "CLASSIFICATION_BLOCKED"
    )
    assert "debox storage mark pub/low" in e.hint
    ok(d.dispatch("storage.create", scope="open", classification="public"))
    ok(d.dispatch("storage.create", scope="open/safe", classification="restricted"))
    secret = {"classification": "confidential"}
    ok(as_(d, "dataset", "storage.write_file", b"x", scope="open", path="safe/x", **secret))


def test_path_reports_deepest_level_and_kind(d):
    """A read path says which scope holds it, that scope's kind, and the level of what can be
    read there: the deepest scope's (its parents' included) and every child scope's below."""
    ok(d.dispatch("storage.create", scope="raw"))
    ok(d.dispatch("storage.create", scope="raw/hr", classification="restricted"))
    ok(d.dispatch("storage.create", scope="lakes/sales", kind="lake", classification="public"))
    ok(d.dispatch("storage.create", scope="secret", classification="confidential"))
    ok(d.dispatch("storage.create", scope="secret/open", classification="public"))

    def path(scope: str, relative: str = "") -> tuple[str, str, str]:
        got = ok(d.dispatch("storage.path", scope=scope, relative=relative))
        assert got["path"] == str(files().joinpath(*scope.split("/"), *relative.split("/")))
        return got["scope"], got["kind"], got["level"]

    def scope_level(scope: str, relative: str = "") -> str:
        return ok(d.dispatch("storage.path", scope=scope, relative=relative))["scope_level"]

    # a file in a child scope, asked through its parent, takes the child's level
    assert path("raw", "hr/pay.csv") == ("raw/hr", "folder", "restricted")
    assert path("raw", "2026/a.csv") == ("raw", "folder", "internal")
    # a folder that holds a stricter child scope is as strict as that child
    assert path("raw") == ("raw", "folder", "restricted")
    assert path("raw", "hr") == ("raw/hr", "folder", "restricted")
    assert path("lakes/sales", "orders/part-0.parquet") == ("lakes/sales", "lake", "public")
    # a child scope is never laxer than its parent
    assert path("secret", "open/a.csv") == ("secret/open", "folder", "confidential")
    # the holding scope's own level, without the child scopes below the path (what a
    # pattern over one folder's files reads)
    assert scope_level("raw") == "internal" and scope_level("raw", "hr") == "restricted"
    assert scope_level("secret", "open") == "confidential"


def test_value_stream_failure_is_typed_and_cleaned_up(d):
    ok(d.dispatch("storage.create", scope="work"))

    def batches():
        yield pa.record_batch({"id": [1]})
        raise RuntimeError("source went away: secret=hunter2")

    reader = pa.RecordBatchReader.from_batches(pa.schema({"id": pa.int64()}), batches())
    res = d.dispatch("storage.write_parquet", reader, scope="work", path="t/x.parquet")
    e = err(res, "VALUE_STREAM_FAILED")
    assert e.category == "INVALID_INPUT" and "RuntimeError" in e.message
    assert "hunter2" not in e.message + e.hint and "data source" in e.hint
    assert list((files() / "work").iterdir()) == []


def test_write_needs_a_file_name(d):
    ok(d.dispatch("storage.create", scope="work"))
    for path in ("", ".", "a/.."):
        e = err(d.dispatch("storage.write_file", b"x", scope="work", path=path), "INVALID_PARAMS")
        assert "file name" in e.hint
    err(
        d.dispatch("storage.write_parquet", pa.table({"x": [1]}), scope="work", path=""),
        "INVALID_PARAMS",
    )


def test_write_file_reports_where_size_and_hash(d, tmp_path):
    import hashlib

    ok(d.dispatch("storage.create", scope="work"))
    src = tmp_path / "in.bin"
    src.write_bytes(b"abc")
    got = ok(d.dispatch("storage.write_file", scope="work", path="a/b.bin", from_file=str(src)))
    assert got["scope"] == "work" and got["rel_path"] == "a/b.bin" and got["source"] == "in.bin"
    assert got["sha256"] == hashlib.sha256(b"abc").hexdigest() and got["size"] == 3
    got = ok(
        d.dispatch("storage.write_file", b"zz", scope="work", path="a/b.bin", if_exists="overwrite")
    )
    assert got["sha256"] == hashlib.sha256(b"zz").hexdigest() and "source" not in got
    table = pa.table({"x": [1]})  # only write_file hashes: others would re-read what they wrote
    assert "sha256" not in ok(d.dispatch("storage.write_parquet", table, scope="work", path="p"))


def test_from_file_streams_and_reports_overwrite(d, tmp_path, monkeypatch):
    ok(d.dispatch("storage.create", scope="work"))
    src = tmp_path / "in.bin"
    src.write_bytes(b"abc")

    def no_read(self):
        raise AssertionError("read the whole file into memory")

    monkeypatch.setattr(Path, "read_bytes", no_read)
    got = ok(d.dispatch("storage.write_file", scope="work", path="a", from_file=str(src)))
    assert got["action"] == "written" and got["size"] == 3
    got = ok(d.dispatch("storage.write_file", b"zz", scope="work", path="a", if_exists="overwrite"))
    assert got["action"] == "overwritten"
    table = pa.table({"x": [1]})
    assert ok(d.dispatch("storage.write_parquet", table, scope="work", path="p"))["action"] == (
        "written"
    )


def test_ensure_module_scope_is_hidden():
    from debox.api import facade_for
    from debox.session import operations

    names = [o.name for o in operations()]
    assert "storage.write_file" in names and "storage.ensure_module_scope" not in names
    facade = facade_for(MODULE, lambda *a, **k: None)["storage"]
    assert hasattr(facade, "write_file") and "ensure_module_scope" not in dir(facade)


def test_completion_lists_scopes_and_paths(d, capsys):
    from debox.cli.main import main

    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="a/b.txt"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="c.txt"))

    def complete(*words):
        assert main(["_complete", *words]) == 0
        return capsys.readouterr().out.split()

    assert "work" in complete("storage", "show", "")
    assert complete("storage", "write_file", "work", "") == ["a/", "c.txt"]
    assert complete("storage", "write_file", "work", "a/") == ["a/b.txt"]
    assert complete("storage", "path", "work", "--relative", "c") == ["c.txt"]
    assert complete("storage", "write_file", "work", "../") == []


@POSIX
def test_write_must_land_in_a_scope(d):
    ok(d.dispatch("storage.create", scope="lakes/sales", kind="lake"))
    ok(d.dispatch("storage.write_file", b"x", scope="lakes", path="other/x"))  # auto parent
    (files() / "bare").mkdir()
    _link_scope(d, "ln-root", files())
    _link_scope(d, "ln-bare", files() / "bare")
    for scope in ("ln-root", "ln-bare"):
        e = err(d.dispatch("storage.write_file", b"x", scope=scope, path="x"), "PATH_OUTSIDE_SCOPE")
        assert f"'{scope}' is a link" in e.hint
    assert not (files() / "x").exists() and not (files() / "bare" / "x").exists()


@POSIX
def test_link_refusals_name_the_link(d, tmp_path):
    ok(d.dispatch("storage.create", scope="work"))
    (files() / "work" / "out").symlink_to(tmp_path)
    e = err(
        d.dispatch("storage.write_file", b"x", scope="work", path="out/x"), "PATH_OUTSIDE_SCOPE"
    )
    assert "'out' is a link that leads outside the scope" in e.hint
    ensure(d)
    _link_scope(d, "ln-mod", files() / "pipeline")
    e = err(d.dispatch("storage.write_file", b"x", scope="ln-mod", path="x"), "SCOPE_OWNED")
    assert "'ln-mod' is a link" in e.hint


def test_completion_honours_tenant_and_offers_last(d, capsys):
    from debox.cli.main import main

    service.create(debox_home(), "other")  # two tenants: no default tenant
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"x", scope="work", path="c.txt"))

    def complete(*words):
        assert main(["_complete", *words]) == 0
        return capsys.readouterr().out.split()

    assert complete("storage", "show", "") == ["@last"]  # no default tenant: no names
    assert complete("--tenant", "acme", "storage", "show", "") == ["work", "@last"]
    assert complete("--tenant", "acme", "storage", "write_file", "work", "") == ["c.txt"]


def test_facade_takes_value_for_write_ops():
    import inspect

    from debox.api import facade_for

    facade = facade_for(MODULE, lambda *a, **k: (a, k))["storage"]
    param = inspect.signature(facade.write_parquet).parameters["value"]
    assert param.default is None and param.kind is inspect.Parameter.KEYWORD_ONLY
    assert "value" in inspect.signature(facade.write_file).parameters
    assert "value" not in inspect.signature(facade.create).parameters
    assert facade.write_file(value=b"x", scope="s", path="p") == (
        ("storage.write_file",),
        {"value": b"x", "scope": "s", "path": "p"},
    )


# -- staged files and if_exists (Task 12) ---------------------------------------------------


def runtimes_module() -> ModuleSpec:
    """The executor's stand-in: `runtimes.call` child-dispatches a storage op (`staged` is
    for modules, not for people) and passes the whole result on, errors included."""

    class Call(Handler):
        name = "runtimes.call"
        module = "runtimes"
        params_cls = CallParams
        safety_tier = "S1"

        def on_handle(self, request: Request) -> Outcome:
            p = request.params
            res = self.context.dispatch(p.op, value=request.value, check=False, **p.args)
            return Outcome(res.status, res.report, res.warnings, res.errors)

    return ModuleSpec("runtimes", ModuleConfig, (Call,))


def write(d, value=None, **args):
    """`storage.write_file` as a module would call it."""
    if not any(m.name == "runtimes" for m in d.modules()):
        d.register(runtimes_module())
    return d.dispatch("runtimes.call", value=value, op="storage.write_file", args=args)


def staged_file(d, content: bytes = b"staged!") -> Path:
    """A file in a fresh temp scope, as a runtime call leaves it."""
    if not any(m.name == "runtimes" for m in d.modules()):
        d.register(runtimes_module())
    made = ok(
        d.dispatch(
            "runtimes.call",
            op="storage.temp_create",
            args={"purpose": "echo.say run R1", "session": d.session_id},
        )
    )
    path = Path(made["path"]) / "out.bin"
    path.write_bytes(content)
    return path


def test_staged_file_moved_into_place(d):
    ok(d.dispatch("storage.create", scope="work"))
    src = staged_file(d)
    got = ok(write(d, scope="work", path="in/a.bin", staged=str(src)))
    target = files() / "work" / "in" / "a.bin"
    assert target.read_bytes() == b"staged!" and not src.exists()  # moved, not copied
    assert got["action"] == "written" and got["source"] == "out.bin"
    assert sorted(p.name for p in target.parent.iterdir()) == ["a.bin"]  # no temp left


def test_staged_outside_temp_refused(d, tmp_path):
    ok(d.dispatch("storage.create", scope="work"))
    outside = tmp_path / "x.bin"
    outside.write_bytes(b"x")
    inside_files = files() / "work" / "y.bin"
    inside_files.write_bytes(b"y")
    for bad in (outside, inside_files, files()):
        e = err(write(d, scope="work", path="a", staged=str(bad)), "NOT_STAGED")
        assert "temp scope" in e.hint
    assert outside.exists() and inside_files.exists() and not (files() / "work" / "a").exists()
    # the temp root and a path that climbs out of a temp scope are not staged files either
    src = staged_file(d)
    for bad in (src.parent.parent, src.parent / ".." / ".." / "x.bin"):
        err(write(d, scope="work", path="a", staged=str(bad)), "NOT_STAGED")
    assert src.exists()


def test_if_exists_fail_names_file(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"one", scope="work", path="a.txt"))
    e = err(d.dispatch("storage.write_file", b"two", scope="work", path="a.txt"), "FILE_EXISTS")
    assert "a.txt" in e.message and "--if-exists overwrite" in e.hint
    err(
        d.dispatch("storage.write_file", b"two", scope="work", path="a.txt", if_exists="fail"),
        "FILE_EXISTS",
    )
    assert (files() / "work" / "a.txt").read_bytes() == b"one"
    err(
        d.dispatch("storage.write_file", b"two", scope="work", path="a.txt", if_exists="maybe"),
        "INVALID_PARAMS",
    )


def test_if_exists_skip_reports_skipped(d):
    import hashlib

    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"one", scope="work", path="a.txt"))
    got = ok(
        d.dispatch("storage.write_file", b"two!", scope="work", path="a.txt", if_exists="skip")
    )
    assert got["action"] == "skipped" and (files() / "work" / "a.txt").read_bytes() == b"one"
    # the report describes the file that is there, not the one that was refused
    assert got["size"] == 3 and got["sha256"] == hashlib.sha256(b"one").hexdigest()
    again = ok(
        d.dispatch("storage.write_file", b"new", scope="work", path="b.txt", if_exists="skip")
    )
    assert again["action"] == "written"
    (files() / "work" / "dir").mkdir()  # a folder is never skipped over
    err(
        d.dispatch("storage.write_file", b"x", scope="work", path="dir", if_exists="skip"),
        "FILE_EXISTS",
    )


def test_case_collision_counts_as_exists(d):
    ok(d.dispatch("storage.create", scope="work"))
    if not case_insensitive(files() / "work"):
        pytest.skip("needs a case-insensitive file system")
    ok(d.dispatch("storage.write_file", b"one", scope="work", path="Report.CSV"))
    e = err(
        d.dispatch("storage.write_file", b"two", scope="work", path="report.csv"), "FILE_EXISTS"
    )
    assert "report.csv" in e.message.lower()
    got = ok(
        d.dispatch("storage.write_file", b"two", scope="work", path="report.csv", if_exists="skip")
    )
    assert got["action"] == "skipped"
    got = ok(
        d.dispatch(
            "storage.write_file", b"two", scope="work", path="REPORT.csv", if_exists="overwrite"
        )
    )
    assert got["action"] == "overwritten"
    assert len(list((files() / "work").iterdir())) == 1


def test_report_has_size_and_sha256(d):
    import hashlib

    ok(d.dispatch("storage.create", scope="work"))
    got = ok(write(d, b"abc", scope="work", path="a"))
    assert got["path"] == str(files() / "work" / "a") and got["size"] == 3
    assert got["sha256"] == hashlib.sha256(b"abc").hexdigest() and got["action"] == "written"
    got = ok(write(d, b"abcd", scope="work", path="a", if_exists="overwrite"))
    assert got["size"] == 4 and got["action"] == "overwritten"
    src = staged_file(d, b"xyz")
    got = ok(write(d, scope="work", path="s", staged=str(src)))
    assert got["size"] == 3 and got["sha256"] == hashlib.sha256(b"xyz").hexdigest()


def test_staged_and_other_sources_conflict(d, tmp_path):
    ok(d.dispatch("storage.create", scope="work"))
    src = staged_file(d)
    other = tmp_path / "o"
    other.write_bytes(b"o")
    e = err(
        write(d, scope="work", path="a", staged=str(src), from_file=str(other)),
        "INVALID_PARAMS",
    )
    assert "staged" in e.message
    err(
        write(d, b"v", scope="work", path="a", staged=str(src)),
        "INVALID_PARAMS",
    )
    err(
        write(d, scope="work", path="a", staged=str(src.parent / "missing")),
        "FILE_NOT_FOUND",
    )
    assert src.exists()


def test_staged_skip_and_overwrite(d):
    ok(d.dispatch("storage.create", scope="work"))
    ok(write(d, b"one", scope="work", path="a"))
    src = staged_file(d, b"two!")
    got = ok(write(d, scope="work", path="a", staged=str(src), if_exists="skip"))
    assert got["action"] == "skipped" and (files() / "work" / "a").read_bytes() == b"one"
    got = ok(write(d, scope="work", path="a", staged=str(src), if_exists="overwrite"))
    assert got["action"] == "overwritten" and (files() / "work" / "a").read_bytes() == b"two!"


def test_staged_file_of_another_session_refused(d):
    """The row's session decides, not `made_for`: the plugin is the caller of a staged write."""
    from debox.storage.catalog import StorageCatalog

    ok(d.dispatch("storage.create", scope="work"))
    src = staged_file(d)
    with StorageCatalog.for_tenant(d.tenant) as cat:
        cat.execute("UPDATE scopes SET session_id = ? WHERE name = ?", ("OTHER", src.parent.name))
    e = err(write(d, scope="work", path="a", staged=str(src)), "SESSION_MISMATCH")
    assert "session_id" in e.hint
    assert src.exists() and not (files() / "work" / "a").exists()


def test_staged_folder_is_not_a_staged_file(d):
    ok(d.dispatch("storage.create", scope="work"))
    src = staged_file(d)
    (src.parent / "sub").mkdir()
    e = err(write(d, scope="work", path="a", staged=str(src.parent / "sub")), "NOT_STAGED")
    assert "not a file" in e.message
    assert (src.parent / "sub").is_dir()


def test_staged_move_across_devices_is_hinted(d, monkeypatch):
    import errno

    ok(d.dispatch("storage.create", scope="work"))
    src = staged_file(d)
    real = os.replace

    def replace(a, b, *args, **kw):
        if Path(a) == src:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real(a, b, *args, **kw)

    with monkeypatch.context() as m:
        m.setattr(os, "replace", replace)
        err(write(d, scope="work", path="a", staged=str(src)), "MOVE_ACROSS_DEVICES")
    assert src.read_bytes() == b"staged!" and not (files() / "work" / "a").exists()
    assert sorted(p.name for p in (files() / "work").iterdir()) == []  # no temp left


def test_staged_file_comes_back_when_the_final_replace_fails(d, monkeypatch):
    ok(d.dispatch("storage.create", scope="work"))
    ok(write(d, b"one", scope="work", path="a"))
    src = staged_file(d, b"two!")
    real = os.replace

    def replace(a, b, *args, **kw):
        if Path(b) == files() / "work" / "a":  # the final replace, as Windows refuses it
            exc = PermissionError(13, "The process cannot access the file")
            exc.winerror = 32
            raise exc
        return real(a, b, *args, **kw)

    with monkeypatch.context() as m:
        m.setattr(os, "replace", replace)
        err(
            write(d, scope="work", path="a", staged=str(src), if_exists="overwrite"),
            "RESOURCE_BUSY",
        )
    assert src.read_bytes() == b"two!"  # the runtime's output is not lost
    assert (files() / "work" / "a").read_bytes() == b"one"
    assert [p.name for p in (files() / "work").iterdir()] == ["a"]  # no temp left


def test_write_file_dry_run_checks_everything_writes_nothing(d, tmp_path):
    """G18: a dry run runs the write's gate, its classification check and `if_exists`, and
    fails exactly as the write would; it writes nothing, makes no folder and moves no staged
    file. A source given is checked too; with none, the target alone is."""
    import hashlib

    ok(d.dispatch("storage.create", scope="work"))
    ok(d.dispatch("storage.write_file", b"one", scope="work", path="a.txt"))

    def dry(value=None, **args):
        return d.dispatch("storage.write_file", value, scope="work", dry_run=True, **args)

    got = ok(dry(b"new", path="in/b.txt"))
    assert got["action"] == "would_write" and got["dry_run"] is True
    assert got["rel_path"] == "in/b.txt" and got["path"] == str(files() / "work" / "in" / "b.txt")
    assert not (files() / "work" / "in").exists()  # no folder made for it
    assert ok(dry(path="c.txt"))["action"] == "would_write"  # no source: the target alone
    e = err(dry(b"two", path="a.txt"), "FILE_EXISTS")  # as the write says it
    assert "--if-exists overwrite" in e.hint
    assert ok(dry(b"two", path="a.txt", if_exists="overwrite"))["action"] == "would_overwrite"
    skip = ok(dry(b"two", path="a.txt", if_exists="skip"))
    assert skip["action"] == "would_skip"  # and what is there, as a skip says
    assert skip["size"] == 3 and skip["sha256"] == hashlib.sha256(b"one").hexdigest()
    (files() / "work" / "dir").mkdir()
    err(dry(b"x", path="dir", if_exists="skip"), "FILE_EXISTS")
    assert (files() / "work" / "a.txt").read_bytes() == b"one"

    # the gate: lakes, owned scopes and paths outside the scope
    ok(d.dispatch("storage.create", scope="lakes/sales", kind="lake"))
    err(
        d.dispatch("storage.write_file", b"x", scope="lakes/sales", path="a", dry_run=True),
        "LAKE_READ_ONLY",
    )
    ensure(d)
    res = as_(d, "pipeline", "storage.write_file", b"x", scope="pipeline", path="a", dry_run=True)
    err(res, "SCOPE_OWNED")
    err(dry(b"x", path="../x"), "PATH_OUTSIDE_SCOPE")
    err(dry(b"x", path=""), "INVALID_PARAMS")

    # the level: blocked as the write is, and an override recorded
    ok(d.dispatch("storage.create", scope="open", classification="public"))
    open_ = {"scope": "open", "path": "a.txt", "dry_run": True}
    err(d.dispatch("storage.write_file", b"x", **open_), "CLASSIFICATION_BLOCKED")
    got = ok(d.dispatch("storage.write_file", b"x", allow_classification="internal", **open_))
    assert got["classification_override"] == {
        "value": "internal",
        "scope": "public",
        "allowed": "internal",
    }
    assert list((files() / "open").iterdir()) == []

    # a source given is checked: a missing file, text for bytes; a staged file stays put
    err(dry(path="x", from_file=str(tmp_path / "no")), "FILE_NOT_FOUND")
    err(dry("text", path="x"), "INVALID_PARAMS")
    src = staged_file(d)
    got = ok(write(d, scope="work", path="s.bin", staged=str(src), dry_run=True))
    assert got["action"] == "would_write" and src.exists()
    err(write(d, scope="work", path="s.bin", staged=str(tmp_path), dry_run=True), "NOT_STAGED")
    assert sorted(p.name for p in (files() / "work").iterdir()) == ["a.txt", "dir"]


def test_write_parquet_skip_reports_no_rows(d):
    ok(d.dispatch("storage.create", scope="work"))
    table = pa.table({"a": [1, 2, 3]})
    ok(d.dispatch("storage.write_parquet", table, scope="work", path="t.parquet"))
    got = ok(
        d.dispatch("storage.write_parquet", table, scope="work", path="t.parquet", if_exists="skip")
    )
    assert got["action"] == "skipped" and got["size"] > 0 and "rows" not in got
    made = ok(d.dispatch("storage.write_parquet", table, scope="work", path="u.parquet"))
    assert made["rows"] == 3
