"""``dataset.*`` operations over the dataset index. Local only (S0)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, ClassVar

from debox.contracts import ErrorCategory, Issue, Status
from debox.contracts.manifest import MANIFEST_FILENAME, sha256_file
from debox.registry.db import open_registry
from debox.runtime import Handler, HandlerError, Outcome, Request
from debox.state import paths

from .publish import parquet_module
from .registry import DatasetIndex

if TYPE_CHECKING:
    from debox.runtime import Dispatcher

PREVIEW_MAX = 100


class DatasetHandler(Handler):
    safety_tier = "S0"  # local files only
    requires: ClassVar[frozenset[str]] = frozenset()
    accepts: ClassVar[frozenset[str]] = frozenset()

    def on_handle(self, request: Request) -> Outcome:
        params = request.params
        unknown = set(params) - self.requires - self.accepts
        if unknown:
            raise _invalid("UNKNOWN_PARAMS", f"{self.name} does not accept: {_names(unknown)}")
        missing = self.requires - set(params)
        if missing:
            raise _invalid("MISSING_PARAMS", f"{self.name} needs: {_names(missing)}")
        for key in ("dataset", "tag", "text", "purpose", "classification"):
            if key in params and not isinstance(params[key], str):
                raise _invalid("INVALID_PARAMS", f"{key} must be a string")
        home = paths.home(self.context.settings)
        con = open_registry(home)
        try:
            return self.run(DatasetIndex(con, home), params)
        finally:
            con.close()

    def run(self, index: DatasetIndex, params: Mapping[str, Any]) -> Outcome:
        raise NotImplementedError


class ListHandler(DatasetHandler):
    name = "dataset.list"
    accepts = frozenset({"tag"})

    def run(self, index, params):
        rows = index.find(tag=params.get("tag"))
        return Outcome(metrics={"datasets": len(rows)}, report={"datasets": rows})


class SearchHandler(DatasetHandler):
    name = "dataset.search"
    requires = frozenset({"text"})

    def run(self, index, params):
        if not params["text"].strip():
            raise _invalid("INVALID_PARAMS", "text must not be empty")
        rows = index.find(text=params["text"])
        return Outcome(metrics={"datasets": len(rows)}, report={"datasets": rows})


class ShowHandler(DatasetHandler):
    """A dataset with its versions, or one version (``name@3``, id) with its columns."""

    name = "dataset.show"
    requires = frozenset({"dataset"})

    def run(self, index, params):
        ref = params["dataset"]
        if (
            "@" not in ref
            and index.con.execute("SELECT 1 FROM datasets WHERE name = ?", (ref,)).fetchone()
        ):
            return Outcome(report=index.dataset(ref))
        version = index.resolve(ref, include_expired=True)
        manifest, _ = index.manifest(version)
        return Outcome(
            report={
                **version,
                "columns": [c.to_dict() for c in manifest.columns],
                "files": [f.to_dict() for f in manifest.files],
                "source": manifest.source.to_dict(),
                "tool": manifest.tool,
            }
        )


class PreviewHandler(DatasetHandler):
    name = "dataset.preview"
    requires = frozenset({"dataset"})
    accepts = frozenset({"limit"})

    def run(self, index, params):
        limit = params.get("limit", 20)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= PREVIEW_MAX:
            raise _invalid("INVALID_PARAMS", f"limit must be an integer from 1 to {PREVIEW_MAX}")
        version = index.resolve(params["dataset"], include_expired=True)
        manifest, directory = index.manifest(version)
        if manifest.format != "parquet":
            files = [f.path for f in manifest.files][:limit]
            return Outcome(report={"version_id": version["version_id"], "files": files})
        pq = parquet_module()
        rows: list[dict[str, Any]] = []
        for entry in manifest.files:
            if len(rows) >= limit or not entry.path.endswith(".parquet"):
                continue
            for batch in pq.ParquetFile(directory / entry.path).iter_batches(
                batch_size=limit - len(rows)
            ):
                rows += batch.to_pylist()
                break
        return Outcome(
            metrics={"rows": len(rows)},
            report={"version_id": version["version_id"], "rows": rows[:limit]},
        )


class ValidateHandler(DatasetHandler):
    """Re-hash every file against the manifest; also notice a changed manifest."""

    name = "dataset.validate"
    requires = frozenset({"dataset"})

    def run(self, index, params):
        version = index.resolve(params["dataset"], include_expired=True)
        manifest, directory = index.manifest(version)
        problems = manifest.verify(directory)
        indexed = index.con.execute(
            "SELECT manifest_sha256 FROM dataset_versions WHERE version_id = ?",
            (version["version_id"],),
        ).fetchone()[0]
        if sha256_file(directory / MANIFEST_FILENAME) != indexed:
            problems.append(f"{MANIFEST_FILENAME}: changed since it was indexed")
        errors = tuple(Issue("INTEGRITY_FAILED", p, ErrorCategory.EXECUTION) for p in problems)
        return Outcome(
            status=Status.FAILED if errors else Status.SUCCESS,
            metrics={"files": len(manifest.files), "problems": len(problems)},
            errors=errors,
            report={"version_id": version["version_id"], "problems": problems},
        )


class AnnotateHandler(DatasetHandler):
    name = "dataset.annotate"
    requires = frozenset({"dataset"})
    accepts = frozenset({"tags", "purpose", "classification", "retention_days"})

    def run(self, index, params):
        fields = {k: params[k] for k in self.accepts if k in params}
        if not fields:
            raise _invalid("MISSING_PARAMS", "Nothing to change.")
        tags = fields.get("tags")
        if tags is not None and not (
            isinstance(tags, list | tuple) and all(isinstance(t, str) for t in tags)
        ):
            raise _invalid("INVALID_PARAMS", "tags must be a list of strings")
        days = fields.get("retention_days")
        if days is not None and (isinstance(days, bool) or not isinstance(days, int) or days < 0):
            raise _invalid("INVALID_PARAMS", "retention_days must be a non-negative integer")
        return Outcome(report=index.annotate(params["dataset"], **fields))


class RebuildHandler(DatasetHandler):
    """Re-index every published version from its manifest."""

    name = "dataset.rebuild"

    def run(self, index, params):
        report = index.rebuild()
        warnings = tuple(
            Issue("MANIFEST_UNREADABLE", f"{f['path']}: {f['reason']}") for f in report["failed"]
        ) + tuple(
            Issue("VERSION_MISSING", f"{v} is indexed but not on disk") for v in report["missing"]
        )
        return Outcome(
            metrics={k: len(v) for k, v in report.items()}, warnings=warnings, report=report
        )


class ExpireHandler(DatasetHandler):
    """Mark a version (``name@3``, id) or every version of a dataset expired."""

    name = "dataset.expire"
    requires = frozenset({"dataset"})

    def run(self, index, params):
        expired = index.expire(params["dataset"])
        return Outcome(metrics={"expired": len(expired)}, report={"expired": expired})


HANDLERS = (
    ListHandler,
    SearchHandler,
    ShowHandler,
    PreviewHandler,
    ValidateHandler,
    AnnotateHandler,
    RebuildHandler,
    ExpireHandler,
)


def register(dispatcher: Dispatcher) -> None:
    for cls in HANDLERS:
        dispatcher.register(cls.name, cls, safety_tier=cls.safety_tier)


def _names(keys: set[str]) -> str:
    return ", ".join(sorted(keys))


def _invalid(code: str, message: str) -> HandlerError:
    return HandlerError(ErrorCategory.INVALID_INPUT, code, message)
