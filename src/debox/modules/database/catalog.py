"""Engine-neutral catalog collection results and the snapshot writer.

A ``CatalogCollector`` (one per engine) returns a ``CatalogCollection``: normalized
rows per dataset, coverage per dataset and collection errors. ``SnapshotWriter``
publishes it as a catalog snapshot directory (``debox.contracts.catalog``).

Publication is atomic: files are written to a hidden staging directory next to the
destination and renamed into place only when complete, so an interrupted run never
leaves a half-written snapshot that looks valid. The handler tracks the staging
directory and removes it on shutdown if a run was cut short.
"""

from __future__ import annotations

import datetime as dt
import decimal
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from debox.contracts import Issue, Target
from debox.contracts.catalog import (
    DATASET_FORMAT,
    DATASETS,
    SNAPSHOT_FILENAME,
    UNSUPPORTED,
    CatalogSnapshot,
    Coverage,
    SnapshotDataset,
)
from debox.contracts.manifest import ManifestFile
from debox.state.inventory import DATA, REBUILDABLE, StateItem

STATE_ITEMS = (
    StateItem("artifacts/catalog/*", DATA, "dir", "catalog snapshots (default location)"),
    StateItem("artifacts/catalog/.*", REBUILDABLE, "dir", "interrupted snapshot staging"),
)


@dataclass
class CatalogCollection:
    """What a collector observed. Datasets it does not provide are left out of ``rows``."""

    scope: dict[str, Any]
    system: dict[str, Any] = field(default_factory=dict)
    rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    coverage: list[Coverage] = field(default_factory=list)
    collection_errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)

    def coverage_of(self, name: str) -> Coverage | None:
        return next((c for c in self.coverage if c.dataset == name), None)

    def completed(self) -> CatalogCollection:
        """Fill in empty rows and ``unsupported`` coverage for datasets not provided."""
        for name in DATASETS:
            self.rows.setdefault(name, [])
            if self.coverage_of(name) is None:
                self.coverage.append(Coverage(name, UNSUPPORTED, notes=("not collected",)))
        order = list(DATASETS)
        self.coverage.sort(key=lambda c: order.index(c.dataset) if c.dataset in order else 99)
        return self


def _json_default(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            return value.isoformat()
        return value.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return int(value) if value == value.to_integral_value() else str(value)
    if isinstance(value, bytes):
        return value.hex()
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


class OutputExistsError(ValueError):
    """The destination already holds files."""


class SnapshotWriter:
    """Writes one snapshot. Use ``write`` once; ``discard`` removes leftovers."""

    def __init__(self, destination: Path) -> None:
        self.destination = Path(destination)
        self.staging: Path | None = None

    def check_destination(self) -> None:
        if self.destination.exists() and (
            not self.destination.is_dir() or any(self.destination.iterdir())
        ):
            raise OutputExistsError(
                f"Output directory {self.destination.name!r} already exists and is not empty."
            )

    def write(
        self,
        collection: CatalogCollection,
        *,
        run_id: str,
        tool: str,
        tool_version: str,
        target: Target,
        collected_at: dt.datetime,
    ) -> CatalogSnapshot:
        self.check_destination()
        self.destination.parent.mkdir(parents=True, exist_ok=True)
        self.staging = self.destination.parent / f".{self.destination.name}.{run_id}.partial"
        self.staging.mkdir()
        collection.completed()

        datasets = []
        for name in DATASETS:
            relative = f"{name}.{DATASET_FORMAT}"
            rows = collection.rows[name]
            with (self.staging / relative).open("w", encoding="utf-8", newline="\n") as fh:
                for row in rows:
                    fh.write(json.dumps(row, ensure_ascii=False, default=_json_default))
                    fh.write("\n")
            datasets.append(
                SnapshotDataset(name, ManifestFile.from_path(self.staging, relative), len(rows))
            )

        snapshot = CatalogSnapshot(
            snapshot_id=run_id,
            run_id=run_id,
            tool=tool,
            tool_version=tool_version,
            collected_at=collected_at,
            target=target,
            scope=collection.scope,
            system=json.loads(json.dumps(collection.system, default=_json_default)),
            datasets=tuple(datasets),
            coverage=tuple(collection.coverage),
            collection_errors=tuple(collection.collection_errors),
        )
        (self.staging / SNAPSHOT_FILENAME).write_text(
            snapshot.to_json() + "\n", encoding="utf-8", newline="\n"
        )

        # An empty destination directory (for example made by the caller) is replaced.
        if self.destination.is_dir():
            self.destination.rmdir()
        os.replace(self.staging, self.destination)
        self.staging = None
        return snapshot

    def discard(self) -> None:
        staging, self.staging = self.staging, None
        if staging is not None and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
