from __future__ import annotations

from debox.core.catalog import Catalog
from debox.core.tenant import TENANT_MIGRATIONS


class TenantCatalog(Catalog):
    NAME = "tenants"
    MIGRATIONS = TENANT_MIGRATIONS
