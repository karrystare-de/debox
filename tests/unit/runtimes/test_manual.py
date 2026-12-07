"""Runtimes made by hand (Task 14): create, install, uninstall, list and show, through a fake
storage module that records every operation. The runtimes module never touches a folder,
runs uv or starts a process itself: it dispatches storage."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta

import pytest
from tests.unit.runtimes.runtimes_helpers import (  # noqa: F401 (pytest fixtures)
    BUILT_AT,
    Defined,
    checkout_fixture,
    d_fixture,
    err,
    make_d_fixture,
    ok,
    storage_fixture,
)

from debox.contracts import Status
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import debox_home, resolve_tenant
from debox.runtime.planner import debox_version
from debox.runtimes.catalog import RuntimeCatalog
from debox.runtimes.configs import RuntimesConfig

STORE = "runtimes/store"
DEV = "runtimes/dev"


def row(name: str):
    with RuntimeCatalog.for_tenant(resolve_tenant(debox_home(), "acme")) as cat:
        return cat.get(name)


def listed(d) -> dict[str, dict]:
    return {r["name"]: r for r in ok(d.dispatch("runtimes.list"))["runtimes"]}


def failure(code: str, category: ErrorCategory = ErrorCategory.EXTERNAL) -> DeboxError:
    return DeboxError(category, code, f"storage says {code}", f"fix {code}")


# -- the brief's tests ----------------------------------------------------------------------


def test_create_registers_scope_and_artifact(d, storage):
    res = d.dispatch("runtimes.create", name="dev", features=["db[oracle]"])
    got = ok(res)
    assert got["name"] == "dev" and got["scope"] == DEV and got["status"] == "ready"
    assert got["features"] == ["db[oracle]"] and got["packages"] == []
    # the store first, then the runtime's scope, its environment, and what it now holds
    assert storage.ops() == [
        "storage.ensure_module_scope",
        "storage.show",
        "storage.create",
        "storage.create",
        "storage.env_add",
        "storage.env_status",
    ]
    assert [c[2]["scope"] for c in storage.calls if c[0] == "storage.create"] == [STORE, DEV]
    assert storage.scopes == {"runtimes": "module", STORE: "store", DEV: "runtime"}
    assert storage.last("storage.env_add")["features"] == ["db[oracle]"]
    assert {caller for _, caller, _ in storage.calls} == {"runtimes"}
    # its artifact: type runtime, owned by the runtimes module, touched by this run
    art = ok(d.dispatch("artifacts.get", type="runtime", name="dev"))
    assert art["module"] == "runtimes" and art["id"] == got["artifact_id"]
    assert res.artifacts == (got["artifact_id"],)
    # the catalog row
    r = row("dev")
    assert (r.status, r.made_by, r.made_for) == ("ready", "manual", None)
    assert r.scope == DEV and r.features == ("db[oracle]",) and r.packages == ()
    assert r.debox_version == debox_version() and r.built_at == BUILT_AT
    assert r.expires_at is None and r.last_used_at is None and r.last_error_code is None
    assert datetime.fromisoformat(r.created_at).tzinfo is not None

    # a second runtime finds the store: no second store
    ok(d.dispatch("runtimes.create", name="erp"))
    creates = [c[2] for c in storage.calls if c[0] == "storage.create"]
    assert [(c["scope"], c["kind"]) for c in creates] == [
        (STORE, "store"),
        (DEV, "runtime"),
        ("runtimes/erp", "runtime"),
    ]
    assert storage.last("storage.env_add")["features"] == []  # debox only

    # the same name again: refused before storage is asked anything
    calls = len(storage.calls)
    e = err(d.dispatch("runtimes.create", name="dev"), "RUNTIME_EXISTS")
    assert "debox runtimes install dev" in e.hint
    assert len(storage.calls) == calls


def test_install_feature_marks_runnable(d, storage):
    ok(d.dispatch("runtimes.create", name="dev"))
    got = ok(d.dispatch("runtimes.install", name="dev", features="db[oracle]"))
    assert storage.last("storage.env_add") == {
        "scope": DEV,
        "features": ["db[oracle]"],
        "packages": [],
        "expires_after_days": None,
    }
    assert got["features"] == ["db[oracle]"] and got["added"] == ["db[oracle]"]
    assert row("dev").features == ("db[oracle]",) and row("dev").status == "ready"
    # several at once, as the CLI passes them (a JSON list), normalized
    ok(d.dispatch("runtimes.install", name="dev", features='["DATASET", "db[postgres,run]"]'))
    assert storage.last("storage.env_add")["features"] == ["dataset", "db[postgres]"]
    assert listed(d)["dev"]["features"] == "dataset, db[oracle], db[postgres]"
    # an internal plugin (echo, for tests) installs too: it is only left out of the catalog
    ok(d.dispatch("runtimes.install", name="dev", features=("echo",)))
    assert "echo" in row("dev").features


def test_install_kit_maps_to_toolkit_feature(d, storage):
    ok(d.dispatch("runtimes.create", name="dev"))
    got = ok(d.dispatch("runtimes.install", name="dev", kit="fixedwidth"))
    assert storage.last("storage.env_add")["features"] == ["toolkit[fixedwidth]"]
    assert got["features"] == ["toolkit[fixedwidth]"]
    assert row("dev").features == ("toolkit[fixedwidth]",)
    ok(d.dispatch("runtimes.install", name="dev", kit=["activemq", "csvdoctor"]))
    assert storage.last("storage.env_add")["features"] == [
        "toolkit[activemq]",
        "toolkit[csvdoctor]",
    ]
    # a kit named as a feature is the same thing
    ok(d.dispatch("runtimes.install", name="dev", features="toolkit[csvdoctor]"))
    assert storage.last("storage.env_add")["features"] == ["toolkit[csvdoctor]"]
    e = err(d.dispatch("runtimes.install", name="dev", kit="fixedwidht"), "FEATURE_UNKNOWN")
    assert "fixedwidth" in e.hint and "debox runtimes plugins --kind kit" in e.hint


def test_install_package_marks_nothing_and_not_pinned(d, storage):
    ok(d.dispatch("runtimes.create", name="dev", features="db"))
    got = ok(d.dispatch("runtimes.install", name="dev", package=["requests>=2", "pyarrow>=20"]))
    assert storage.last("storage.env_add")["features"] == []
    assert storage.last("storage.env_add")["packages"] == ["requests>=2", "pyarrow>=20"]
    assert got["packages"] == ["pyarrow>=20", "requests>=2"]
    r = row("dev")
    assert r.features == ("db",)  # a plain library marks nothing as runnable
    assert r.packages == ("pyarrow>=20", "requests>=2")
    shown = ok(d.dispatch("runtimes.show", name="dev"))
    assert shown["packages"] == [
        {"package": "pyarrow>=20", "lock": "pinned"},  # the workspace lock pins pyarrow
        {"package": "requests>=2", "lock": "not pinned"},
    ]
    assert storage.ops()[-1] == "storage.env_status"
    assert {"name": "requests", "version": "1.0"} in shown["installed"]
    assert shown["features"] == ["db"] and shown["status"] == "ready"


def test_unknown_feature_hint(d, storage):
    e = err(d.dispatch("runtimes.create", name="dev", features="db[oracel]"), "FEATURE_UNKNOWN")
    assert "db[oracle]" in e.hint and "db[postgres]" in e.hint
    assert storage.calls == [] and row("dev") is None  # nothing made
    e = err(d.dispatch("runtimes.create", name="dev", features="datset"), "FEATURE_UNKNOWN")
    assert "Did you mean dataset?" in e.hint and "debox runtimes plugins" in e.hint
    # a kit given as a feature: the hint says how to name it
    e = err(d.dispatch("runtimes.create", name="dev", features="fixedwidth"), "FEATURE_UNKNOWN")
    assert "--kit fixedwidth" in e.hint
    ok(d.dispatch("runtimes.create", name="dev"))
    calls = len(storage.calls)
    e = err(d.dispatch("runtimes.install", name="dev", features="nope"), "FEATURE_UNKNOWN")
    assert "debox runtimes plugins" in e.hint
    e = err(d.dispatch("runtimes.install", name="dev", kit=["csvdoctr"]), "FEATURE_UNKNOWN")
    assert "csvdoctor" in e.hint
    err(d.dispatch("runtimes.install", name="dev", features="db oracle"), "INVALID_PARAMS")
    err(d.dispatch("runtimes.install", name="dev", features='["db",'), "INVALID_PARAMS")
    assert len(storage.calls) == calls and row("dev").status == "ready"
    # an unknown runtime: the close name, and how to make one
    e = err(d.dispatch("runtimes.install", name="deb", features="db"), "RUNTIME_NOT_FOUND")
    assert "Did you mean dev?" in e.hint and "debox runtimes create deb" in e.hint


def test_all_changes_go_through_storage(d, storage, monkeypatch):
    def no_process(*args, **kwargs):
        raise AssertionError("the runtimes module started a process")

    monkeypatch.setattr(subprocess, "Popen", no_process)
    monkeypatch.setattr(subprocess, "run", no_process)
    ok(d.dispatch("runtimes.plugins"))
    ok(d.dispatch("runtimes.create", name="dev", features="db[oracle]", expires_after=5))
    ok(d.dispatch("runtimes.install", name="dev", features="dataset", kit="csvdoctor"))
    ok(d.dispatch("runtimes.install", name="dev", package="requests"))
    ok(d.dispatch("runtimes.uninstall", name="dev", features="db[oracle]", package="requests"))
    ok(d.dispatch("runtimes.uninstall", name="dev", kit="csvdoctor"))
    ok(d.dispatch("runtimes.list"))
    ok(d.dispatch("runtimes.show", name="dev"))
    assert storage.ops() == [
        "storage.ensure_module_scope",
        "storage.show",
        "storage.create",
        "storage.create",
        "storage.env_add",
        "storage.env_status",
        "storage.env_add",
        "storage.env_status",
        "storage.env_add",
        "storage.env_status",
        "storage.env_remove",
        "storage.env_status",
        "storage.env_remove",
        "storage.env_status",
        "storage.env_status",  # show
    ]
    assert {caller for _, caller, _ in storage.calls} == {"runtimes"}
    removed = [c[2] for c in storage.calls if c[0] == "storage.env_remove"]
    assert removed[0] == {"scope": DEV, "features": ["db[oracle]"], "packages": ["requests"]}
    assert removed[1] == {"scope": DEV, "features": ["toolkit[csvdoctor]"], "packages": []}
    assert row("dev").features == ("dataset",) and row("dev").packages == ()
    # the module made no folder of its own: only its catalog exists in the tenant
    tenant = debox_home() / "tenants" / "acme"
    assert not any((tenant / "files").rglob("*"))
    assert sorted(p.name for p in (tenant / "catalogs").glob("*.sqlite")) == [
        "artifacts.sqlite",
        "runtimes.sqlite",
    ]


# -- what the rulings add -----------------------------------------------------------------


def test_create_makes_the_store_only_when_it_is_missing(d, storage):
    storage.scopes[STORE] = "store"  # made by an earlier runtime
    ok(d.dispatch("runtimes.create", name="dev"))
    creates = [c[2]["scope"] for c in storage.calls if c[0] == "storage.create"]
    assert creates == [DEV]
    # a store that can't be looked at stops the create before the runtime is made
    storage.fail["storage.show"] = failure("CATALOG_BUSY", ErrorCategory.RESOURCE)
    err(d.dispatch("runtimes.create", name="erp"), "CATALOG_BUSY")
    assert "runtimes/erp" not in storage.scopes and row("erp") is None


def test_failed_env_op_marks_the_runtime_broken(make_d, storage):
    d = make_d()
    storage.fail["storage.env_add"] = failure("UV_FAILED")
    e = err(d.dispatch("runtimes.create", name="dev", features="db[oracle]"), "UV_FAILED")
    assert "fix UV_FAILED" in e.hint  # storage's own fix first
    assert "kept" in e.hint and "debox runtimes install dev db[oracle]" in e.hint
    r = row("dev")
    assert (r.status, r.last_error_code) == ("broken", "UV_FAILED")
    assert ok(d.dispatch("artifacts.get", type="runtime", name="dev"))["module"] == "runtimes"
    assert listed(d)["dev"]["last_error_code"] == "UV_FAILED"
    # once the cause is gone, installing again finishes it
    del storage.fail["storage.env_add"]
    ok(d.dispatch("runtimes.install", name="dev", features="db[oracle]"))
    r = row("dev")
    assert (r.status, r.last_error_code, r.features) == ("ready", None, ("db[oracle]",))

    # a request storage refused before it changed anything leaves a ready runtime ready
    storage.fail["storage.env_add"] = failure("ENV_CONFLICT", ErrorCategory.CONFLICT)
    err(d.dispatch("runtimes.install", name="dev", features="db[postgres]"), "ENV_CONFLICT")
    r = row("dev")
    assert (r.status, r.last_error_code) == ("ready", "ENV_CONFLICT")
    # anything else may have left it half-changed: broken
    storage.fail["storage.env_add"] = failure("PATH_TOO_LONG", ErrorCategory.RESOURCE)
    err(d.dispatch("runtimes.install", name="dev", features="db[postgres]"), "PATH_TOO_LONG")
    assert (row("dev").status, row("dev").last_error_code) == ("broken", "PATH_TOO_LONG")


def test_status_is_building_while_storage_works(d, storage):
    seen = []

    def watch(op):
        def hook():
            seen.append((op, row("dev").status if row("dev") else None))

        return hook

    storage.hooks["storage.env_add"] = watch("storage.env_add")
    storage.hooks["storage.env_remove"] = watch("storage.env_remove")
    ok(d.dispatch("runtimes.create", name="dev", features="db"))
    ok(d.dispatch("runtimes.uninstall", name="dev", features="db"))
    assert seen == [("storage.env_add", "building"), ("storage.env_remove", "building")]
    assert row("dev").status == "ready"


def test_expiry_from_create_or_the_config(make_d, storage):
    d = make_d(runtimes=RuntimesConfig(expire_after_days=30))
    ok(d.dispatch("runtimes.create", name="dev"))
    assert storage.last("storage.env_add")["expires_after_days"] == 30
    built = datetime.fromisoformat(BUILT_AT)
    assert row("dev").expires_at == (built + timedelta(days=30)).isoformat()
    got = ok(d.dispatch("runtimes.create", name="tmp", expires_after=7))
    assert storage.last("storage.env_add")["expires_after_days"] == 7
    assert got["expires_at"] == (built + timedelta(days=7)).isoformat()
    calls = len(storage.calls)
    e = err(d.dispatch("runtimes.create", name="bad", expires_after=0), "INVALID_PARAMS")
    assert "1 or more" in e.hint and len(storage.calls) == calls


def test_create_takes_over_an_orphaned_artifact(d, storage):
    """A runtime artifact left behind (a crash between steps) does not block the name."""
    left = d._child("runtimes", "artifacts.register", None, {"type": "runtime", "name": "dev"})
    assert left.status is Status.SUCCESS, left.errors
    got = ok(d.dispatch("runtimes.create", name="dev"))
    assert got["artifact_id"] != left.report["id"]
    old = ok(d.dispatch("artifacts.get", id=left.report["id"]))
    assert old["status"] == "archived"


def test_create_takes_over_a_runtime_scope_left_without_a_row(d, storage):
    """A create stopped between storage.create and its catalog row leaves runtimes/dev in
    storage: creating dev again finishes the job instead of failing with SCOPE_EXISTS."""
    storage.scopes.update({"runtimes": "module", STORE: "store", DEV: "runtime"})
    storage.defs[DEV] = Defined(features=["db"])
    res = d.dispatch("runtimes.create", name="dev", features="dataset")
    got = ok(res)
    assert [w.code for w in res.warnings] == ["RUNTIME_ADOPTED"] and res.warnings[0].hint
    assert got["features"] == ["dataset", "db"]  # what runtime.toml holds, read back
    creates = [c[2]["scope"] for c in storage.calls if c[0] == "storage.create"]
    assert creates == [DEV]  # tried, refused with SCOPE_EXISTS, then adopted
    assert row("dev").status == "ready"
    # a scope of another kind with that name is not taken over
    storage.scopes["runtimes/erp"] = "folder"
    err(d.dispatch("runtimes.create", name="erp"), "SCOPE_EXISTS")
    assert row("erp") is None


def test_uninstall_and_show_refuse_what_is_not_there(d, storage):
    e = err(d.dispatch("runtimes.show", name="dev"), "RUNTIME_NOT_FOUND")
    assert "debox runtimes list" in e.hint
    ok(d.dispatch("runtimes.create", name="dev", features="db"))
    e = err(d.dispatch("runtimes.uninstall", name="dev"), "INVALID_PARAMS")
    assert "debox runtimes uninstall dev" in e.hint
    err(d.dispatch("runtimes.uninstall", name="dev", features="dataset"), "NOT_IN_RUNTIME")
    assert row("dev").status == "ready" and row("dev").last_error_code == "NOT_IN_RUNTIME"


def test_show_says_what_storage_could_not(d, storage):
    ok(d.dispatch("runtimes.create", name="dev", features="db"))
    storage.fail["storage.env_status"] = failure("BAD_RUNTIME_TOML", ErrorCategory.INVALID_INPUT)
    res = d.dispatch("runtimes.show", name="dev")
    assert res.status is Status.PARTIAL
    assert res.report["name"] == "dev" and res.report["features"] == ["db"]
    assert [w.code for w in res.warnings] == ["BAD_RUNTIME_TOML"] and res.warnings[0].hint


def test_list_is_a_table_of_every_runtime(d, storage):
    assert ok(d.dispatch("runtimes.list")) == {"runtimes": []}
    ok(d.dispatch("runtimes.create", name="erp", features="db[oracle]"))
    ok(d.dispatch("runtimes.create", name="dev"))
    rows = ok(d.dispatch("runtimes.list"))["runtimes"]
    assert [r["name"] for r in rows] == ["dev", "erp"]
    assert rows[1]["features"] == "db[oracle]" and rows[1]["status"] == "ready"
    assert json.dumps(rows)  # plain values only


@pytest.mark.parametrize(
    ("op", "args"),
    [
        ("runtimes.create", {"name": "x", "features": 3}),
        ("runtimes.install", {"name": "dev", "kit": [1]}),
        ("runtimes.install", {"name": "dev", "unknown": 1}),
    ],
)
def test_params_are_typed(d, op, args):
    err(d.dispatch(op, **args), "INVALID_PARAMS")
