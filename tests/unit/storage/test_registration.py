"""Storage registers its scopes as artifacts (Task 13)."""

from __future__ import annotations

import pytest

import debox
from debox.contracts import Status
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import debox_home


@pytest.fixture
def s():
    with debox.session() as t:
        t.tenant.create(name="acme")
    with debox.session("acme") as session:
        yield session


def ok(res):
    assert res.status is Status.SUCCESS, res.errors
    return res.report


def art(s, artifact_id):
    return ok(s.dispatch("artifacts.get", id=artifact_id))


def files():
    return debox_home() / "tenants/acme/files"


def test_storage_create_registers(s):
    res = s.dispatch("storage.create", scope="work/q3", purpose="Q3 numbers")
    rep = ok(res)
    aid = rep["artifact_id"]
    assert res.artifacts == (aid,)
    got = art(s, aid)
    assert (got["type"], got["name"], got["module"]) == ("scope", "work/q3", "storage")
    assert got["description"] == "Q3 numbers"
    assert ok(s.dispatch("artifacts.get", type="scope", name="work"))["module"] == "storage"
    lake = ok(s.dispatch("storage.create", scope="sales", kind="lake"))["artifact_id"]
    assert art(s, lake)["type"] == "lake"
    # the run links to the artifact; history keeps its id, nothing else of the report
    shown = ok(s.dispatch("runs.show", run_id=res.run_id))
    assert shown["artifacts"] == [aid] and shown["result"]["summary"]["artifact_id"] == aid
    # rename and move follow; the artifact keeps its id
    ok(s.dispatch("storage.rename", scope="work/q3", new="q4"))
    assert art(s, aid)["name"] == "work/q4"
    ok(s.dispatch("storage.move", scope="work/q4", under="old"))
    assert art(s, aid)["name"] == "old/q4"
    assert ok(s.dispatch("artifacts.get", type="scope", name="old"))["status"] == "active"
    # trash archives, restore reactivates, gc removes
    tid = ok(s.dispatch("storage.trash", scope="old"))["trash_id"]
    assert art(s, aid)["status"] == "archived"
    ok(s.dispatch("storage.restore", trash_id=tid))
    assert art(s, aid)["status"] == "active"
    tid = ok(s.dispatch("storage.trash", scope="old"))["trash_id"]
    ok(s.dispatch("storage.gc", older_than="0m"))
    assert s.dispatch("artifacts.get", id=aid).errors[0].code == "ARTIFACT_NOT_FOUND"
    # module scopes register too, as type `scope`, owned by storage
    nb = ok(s.dispatch("artifacts.find", type="scope", name="notebooks"))["artifacts"]
    assert nb == []
    s.dispatch("notebook.list")  # its init creates the notebooks scope
    (row,) = ok(s.dispatch("artifacts.find", type="scope", name="notebooks"))["artifacts"]
    assert art(s, row["id"])["module"] == "storage"


def test_registration_failure_undoes_scope(s, monkeypatch):
    from debox.artifacts import handlers

    def boom(self, cat, p, r):
        raise DeboxError(ErrorCategory.RESOURCE, "CATALOG_BUSY", "busy", "retry")

    with monkeypatch.context() as m:
        m.setattr(handlers.Register, "run", boom)
        res = s.dispatch("storage.create", scope="work/q3")
    assert res.errors[0].code == "CATALOG_BUSY" and "child run" in res.errors[0].hint
    assert ok(s.dispatch("storage.list"))["scopes"] == []  # rows, parents included
    assert not (files() / "work").exists()
    ok(s.dispatch("storage.create", scope="work/q3"))  # nothing left in the way


def test_sync_failure_warns_and_doctor_repairs(s, monkeypatch):
    from debox.artifacts import handlers

    aid = ok(s.dispatch("storage.create", scope="work"))["artifact_id"]

    def boom(self, cat, p, r):
        raise DeboxError(ErrorCategory.RESOURCE, "CATALOG_BUSY", "busy", "retry")

    with monkeypatch.context() as m:
        m.setattr(handlers.Rename, "run", boom)
        res = s.dispatch("storage.rename", scope="work", new="play")
    assert res.ok and [w.code for w in res.warnings] == ["ARTIFACT_MISSING"]
    assert "debox artifacts doctor --repair" in res.warnings[0].hint
    assert art(s, aid)["name"] == "work"
    doc = s.dispatch("artifacts.doctor")
    assert doc.report["stale_names"] == 1 and doc.warnings
    ok(s.dispatch("artifacts.doctor", repair=True))
    assert art(s, aid)["name"] == "play"


def test_doctor_repairs_missing(s, monkeypatch):
    from debox import modules

    ok(s.dispatch("storage.create", scope="kept"))
    s.close()
    # scopes made without the registry (Phase 2 data, or a failed registration)
    bare = tuple(m for m in modules.MODULES if m.name != "artifacts")
    with monkeypatch.context() as m:
        m.setattr(modules, "MODULES", bare)
        with debox.session("acme") as old:
            ok(old.dispatch("storage.create", scope="legacy/a"))
    with debox.session("acme") as t:
        doc = t.dispatch("artifacts.doctor")
        assert doc.report["missing"] == 2
        assert any(w.code == "ARTIFACT_MISSING" and "--repair" in w.hint for w in doc.warnings)
        assert ok(t.dispatch("artifacts.doctor", repair=True))["registered"] == 2
        assert ok(t.dispatch("artifacts.get", type="scope", name="legacy/a"))["module"] == "storage"
        clean = t.dispatch("artifacts.doctor")
        assert clean.report["missing"] == 0 and not clean.warnings


def _fail_nth(n):
    """A Register.run that fails on its n-th call and works otherwise."""
    from debox.artifacts import handlers

    real, calls = handlers.Register.run, []

    def run(self, cat, p, r):
        calls.append(p.name)
        if len(calls) == n:
            raise DeboxError(ErrorCategory.RESOURCE, "CATALOG_BUSY", "busy", "retry")
        return real(self, cat, p, r)

    return run


def test_second_registration_failing_removes_the_first(s, monkeypatch):
    from debox.artifacts import handlers

    with monkeypatch.context() as m:
        m.setattr(handlers.Register, "run", _fail_nth(2))  # `work` registers, `work/q3` fails
        res = s.dispatch("storage.create", scope="work/q3")
    assert res.errors[0].code == "CATALOG_BUSY"
    assert ok(s.dispatch("artifacts.find", status="all"))["artifacts"] == []
    assert ok(s.dispatch("storage.list"))["scopes"] == []
    ok(s.dispatch("storage.create", scope="work/q3"))


def test_crash_orphan_is_taken_over(s):
    from debox.storage.catalog import StorageCatalog

    old = ok(s.dispatch("storage.create", scope="work"))["artifact_id"]
    with StorageCatalog.for_tenant(s.context) as cat:  # a crash after the artifact's commit
        cat.execute("DELETE FROM scopes WHERE name = 'work'")
    new = ok(s.dispatch("storage.create", scope="work"))["artifact_id"]
    assert new != old and art(s, new)["status"] == "active"
    assert art(s, old)["status"] == "archived"
    # a live scope's artifact is never taken over: rename it away, then clash on purpose
    live = ok(s.dispatch("storage.create", scope="live"))["artifact_id"]
    with StorageCatalog.for_tenant(s.context) as cat:
        cat.execute("UPDATE scopes SET name = 'moved' WHERE name = 'live'")
    e = s.dispatch("storage.create", scope="live")
    assert e.errors[0].code == "ARTIFACT_EXISTS" and live in e.errors[0].hint
    assert art(s, live)["status"] == "active"


def test_restore_as_after_name_reused(s):
    first = ok(s.dispatch("storage.create", scope="a"))["artifact_id"]
    tid = ok(s.dispatch("storage.trash", scope="a"))["trash_id"]
    ok(s.dispatch("storage.create", scope="a"))
    res = s.dispatch("storage.restore", trash_id=tid, as_="b")
    assert res.ok and not res.warnings, res.warnings
    got = art(s, first)
    assert (got["name"], got["status"]) == ("b", "active")
    # an archived artifact of a live scope: doctor reports it, repair reactivates it
    ok(s.dispatch("artifacts.set_status", id=first, status="archived"))
    doc = s.dispatch("artifacts.doctor")
    assert doc.report["inactive"] == 1 and any(w.code == "ARTIFACT_INACTIVE" for w in doc.warnings)
    ok(s.dispatch("artifacts.doctor", repair=True))
    assert art(s, first)["status"] == "active"


def test_mark_syncs_classification_and_purpose(s, monkeypatch):
    from debox.artifacts import handlers

    aid = ok(s.dispatch("storage.create", scope="work"))["artifact_id"]
    ok(s.dispatch("storage.mark", scope="work", classification="confidential", purpose="Q3"))
    got = art(s, aid)
    assert (got["classification"], got["description"]) == ("confidential", "Q3")

    def boom(self, cat, p, r):
        raise DeboxError(ErrorCategory.RESOURCE, "CATALOG_BUSY", "busy", "retry")

    with monkeypatch.context() as m:
        m.setattr(handlers.SetClassification, "run", boom)
        res = s.dispatch("storage.mark", scope="work", classification="public")
    assert [w.code for w in res.warnings] == ["ARTIFACT_MISSING"]
    doc = s.dispatch("artifacts.doctor")
    assert doc.report["stale_names"] == 1
    (row,) = doc.report["scopes"]
    assert (row["problem"], row["name"]) == ("stale", "work")
    ok(s.dispatch("artifacts.doctor", repair=True))
    assert art(s, aid)["classification"] == "public"


def test_module_scope_folder_failure_removes_its_artifact(s, monkeypatch):
    from debox.storage import scopes

    def no_folder(files, path):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(scopes, "_mkdirs", no_folder)
        assert not s.dispatch("notebook.list").ok  # its init could not make the scope
    assert ok(s.dispatch("artifacts.find", status="all"))["artifacts"] == []
    assert ok(s.dispatch("storage.list"))["scopes"] == []


@pytest.fixture
def rs(monkeypatch):
    """A session with a fake `runtimes` module that can child-dispatch storage."""
    from tests.unit.storage.storage_helpers import fake_module

    from debox import modules

    others = tuple(m for m in modules.MODULES if m.name != "runtimes")  # the stand-in's place
    monkeypatch.setattr(modules, "MODULES", (*others, fake_module("runtimes")))
    with debox.session() as t:
        t.tenant.create(name="acme")
    with debox.session("acme") as session:
        yield session


def as_runtimes(s, op, **args):
    return s.dispatch("runtimes.call", op=op, args=args)


def test_gc_and_mark_of_a_runtime_have_no_artifact_warnings(rs):
    ok(as_runtimes(rs, "storage.ensure_module_scope", module="runtimes"))
    made = ok(as_runtimes(rs, "storage.create", scope="runtimes/dev", kind="runtime"))
    assert "artifact_id" not in made
    ok(rs.dispatch("storage.create", scope="work"))
    marked = rs.dispatch("storage.mark", scope="runtimes/dev", purpose="x")
    assert marked.status is Status.FAILED  # the user cannot; runtimes can:
    res = as_runtimes(rs, "storage.mark", scope="runtimes/dev", purpose="x")
    assert res.status is Status.SUCCESS and not res.warnings and "artifact_id" not in res.report
    ok(as_runtimes(rs, "storage.trash", scope="runtimes/dev"))
    ok(rs.dispatch("storage.trash", scope="work"))
    got = rs.dispatch("storage.gc", older_than="0m")
    assert got.status is Status.SUCCESS and not got.warnings, got.warnings
    assert len(got.report["emptied"]) == 2
    assert rs.dispatch("artifacts.find", name="work").report["artifacts"] == []


def test_write_file_history_tells_a_dry_run_from_the_write(s):
    """Run history keeps write_file's `action` and `dry_run`, nothing else of its report."""
    ok(s.dispatch("storage.create", scope="work"))
    dry = s.dispatch("storage.write_file", b"x", scope="work", path="a.txt", dry_run=True)
    real = s.dispatch("storage.write_file", b"x", scope="work", path="a.txt")
    summaries = [
        ok(s.dispatch("runs.show", run_id=r.run_id))["result"]["summary"] for r in (dry, real)
    ]
    assert summaries == [{"action": "would_write", "dry_run": True}, {"action": "written"}]
