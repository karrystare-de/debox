"""Tenant commands as handlers. They run without a tenant context (`needs_tenant = False`)."""

from __future__ import annotations

from dataclasses import dataclass, field

from debox.core.params import Params
from debox.core.tenant import debox_home
from debox.dispatch import Handler, Outcome, Request
from debox.tenants import service

_NAME = {"help": "Tenant name.", "positional": True, "complete": "tenants"}


@dataclass(frozen=True, kw_only=True)
class NameParams(Params):
    name: str = field(metadata=_NAME)


@dataclass(frozen=True, kw_only=True)
class CreateParams(Params):
    name: str = field(metadata={**_NAME, "complete": None})
    display_name: str | None = field(default=None, metadata={"help": "Human-readable name."})


class _TenantHandler(Handler):
    module = "tenants"
    needs_tenant = False
    params_cls = NameParams


class Create(_TenantHandler):
    """Create a tenant with its folders and catalogs."""

    name = "tenant.create"
    params_cls = CreateParams
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        p = request.params
        return Outcome(report=service.create(debox_home(), p.name, p.display_name))


class ListTenants(_TenantHandler):
    """List tenants; the current one is marked."""

    name = "tenant.list"
    params_cls = Params
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"tenants": service.list_tenants(debox_home())})


class Show(_TenantHandler):
    """Show one tenant."""

    name = "tenant.show"
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report=service.show(debox_home(), request.params.name))


class Archive(_TenantHandler):
    """Archive a tenant: read-only for new sessions (open ones keep their state)."""

    name = "tenant.archive"
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report=service.archive(debox_home(), request.params.name))


class Unarchive(_TenantHandler):
    """Make an archived tenant writable again."""

    name = "tenant.unarchive"
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report=service.unarchive(debox_home(), request.params.name))


HANDLERS = (Create, ListTenants, Show, Archive, Unarchive)
