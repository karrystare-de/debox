"""Runtimes made by hand (Task 14): create, install, uninstall, list and show, through a fake
storage module that records every operation. The runtimes module never touches a folder,
runs uv or starts a process itself: it dispatches storage."""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from tests.unit.runtimes.runtimes_helpers import (  # noqa: F401 (pytest fixtures)
    BUILT_AT,
    Defined,
    checkout_fixture,
    d_fixture,
    err,
    fake_storage,
    make_d_fixture,
    ok,
    storage_fixture,
)
from tests.unit.storage.storage_helpers import as_, fake_module

import debox.runtimes as runtimes_package
from debox.artifacts import MODULE as ARTIFACTS
from debox.contracts import Status
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import debox_home, resolve_tenant
from debox.dispatch import Dispatcher, NullRunStore
from debox.dispatch.planner import debox_version
from debox.runs import MODULE as RUNS
from debox.runs.catalog import RunHistory
from debox.runtimes import MODULE as RUNTIMES
from debox.runtimes import common as runtimes_common
from debox.runtimes import handlers as runtimes_handlers
from debox.runtimes.catalog import RuntimeCatalog
from debox.runtimes.configs import RuntimesConfig
from debox.session import Session
from debox.storage import MODULE as STORAGE
from debox.tenants import service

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
    got = ok(d.dispatch("runtimes.install", name="dev", features=["db[oracle]"]))
    assert storage.last("storage.env_add") == {
        "scope": DEV,
        "features": ["db[oracle]"],
        "packages": [],
        "expires_after_days": None,
    }
    assert got["features"] == ["db[oracle]"] and got["added"] == ["db[oracle]"]
    assert row("dev").features == ("db[oracle]",) and row("dev").status == "ready"
    # several at once, as the CLI passes them (a JSON list), normalized
    ok(d.dispatch("runtimes.install", name="dev", features=["DATASET", "db[postgres,run]"]))
    assert storage.last("storage.env_add")["features"] == ["dataset", "db[postgres]"]
    assert listed(d)["dev"]["features"] == "dataset, db[oracle], db[postgres]"
    # an internal plugin (echo, for tests) installs too: it is only left out of the catalog
    ok(d.dispatch("runtimes.install", name="dev", features=("echo",)))
    assert "echo" in row("dev").features


def test_install_kit_maps_to_toolkit_feature(d, storage):
    ok(d.dispatch("runtimes.create", name="dev"))
    got = ok(d.dispatch("runtimes.install", name="dev", kit=["fixedwidth"]))
    assert storage.last("storage.env_add")["features"] == ["toolkit[fixedwidth]"]
    assert got["features"] == ["toolkit[fixedwidth]"]
    assert row("dev").features == ("toolkit[fixedwidth]",)
    ok(d.dispatch("runtimes.install", name="dev", kit=["activemq", "csvdoctor"]))
    assert storage.last("storage.env_add")["features"] == [
        "toolkit[activemq]",
        "toolkit[csvdoctor]",
    ]
    # a kit named as a feature is the same thing
    ok(d.dispatch("runtimes.install", name="dev", features=["toolkit[csvdoctor]"]))
    assert storage.last("storage.env_add")["features"] == ["toolkit[csvdoctor]"]
    e = err(d.dispatch("runtimes.install", name="dev", kit=["fixedwidht"]), "FEATURE_UNKNOWN")
    assert "fixedwidth" in e.hint and "debox runtimes plugins --kind kit" in e.hint


def test_install_package_marks_nothing_and_not_pinned(d, storage):
    ok(d.dispatch("runtimes.create", name="dev", features=["db"]))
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
    e = err(d.dispatch("runtimes.create", name="dev", features=["db[oracel]"]), "FEATURE_UNKNOWN")
    assert "db[oracle]" in e.hint and "db[postgres]" in e.hint
    assert storage.calls == [] and row("dev") is None  # nothing made
    e = err(d.dispatch("runtimes.create", name="dev", features=["datset"]), "FEATURE_UNKNOWN")
    assert "Did you mean dataset?" in e.hint and "debox runtimes plugins" in e.hint
    # a kit given as a feature: the hint says how to name it
    e = err(d.dispatch("runtimes.create", name="dev", features=["fixedwidth"]), "FEATURE_UNKNOWN")
    assert "--kit fixedwidth" in e.hint
    ok(d.dispatch("runtimes.create", name="dev"))
    calls = len(storage.calls)
    e = err(d.dispatch("runtimes.install", name="dev", features=["nope"]), "FEATURE_UNKNOWN")
    assert "debox runtimes plugins" in e.hint
    e = err(d.dispatch("runtimes.install", name="dev", kit=["csvdoctr"]), "FEATURE_UNKNOWN")
    assert "csvdoctor" in e.hint
    err(d.dispatch("runtimes.install", name="dev", features=["db oracle"]), "INVALID_PARAMS")
    # outside the CLI a list param takes a list: one plain string is refused, not split
    err(d.dispatch("runtimes.install", name="dev", features="db"), "INVALID_PARAMS")
    assert len(storage.calls) == calls and row("dev").status == "ready"
    # an unknown runtime: the close name, and how to make one
    e = err(d.dispatch("runtimes.install", name="deb", features=["db"]), "RUNTIME_NOT_FOUND")
    assert "Did you mean dev?" in e.hint and "debox runtimes create deb" in e.hint


def files_of(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_all_changes_go_through_storage(d, storage, checkout, monkeypatch):
    def no_process(*args, **kwargs):
        raise AssertionError("the runtimes module started a process")

    monkeypatch.setattr(subprocess, "Popen", no_process)
    monkeypatch.setattr(subprocess, "run", no_process)
    monkeypatch.setattr(os, "system", no_process)
    if hasattr(os, "startfile"):  # Windows only
        monkeypatch.setattr(os, "startfile", no_process)
    home_before, checkout_before = files_of(debox_home()), files_of(checkout)
    ok(d.dispatch("runtimes.plugins"))
    ok(d.dispatch("runtimes.create", name="dev", features=["db[oracle]"], expires_after=5))
    ok(d.dispatch("runtimes.install", name="dev", features=["dataset"], kit=["csvdoctor"]))
    ok(d.dispatch("runtimes.install", name="dev", package=["requests"]))
    ok(d.dispatch("runtimes.uninstall", name="dev", features=["db[oracle]"], package=["requests"]))
    ok(d.dispatch("runtimes.uninstall", name="dev", kit=["csvdoctor"]))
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
        "storage.show",  # list: the runtime's size
        "storage.env_status",  # show
    ]
    assert {caller for _, caller, _ in storage.calls} == {"runtimes"}
    removed = [c[2] for c in storage.calls if c[0] == "storage.env_remove"]
    assert removed[0] == {"scope": DEV, "features": ["db[oracle]"], "packages": ["requests"]}
    assert removed[1] == {"scope": DEV, "features": ["toolkit[csvdoctor]"], "packages": []}
    assert row("dev").features == ("dataset",) and row("dev").packages == ()
    # outside the catalogs (its own and the artifact registry) and its lock folder, nothing
    # in DEBOX_HOME and nothing in the checkout changed: every change is the fake storage's,
    # recorded above
    home_after = files_of(debox_home())
    changed = {
        k for k in home_before.keys() | home_after.keys() if home_before.get(k) != home_after.get(k)
    }
    catalogs, lock_folder = "tenants/acme/catalogs/", "tenants/acme/temp/runtimes/"
    own = (catalogs + "runtimes.sqlite", catalogs + "artifacts.sqlite", lock_folder)
    own += (catalogs + "runs.sqlite",)  # made by show's read of its recent runs
    assert changed and all(k.startswith(own) for k in changed), sorted(changed)
    locks = sorted(k for k in changed if k.startswith(lock_folder))
    assert locks == [lock_folder + "dev/change.lock"]  # empty, and no use lock is left
    assert files_of(checkout) == checkout_before


def process_calls(source: str) -> list[str]:
    """What in `source` could start a process or copy files: an import of subprocess or
    shutil, or os.system / os.startfile / os.popen / os.exec* / os.spawn*."""
    found = []
    for node in ast.walk(ast.parse(source)):
        names = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or "", *(f"{node.module}.{a.name}" for a in node.names)]
        elif isinstance(node, ast.Attribute) and getattr(node.value, "id", None) == "os":
            names = [f"os.{node.attr}"]
        found += [
            n
            for n in names
            if n.split(".")[0] in ("subprocess", "shutil")
            or n in ("os.system", "os.startfile", "os.popen")
            or n.startswith(("os.exec", "os.spawn"))
        ]
    return found


def test_the_runtimes_module_has_no_way_to_start_a_process():
    assert process_calls("import subprocess\nfrom os import system\nos.spawnl(1)") == [
        "subprocess",
        "os.system",
        "os.spawnl",
    ]
    folder = Path(runtimes_package.__file__).parent
    for path in sorted(folder.rglob("*.py")):
        assert process_calls(path.read_text(encoding="utf-8")) == [], path.name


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
    e = err(d.dispatch("runtimes.create", name="dev", features=["db[oracle]"]), "UV_FAILED")
    assert "fix UV_FAILED" in e.hint  # storage's own fix first
    assert "kept" in e.hint and 'debox runtimes install dev "db[oracle]"' in e.hint
    r = row("dev")
    assert (r.status, r.last_error_code) == ("broken", "UV_FAILED")
    assert ok(d.dispatch("artifacts.get", type="runtime", name="dev"))["module"] == "runtimes"
    assert listed(d)["dev"]["last_error_code"] == "UV_FAILED"
    assert "expiry" not in e.hint  # none was asked for
    # several features, as the CLI takes them (words), and an expiry it could not set
    e = err(
        d.dispatch(
            "runtimes.create", name="erp", features=["db[oracle]", "dataset"], expires_after=5
        ),
        "UV_FAILED",
    )
    assert 'debox runtimes install erp "db[oracle]" dataset' in e.hint and '["' not in e.hint
    assert "expiry (5 days) was not set" in e.hint
    # once the cause is gone, installing again finishes it
    del storage.fail["storage.env_add"]
    ok(d.dispatch("runtimes.install", name="dev", features=["db[oracle]"]))
    r = row("dev")
    assert (r.status, r.last_error_code, r.features) == ("ready", None, ("db[oracle]",))

    # a request storage refused before it changed anything leaves a ready runtime ready
    storage.fail["storage.env_add"] = failure("ENV_CONFLICT", ErrorCategory.CONFLICT)
    err(d.dispatch("runtimes.install", name="dev", features=["db[postgres]"]), "ENV_CONFLICT")
    r = row("dev")
    assert (r.status, r.last_error_code) == ("ready", "ENV_CONFLICT")
    # anything else may have left it half-changed: broken
    storage.fail["storage.env_add"] = failure("PATH_TOO_LONG", ErrorCategory.RESOURCE)
    err(d.dispatch("runtimes.install", name="dev", features=["db[postgres]"]), "PATH_TOO_LONG")
    assert (row("dev").status, row("dev").last_error_code) == ("broken", "PATH_TOO_LONG")


def test_an_interrupted_change_never_leaves_a_runtime_building(d, storage, monkeypatch):
    ok(d.dispatch("runtimes.create", name="dev"))

    def stop(*_args):
        raise KeyboardInterrupt

    storage.hooks["storage.env_add"] = stop
    with pytest.raises(KeyboardInterrupt):
        d.dispatch("runtimes.install", name="dev", package=["requests"])
    assert (row("dev").status, row("dev").last_error_code) == ("broken", "INTERRUPTED")
    # a create stopped after its row was written, before env_add
    monkeypatch.setattr(runtimes_handlers.Create, "register", stop)
    with pytest.raises(KeyboardInterrupt):
        d.dispatch("runtimes.create", name="erp")
    assert (row("erp").status, row("erp").last_error_code) == ("broken", "INTERRUPTED")


def test_a_bug_in_storage_marks_the_runtime_broken(d, storage):
    ok(d.dispatch("runtimes.create", name="dev"))

    def bug():
        raise RuntimeError("boom")

    storage.hooks["storage.env_add"] = bug
    err(d.dispatch("runtimes.install", name="dev", package=["requests"]), "UNEXPECTED_ERROR")
    assert (row("dev").status, row("dev").last_error_code) == ("broken", "UNEXPECTED_ERROR")


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (DeboxError(ErrorCategory.EXTERNAL, "UV_FAILED", "m", "h"), "UV_FAILED"),
        (RuntimeError("boom"), "UNEXPECTED_ERROR"),  # the code its run records
        (KeyboardInterrupt(), "INTERRUPTED"),
        (SystemExit(1), "INTERRUPTED"),
    ],
)
def test_the_code_a_failed_change_records(exc, code):
    assert runtimes_common.failure_code(exc) == code


def test_a_change_storage_made_but_could_not_read_back_is_not_broken(d, storage):
    ok(d.dispatch("runtimes.create", name="dev", features=["db"]))
    storage.fail["storage.env_status"] = failure("BAD_RUNTIME_TOML", ErrorCategory.INVALID_INPUT)
    res = d.dispatch("runtimes.install", name="dev", package=["requests"])
    got = ok(res)  # the install itself worked
    assert [w.code for w in res.warnings] == ["RUNTIME_UNREAD"]
    assert "BAD_RUNTIME_TOML" in res.warnings[0].message
    assert res.warnings[0].hint.startswith("fix BAD_RUNTIME_TOML")  # storage's own fix
    r = row("dev")
    assert (r.status, r.last_error_code) == ("ready", None)
    assert r.features == ("db",) and r.packages == ("requests",)  # env_add's own report
    assert r.built_at == BUILT_AT and got["packages"] == ["requests"]


def test_a_change_registers_a_missing_runtime_artifact(d, storage):
    """A create whose artifact could not be registered is repaired by the next change."""
    d.register(dataclasses.replace(fake_module("other"), artifact_types=("runtime",)))
    ok(d.dispatch("other.call", op="artifacts.register", args={"type": "runtime", "name": "dev"}))
    e = err(d.dispatch("runtimes.create", name="dev"), "ARTIFACT_EXISTS")
    assert "kept" in e.hint and row("dev").status == "broken"
    theirs = ok(d.dispatch("artifacts.get", type="runtime", name="dev"))
    ok(d.dispatch("artifacts.set_status", id=theirs["id"], status="archived"))
    res = d.dispatch("runtimes.install", name="dev")
    got = ok(res)
    mine = ok(d.dispatch("artifacts.get", type="runtime", name="dev"))
    assert (mine["module"], mine["status"]) == ("runtimes", "active") and mine["id"] != theirs["id"]
    assert got["artifact_id"] == mine["id"] and res.artifacts == (mine["id"],)
    assert row("dev").status == "ready"
    # the next change finds it: no second artifact
    ok(d.dispatch("runtimes.install", name="dev", package=["requests"]))
    found = ok(d.dispatch("artifacts.find", type="runtime", status="all"))["artifacts"]
    assert sorted(a["id"] for a in found) == sorted([theirs["id"], mine["id"]])


def test_a_store_made_meanwhile_by_another_process_is_fine(d, storage):
    def race():  # made between this create's storage.show and its storage.create
        storage.scopes.setdefault(STORE, "store")

    storage.hooks["storage.create"] = race
    ok(d.dispatch("runtimes.create", name="dev"))
    assert row("dev").status == "ready"
    assert [c[2]["scope"] for c in storage.calls if c[0] == "storage.create"] == [STORE, DEV]


@pytest.mark.parametrize(
    ("name", "why"),
    [
        ("Dev", "try 'dev'"),
        ("Store", "store"),
        ("store", "store"),
        ("con", "Windows"),
        ("con.txt", "Windows"),
        ("a/b", "NAME"),
        ("", "NAME"),
        ("-x", "NAME"),
        ("a b", "try 'a-b'"),
    ],
)
def test_create_refuses_a_bad_name_before_anything_is_made(d, storage, name, why):
    e = err(d.dispatch("runtimes.create", name=name), "INVALID_NAME")
    assert why in e.hint and "debox runtimes create" in e.hint
    assert storage.calls == [] and row(name) is None


def test_status_is_building_while_storage_works(d, storage):
    seen = []

    def watch(op):
        def hook():
            seen.append((op, row("dev").status if row("dev") else None))

        return hook

    storage.hooks["storage.env_add"] = watch("storage.env_add")
    storage.hooks["storage.env_remove"] = watch("storage.env_remove")
    ok(d.dispatch("runtimes.create", name="dev", features=["db"]))
    ok(d.dispatch("runtimes.uninstall", name="dev", features=["db"]))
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
    e = err(d.dispatch("runtimes.create", name="bad", expires_after=-1), "INVALID_PARAMS")
    assert "1 or more" in e.hint and "or 0" in e.hint and len(storage.calls) == calls
    # 0: it never expires, whatever the config says
    got = ok(d.dispatch("runtimes.create", name="kept", expires_after=0))
    assert storage.last("storage.env_add")["expires_after_days"] == 0
    assert got["expires_at"] is None
    # the config's 0 means the same as the CLI's: no expiry
    d = make_d(runtimes=RuntimesConfig(expire_after_days=0))
    got = ok(d.dispatch("runtimes.create", name="never"))
    assert storage.last("storage.env_add")["expires_after_days"] is None
    assert got["expires_at"] is None
    with pytest.raises(DeboxError) as caught:  # refused when the config is made, not at use
        RuntimesConfig(expire_after_days=-2)
    assert caught.value.code == "INVALID_CONFIG"


def test_create_takes_over_what_a_lost_row_left(d, storage):
    """A runtime whose catalog row is gone leaves its artifact and its scope behind:
    creating that name again takes both over, each with a warning."""
    first = ok(d.dispatch("runtimes.create", name="dev"))
    with RuntimeCatalog.for_tenant(resolve_tenant(debox_home(), "acme")) as cat:
        cat.execute("DELETE FROM runtimes WHERE name = ?", ("dev",))
    res = d.dispatch("runtimes.create", name="dev")
    got = ok(res)
    assert sorted(w.code for w in res.warnings) == ["ARTIFACT_REPLACED", "RUNTIME_ADOPTED"]
    assert got["artifact_id"] != first["artifact_id"]
    assert ok(d.dispatch("artifacts.get", id=first["artifact_id"]))["status"] == "archived"


def test_create_takes_over_a_runtime_scope_left_without_a_row(d, storage):
    """A create stopped between storage.create and its catalog row leaves runtimes/dev in
    storage: creating dev again finishes the job instead of failing with SCOPE_EXISTS."""
    storage.scopes.update({"runtimes": "module", STORE: "store", DEV: "runtime"})
    storage.defs[DEV] = Defined(features=["db"])
    res = d.dispatch("runtimes.create", name="dev", features=["dataset"])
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
    ok(d.dispatch("runtimes.create", name="dev", features=["db"]))
    e = err(d.dispatch("runtimes.uninstall", name="dev"), "INVALID_PARAMS")
    assert "debox runtimes uninstall dev" in e.hint
    err(d.dispatch("runtimes.uninstall", name="dev", features=["dataset"]), "NOT_IN_RUNTIME")
    assert row("dev").status == "ready" and row("dev").last_error_code == "NOT_IN_RUNTIME"


def test_show_says_what_storage_could_not(d, storage):
    ok(d.dispatch("runtimes.create", name="dev", features=["db"]))
    storage.fail["storage.env_status"] = failure("BAD_RUNTIME_TOML", ErrorCategory.INVALID_INPUT)
    res = d.dispatch("runtimes.show", name="dev")
    assert res.status is Status.PARTIAL
    assert res.report["name"] == "dev" and res.report["features"] == ["db"]
    assert [w.code for w in res.warnings] == ["BAD_RUNTIME_TOML"] and res.warnings[0].hint


def test_list_is_a_table_of_every_runtime(d, storage):
    assert ok(d.dispatch("runtimes.list")) == {"runtimes": []}
    ok(d.dispatch("runtimes.create", name="erp", features=["db[oracle]"]))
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


def test_show_at_last_is_the_runtime_last_made_or_changed(storage, checkout):
    service.create(debox_home(), "acme")
    specs = (fake_storage(storage), RUNS, ARTIFACTS, RUNTIMES)
    with Session(resolve_tenant(debox_home(), "acme"), sweep=False, _modules=specs) as s:
        ok(s.dispatch("runtimes.create", name="dev"))
        ok(s.dispatch("runtimes.create", name="erp"))
        assert ok(s.dispatch("runtimes.show", name="@last"))["name"] == "erp"
        ok(s.dispatch("runtimes.install", name="dev", package=["requests"]))
        assert ok(s.dispatch("runtimes.show", name="@last"))["name"] == "dev"


def test_the_fake_env_status_answers_like_the_real_one(storage):
    """The fake storage's env_status report has the real one's keys and value types, so a
    change to storage's report breaks this test, not only the runtimes module in use."""
    service.create(debox_home(), "acme")
    reports = []
    for spec in (STORAGE, fake_storage(storage)):
        with Dispatcher(resolve_tenant(debox_home(), "acme"), {}, NullRunStore()) as disp:
            disp.register(spec)
            disp.register(fake_module("runtimes"))
            ok(as_(disp, "runtimes", "storage.ensure_module_scope", module="runtimes"))
            ok(as_(disp, "runtimes", "storage.create", scope=DEV, kind="runtime"))
            reports.append(ok(as_(disp, "runtimes", "storage.env_status", scope=DEV)))
    real, fake = reports
    assert set(fake) == set(real)
    assert {k: type(v) for k, v in fake.items()} == {k: type(v) for k, v in real.items()}


@pytest.mark.parametrize("op", ["runtimes.install", "runtimes.uninstall", "runtimes.fetch"])
@pytest.mark.parametrize(
    "spec, says",
    [
        ("git+https://u:SECRET-MARKER-9@host/r", "is a URL, a path, an option"),
        ("--index-url=https://u:SECRET-MARKER-9@host/simple", "is a URL, a path, an option"),
        ("debox-SECRET-MARKER-9", "is part of debox"),
    ],
)
def test_a_refused_package_spec_leaves_no_trace(make_d, storage, op, spec, says):
    make_d()  # makes tenant acme
    tenant = resolve_tenant(debox_home(), "acme")
    with Dispatcher(tenant, {}, RunHistory(tenant)) as d:  # a store that really records
        for module in (fake_storage(storage), RUNTIMES, ARTIFACTS, RUNS):
            d.register(module)
        ok(d.dispatch("runtimes.create", name="dev"))
        calls = len(storage.calls)
        params = {} if op == "runtimes.fetch" else {"name": "dev"}
        res = d.dispatch(op, **params, package=["requests", spec])
    e = err(res, "INVALID_PARAMS")
    assert says in e.message and "--package #2" in e.message
    said = json.dumps(res.to_dict(), default=str) + e.message + (e.hint or "")
    assert "SECRET-MARKER-9" not in said
    assert len(storage.calls) == calls  # nothing was dispatched to storage
    catalogs = Path(tenant.root) / "catalogs"
    stored = b"".join(p.read_bytes() for p in catalogs.glob("runs.sqlite*"))
    assert b"runtimes.create" in stored  # the run store is in use...
    assert b"SECRET-MARKER-9" not in stored and b"git+https" not in stored  # ...not for this
