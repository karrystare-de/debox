"""Database adapters behind one interface, injected into engine-neutral handlers.

See ``debox.modules.database.adapter`` for the interface and ``debox.modules.database.handlers``
for the ``db.*`` operations. Each engine lives in its own package under
``debox.modules.database.types`` (for example ``debox.modules.database.types.oracle``).
"""

from debox.modules.database.adapter import (
    CAPABILITIES,
    CATALOG,
    CONNECTION_TEST,
    PERMISSIONS,
    AdapterRegistry,
    CatalogCollector,
    ConnectionProbe,
    ConnectionSettings,
    DatabaseAdapter,
    PermissionsInspector,
)
from debox.modules.database.catalog import CatalogCollection
from debox.modules.database.diagnostics import Diagnosis
from debox.modules.database.reports import (
    ConnectionReport,
    Observation,
    PermissionRequirements,
    PermissionsReport,
    Stage,
)

__all__ = [
    "CAPABILITIES",
    "CATALOG",
    "CONNECTION_TEST",
    "PERMISSIONS",
    "AdapterRegistry",
    "CatalogCollection",
    "CatalogCollector",
    "ConnectionProbe",
    "ConnectionReport",
    "ConnectionSettings",
    "DatabaseAdapter",
    "Diagnosis",
    "Observation",
    "PermissionRequirements",
    "PermissionsInspector",
    "PermissionsReport",
    "Stage",
]
