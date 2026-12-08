from __future__ import annotations

from debox.contracts import Status
from debox.core.tenant import TenantContext, debox_home
from debox.dispatch import Dispatcher, NullRunStore
from debox.tenants import MODULE


def make(tenant=None) -> Dispatcher:
    d = Dispatcher(tenant, {}, NullRunStore())
    d.register(MODULE)
    return d


def test_tenant_operations_run_without_tenant():
    d = make()
    res = d.dispatch("tenant.create", name="acme", display_name="Acme")
    assert res.status is Status.SUCCESS and res.report["name"] == "acme"
    assert (debox_home() / "tenants/acme/files").is_dir()
    assert [t["name"] for t in d.dispatch("tenant.list").report["tenants"]] == ["acme"]
    assert d.dispatch("tenant.show", name="acme").report["status"] == "active"
    assert d.dispatch("tenant.archive", name="acme").report["status"] == "archived"
    assert d.dispatch("tenant.unarchive", name="acme").report["status"] == "active"


def test_tenant_errors_carry_hints():
    d = make()
    d.dispatch("tenant.create", name="acme")
    e = d.dispatch("tenant.show", name="acmee").errors[0]
    assert e.code == "TENANT_NOT_FOUND" and "acme" in e.hint
    e = d.dispatch("tenant.create", name="Bad Name").errors[0]
    assert e.code == "INVALID_NAME" and e.hint


def test_tenant_ops_exempt_from_archived_and_listed():
    d = make(TenantContext("acme", debox_home() / "tenants/acme", None, True))
    d.dispatch("tenant.create", name="acme")
    assert d.dispatch("tenant.unarchive", name="acme").status is Status.SUCCESS
    ops = {o.name: o for o in d.operations()}
    assert set(ops) == {f"tenant.{x}" for x in ("create", "list", "show", "archive", "unarchive")}
    assert all(o.help and not o.needs_tenant and o.module == "tenants" for o in ops.values())
    assert ops["tenant.list"].safety_tier == "S0" and ops["tenant.create"].safety_tier == "S1"


def test_archive_help_says_new_sessions():
    ops = {o.name: o for o in make().operations()}
    assert "new sessions" in ops["tenant.archive"].help
