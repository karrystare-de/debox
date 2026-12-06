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
