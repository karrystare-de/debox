"""Catalog snapshot contract (docs/integration-workflows-and-contracts.md, "Normalized
catalog datasets").

A snapshot is a directory holding one JSON Lines file per normalized dataset and a
``snapshot.json`` index. The index records scope, the producing run, per-dataset row
counts and checksums, and **coverage**: what each dataset could observe with the
account's visibility. Consumers compare coverage before treating a missing object
as removed, because a restricted account may simply not see it.

Every dataset row is a JSON object with the dataset's normalized fields; engine
attributes that do not normalize losslessly go under ``native``. Never credentials.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from debox.contracts._codec import (
    as_mapping,
    check_schema_version,
    format_timestamp,
    optional,
    parse_timestamp,
    require,
)
from debox.contracts.errors import ContractError
from debox.contracts.manifest import ManifestFile, sha256_file
from debox.contracts.result import Target

CATALOG_SCHEMA_VERSION = 1
SNAPSHOT_FILENAME = "snapshot.json"
DATASET_FORMAT = "jsonl"

# Normalized datasets, in the order collectors fill them, with their key fields.
DATASETS: dict[str, tuple[str, ...]] = {
    "schemas": ("schema",),
    "objects": ("schema", "name", "object_type"),
    "columns": ("schema", "table", "column"),
    "constraints": ("schema", "table", "constraint"),
    "constraint_columns": ("schema", "constraint", "column"),
    "indexes": ("schema", "index"),
    "index_columns": ("schema", "index", "position"),
    "partitions": ("schema", "table", "partition"),
    "statistics": ("schema", "table"),
    "source_code": ("schema", "name", "object_type"),
    "dependencies": ("schema", "name", "object_type", "referenced_schema", "referenced_name"),
}

# Coverage statuses for one dataset.
COLLECTED = "collected"  # every source query ran with the account's normal visibility
PARTIAL = "partial"  # some sources failed or visibility was reduced
DENIED = "denied"  # nothing could be read
UNSUPPORTED = "unsupported"  # the engine or adapter does not provide this dataset
COVERAGE_STATUSES = frozenset({COLLECTED, PARTIAL, DENIED, UNSUPPORTED})


@dataclass(frozen=True)
class Coverage:
    """What one dataset could observe. ``visibility`` says whose objects were visible."""

    dataset: str
    status: str
    sources: tuple[str, ...] = ()
    visibility: str | None = None
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.status not in COVERAGE_STATUSES:
            raise ContractError(f"coverage.status: unknown value {self.status!r}")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"dataset": self.dataset, "status": self.status}
        out["sources"] = list(self.sources)
        if self.visibility is not None:
            out["visibility"] = self.visibility
        if self.notes:
            out["notes"] = list(self.notes)
        return out

    @classmethod
    def from_dict(cls, data: Any, where: str) -> Coverage:
        data = as_mapping(data, where)
        return cls(
            dataset=require(data, "dataset", str, where),
            status=require(data, "status", str, where),
            sources=tuple(optional(data, "sources", list, where, default=[])),
            visibility=optional(data, "visibility", str, where),
            notes=tuple(optional(data, "notes", list, where, default=[])),
        )


@dataclass(frozen=True)
class SnapshotDataset:
    name: str
    file: ManifestFile
    rows: int

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "rows": self.rows, **self.file.to_dict()}

    @classmethod
    def from_dict(cls, data: Any, where: str) -> SnapshotDataset:
        data = as_mapping(data, where)
        rows = require(data, "rows", int, where)
        if rows < 0:
            raise ContractError(f"{where}.rows: must be >= 0")
        return cls(
            name=require(data, "name", str, where),
            file=ManifestFile.from_dict(data, where),
            rows=rows,
        )


@dataclass(frozen=True)
class CatalogSnapshot:
    """The ``snapshot.json`` index of a catalog snapshot directory."""

    snapshot_id: str
    run_id: str
    tool: str
    tool_version: str
    collected_at: datetime
    target: Target
    scope: dict[str, Any]
    datasets: tuple[SnapshotDataset, ...]
    coverage: tuple[Coverage, ...]
    system: dict[str, Any] = field(default_factory=dict)
    collection_errors: tuple[dict[str, Any], ...] = ()
    format: str = DATASET_FORMAT
    schema_version: int = CATALOG_SCHEMA_VERSION

    def __post_init__(self) -> None:
        names = [d.name for d in self.datasets]
        if len(names) != len(set(names)):
            raise ContractError("snapshot.datasets: duplicate names")

    def dataset(self, name: str) -> SnapshotDataset:
        for entry in self.datasets:
            if entry.name == name:
                return entry
        raise KeyError(name)

    def coverage_of(self, name: str) -> Coverage | None:
        return next((c for c in self.coverage if c.dataset == name), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "snapshot_id": self.snapshot_id,
            "run_id": self.run_id,
            "tool": self.tool,
            "tool_version": self.tool_version,
            "collected_at": format_timestamp(self.collected_at),
            "target": self.target.to_dict(),
            "scope": self.scope,
            "system": self.system,
            "format": self.format,
            "datasets": [d.to_dict() for d in self.datasets],
            "coverage": [c.to_dict() for c in self.coverage],
            "collection_errors": list(self.collection_errors),
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: Any) -> CatalogSnapshot:
        where = "snapshot"
        data = as_mapping(data, where)
        check_schema_version(data, CATALOG_SCHEMA_VERSION, where)
        return cls(
            snapshot_id=require(data, "snapshot_id", str, where),
            run_id=require(data, "run_id", str, where),
            tool=require(data, "tool", str, where),
            tool_version=require(data, "tool_version", str, where),
            collected_at=parse_timestamp(require(data, "collected_at", str, where), where),
            target=Target.from_dict(require(data, "target", dict, where)),
            scope=require(data, "scope", dict, where),
            system=optional(data, "system", dict, where, default={}),
            format=require(data, "format", str, where),
            datasets=tuple(
                SnapshotDataset.from_dict(d, f"{where}.datasets[{i}]")
                for i, d in enumerate(require(data, "datasets", list, where))
            ),
            coverage=tuple(
                Coverage.from_dict(c, f"{where}.coverage[{i}]")
                for i, c in enumerate(require(data, "coverage", list, where))
            ),
            collection_errors=tuple(optional(data, "collection_errors", list, where, default=[])),
        )

    @classmethod
    def load(cls, directory: Path) -> CatalogSnapshot:
        path = Path(directory) / SNAPSHOT_FILENAME
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ContractError(f"snapshot: invalid JSON: {exc}") from exc
        return cls.from_dict(data)

    def verify(self, directory: Path) -> list[str]:
        """Check dataset files against sizes, checksums and row counts. Empty means ok."""
        problems: list[str] = []
        for entry in self.datasets:
            full = Path(directory) / entry.file.path
            if not full.is_file():
                problems.append(f"{entry.file.path}: missing")
                continue
            if full.stat().st_size != entry.file.bytes:
                problems.append(f"{entry.file.path}: size mismatch")
            elif sha256_file(full) != entry.file.sha256:
                problems.append(f"{entry.file.path}: checksum mismatch")
            else:
                with full.open(encoding="utf-8") as fh:
                    rows = sum(1 for line in fh if line.strip())
                if rows != entry.rows:
                    problems.append(f"{entry.file.path}: {rows} rows != {entry.rows}")
        return problems

    def read_rows(self, directory: Path, name: str) -> list[dict[str, Any]]:
        """Read one dataset's rows."""
        entry = self.dataset(name)
        with (Path(directory) / entry.file.path).open(encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]
