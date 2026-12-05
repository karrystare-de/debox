"""``registry.*`` operations over namespaced lookups. Local only (S0)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from debox.contracts import Artifact, ErrorCategory
from debox.runtime import Handler, HandlerError, Outcome, Request
from debox.state import paths
from debox.state.files import write_new

from .db import open_registry
from .lookups import LookupStore, check_name, export_document, parse_document

if TYPE_CHECKING:
    from debox.runtime import Dispatcher

MAX_IMPORT_BYTES = 50 * 1024 * 1024


class RegistryHandler(Handler):
    safety_tier = "S0"  # local only
    requires: ClassVar[frozenset[str]] = frozenset()
    accepts: ClassVar[frozenset[str]] = frozenset()
    strings: ClassVar[tuple[str, ...]] = (
        "namespace",
        "key",
        "description",
        "tag",
        "text",
        "path",
        "left",
        "right",
    )

    def on_handle(self, request: Request) -> Outcome:
        params = request.params
        unknown = set(params) - self.requires - self.accepts
        if unknown:
            raise _invalid("UNKNOWN_PARAMS", f"{self.name} does not accept: {_names(unknown)}")
        missing = self.requires - set(params)
        if missing:
            raise _invalid("MISSING_PARAMS", f"{self.name} needs: {_names(missing)}")
        for key in self.strings:
            if key in params and not isinstance(params[key], str):
                raise _invalid("INVALID_PARAMS", f"{key} must be a string")
        for key in ("tags", "namespaces"):
            if key in params and not _is_strings(params[key]):
                raise _invalid("INVALID_PARAMS", f"{key} must be a list of strings")
        con = open_registry(paths.home(self.context.settings))
        try:
            return self.run(LookupStore(con), params)
        finally:
            con.close()

    def run(self, store: LookupStore, params: Mapping[str, Any]) -> Outcome:
        raise NotImplementedError


class SetHandler(RegistryHandler):
    name = "registry.set"
    requires = frozenset({"namespace", "key", "value"})
    accepts = frozenset({"tags", "description"})

    def run(self, store, params):
        entry = store.set(
            params["namespace"],
            params["key"],
            params["value"],
            tags=params.get("tags"),
            description=params.get("description"),
        )
        return Outcome(metrics={"changed": int(entry["changed"])}, report=entry)


class GetHandler(RegistryHandler):
    name = "registry.get"
    requires = frozenset({"namespace", "key"})

    def run(self, store, params):
        return Outcome(report=store.get(params["namespace"], params["key"]))


class ListHandler(RegistryHandler):
    """Entries of a namespace (or with a tag); with neither, the namespaces."""

    name = "registry.list"
    accepts = frozenset({"namespace", "tag"})

    def run(self, store, params):
        if "namespace" not in params and "tag" not in params:
            namespaces = store.namespaces()
            return Outcome(
                metrics={"namespaces": len(namespaces)}, report={"namespaces": namespaces}
            )
        if "namespace" in params:
            check_name(params["namespace"])
        entries = store.entries(
            [params["namespace"]] if "namespace" in params else None, tag=params.get("tag")
        )
        return Outcome(metrics={"entries": len(entries)}, report={"entries": entries})


class SearchHandler(RegistryHandler):
    name = "registry.search"
    requires = frozenset({"text"})
    accepts = frozenset({"namespace"})

    def run(self, store, params):
        entries = store.search(params["text"], params.get("namespace"))
        return Outcome(metrics={"entries": len(entries)}, report={"entries": entries})


class DeleteHandler(RegistryHandler):
    name = "registry.delete"
    requires = frozenset({"namespace", "key"})

    def run(self, store, params):
        return Outcome(report={"deleted": store.delete(params["namespace"], params["key"])})


class HistoryHandler(RegistryHandler):
    name = "registry.history"
    requires = frozenset({"namespace"})
    accepts = frozenset({"key"})

    def run(self, store, params):
        rows = store.history(params["namespace"], params.get("key"))
        return Outcome(metrics={"changes": len(rows)}, report={"history": rows})


class DiffHandler(RegistryHandler):
    """Compare two namespaces, for example ``mappings-dev`` and ``mappings-prod``."""

    name = "registry.diff"
    requires = frozenset({"left", "right"})

    def run(self, store, params):
        check_name(params["left"])
        check_name(params["right"])
        diff = store.diff(params["left"], params["right"])
        return Outcome(metrics={k: len(v) for k, v in diff.items()}, report=diff)


class ExportHandler(RegistryHandler):
    name = "registry.export"
    requires = frozenset({"path"})
    accepts = frozenset({"namespaces", "tag"})

    def run(self, store, params):
        entries = store.entries(params.get("namespaces"), tag=params.get("tag"))
        if not entries:
            raise _invalid("NO_LOOKUPS", "No lookup matches.")
        path = write_new(params["path"], export_document(entries))
        return Outcome(
            metrics={"entries": len(entries)},
            artifacts=(Artifact("lookups", "json", str(path)),),
            report={"path": str(path), "entries": len(entries)},
        )


class ImportHandler(RegistryHandler):
    """Preview by default: what would be added or changed. ``apply`` writes it."""

    name = "registry.import"
    requires = frozenset({"path"})
    accepts = frozenset({"apply"})

    def run(self, store, params):
        entries = parse_document(_read_json(Path(params["path"]).expanduser()))
        preview = store.compare(entries)
        applied = bool(params.get("apply"))
        if applied:
            unchanged = {(r["namespace"], r["key"]) for r in preview["unchanged"]}
            store.apply([e for e in entries if (e["namespace"], e["key"]) not in unchanged])
        return Outcome(
            metrics={k: len(v) for k, v in preview.items()},
            report={**preview, "applied": applied},
        )


HANDLERS = (
    SetHandler,
    GetHandler,
    ListHandler,
    SearchHandler,
    DeleteHandler,
    HistoryHandler,
    DiffHandler,
    ExportHandler,
    ImportHandler,
)


def register(dispatcher: Dispatcher) -> None:
    for cls in HANDLERS:
        dispatcher.register(cls.name, cls, safety_tier=cls.safety_tier)


def _read_json(path: Path) -> Any:
    try:
        if path.stat().st_size > MAX_IMPORT_BYTES:
            raise _invalid("BAD_IMPORT", f"{path.name} is larger than 50 MiB.")
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise _invalid("FILE_NOT_FOUND", f"{path.name} does not exist.") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _invalid("BAD_IMPORT", f"{path.name} is not JSON.") from exc


def _is_strings(value: Any) -> bool:
    return isinstance(value, list | tuple) and all(isinstance(v, str) for v in value)


def _names(keys: set[str]) -> str:
    return ", ".join(sorted(keys))


def _invalid(code: str, message: str) -> HandlerError:
    return HandlerError(ErrorCategory.INVALID_INPUT, code, message)
