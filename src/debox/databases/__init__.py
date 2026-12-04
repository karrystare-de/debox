"""Database adapters behind one interface, injected into engine-neutral handlers.

See ``debox.databases.adapter`` for the interface and ``debox.databases.handlers``
for the ``db.*`` operations. Engines live in their own packages (``debox.oracle``).
"""

from debox.databases.adapter import (
    CAPABILITIES,
    CONNECTION_TEST,
    PERMISSIONS,
    AdapterRegistry,
    ConnectionProbe,
    ConnectionSettings,
    DatabaseAdapter,
    PermissionsInspector,
)
from debox.databases.diagnostics import Diagnosis
from debox.databases.reports import (
    ConnectionReport,
    Observation,
    PermissionRequirements,
    PermissionsReport,
    Stage,
)

__all__ = [
    "CAPABILITIES",
    "CONNECTION_TEST",
    "PERMISSIONS",
    "AdapterRegistry",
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
