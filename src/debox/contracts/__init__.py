"""Durable, versioned machine-readable contracts shared by all tools.

See docs/integration-workflows-and-contracts.md (structured execution result) and
docs/analytical-workbench.md (dataset version manifest).
"""

from debox.contracts.catalog import (
    CATALOG_SCHEMA_VERSION,
    CatalogSnapshot,
    Coverage,
    SnapshotDataset,
)
from debox.contracts.errors import ContractError, ErrorCategory, ExitCode
from debox.contracts.manifest import (
    MANIFEST_SCHEMA_VERSION,
    ColumnSchema,
    DatasetManifest,
    ManifestFile,
    SourceReference,
)
from debox.contracts.result import (
    RESULT_SCHEMA_VERSION,
    Artifact,
    ExecutionResult,
    Issue,
    Status,
    Target,
)

__all__ = [
    "CATALOG_SCHEMA_VERSION",
    "CatalogSnapshot",
    "Coverage",
    "SnapshotDataset",
    "MANIFEST_SCHEMA_VERSION",
    "RESULT_SCHEMA_VERSION",
    "SAFETY_TIERS",
    "Artifact",
    "ColumnSchema",
    "ContractError",
    "DatasetManifest",
    "ErrorCategory",
    "ExecutionResult",
    "ExitCode",
    "Issue",
    "ManifestFile",
    "SourceReference",
    "Status",
    "Target",
]
