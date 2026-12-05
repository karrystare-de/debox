"""Namespaced lookup values (``registry.*``): code tables, mappings, shared defaults.

Every change writes a history row and refreshes the FTS row in the same transaction.
Values are any JSON; keys inside values that look like secrets are refused, since
secrets belong in the keyring.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from debox.contracts import ErrorCategory
from debox.runtime import HandlerError
from debox.state.sqlite import fts_query, transaction
from debox.vault.profiles import SECRET_KEY

NAMESPACE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
MAX_KEY = 200
MAX_VALUE_BYTES = 1024 * 1024
FORMAT = "debox.registry.lookups"
SCHEMA_VERSION = 1
HISTORY_LIMIT = 100


def encode(value: Any) -> str:
    try:
        text = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise _invalid("INVALID_VALUE", "value must be JSON (no NaN or Infinity)") from exc
    if len(text.encode()) > MAX_VALUE_BYTES:
        raise _invalid("INVALID_VALUE", "value is larger than 1 MiB")
    secrets = sorted(_secret_keys(value))
    if secrets:
        raise _invalid(
            "SECRET_IN_SETTINGS",
            f"Lookups never hold secrets ({', '.join(secrets)}); use the vault's keyring.",
        )
    return text


def check_name(namespace: Any, key: Any = "k") -> None:
    if not isinstance(namespace, str) or not NAMESPACE.match(namespace):
        raise _invalid(
            "BAD_NAMESPACE",
            "Namespaces are 1-64 characters of lowercase a-z, 0-9, '_', '.' or '-'.",
        )
    if not isinstance(key, str) or not key or len(key) > MAX_KEY or any(ord(c) < 32 for c in key):
        raise _invalid("BAD_KEY", f"Keys are 1-{MAX_KEY} characters without control characters.")


class LookupStore:
    def __init__(self, con: sqlite3.Connection) -> None:
        self.con = con

    def set(
        self,
        namespace: str,
        key: str,
        value: Any,
        *,
        tags: Iterable[str] | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        check_name(namespace, key)
        value_json = encode(value)
        with transaction(self.con):
            old = self._row(namespace, key)
            if tags is not None:
                tags_json = json.dumps(sorted(set(tags)))
            else:
                tags_json = old["tags_json"] if old is not None else "[]"
            if description is None and old is not None:
                description = old["description"]
            changed = old is None or (old["value_json"], old["tags_json"], old["description"]) != (
                value_json,
                tags_json,
                description,
            )
            if changed:
                now = _now()
                self.con.execute(
                    "INSERT INTO lookups (namespace, key, value_json, tags_json, description, "
                    "updated_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (namespace, key) DO UPDATE "
                    "SET value_json = excluded.value_json, tags_json = excluded.tags_json, "
                    "description = excluded.description, updated_at = excluded.updated_at",
                    (namespace, key, value_json, tags_json, description, now),
                )
                self._history(namespace, key, value_json, "set", now)
                self._index(namespace, key, value_json, tags_json, description)
        return {**self.get(namespace, key), "changed": changed}

    def get(self, namespace: str, key: str) -> dict[str, Any]:
        check_name(namespace, key)
        row = self._row(namespace, key)
        if row is None:
            raise _invalid("LOOKUP_NOT_FOUND", f"No lookup {namespace}/{key}.")
        return _entry(row)

    def delete(self, namespace: str, key: str) -> dict[str, Any]:
        with transaction(self.con):
            entry = self.get(namespace, key)
            self.con.execute(
                "DELETE FROM lookups WHERE namespace = ? AND key = ?", (namespace, key)
            )
            self._history(namespace, key, None, "delete", _now())
            self._index(namespace, key, None)
        return entry

    def entries(
        self, namespaces: Iterable[str] | None = None, *, tag: str | None = None
    ) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM lookups WHERE 1 = 1", []
        if namespaces:
            namespaces = list(namespaces)
            sql += f" AND namespace IN ({', '.join('?' * len(namespaces))})"
            args += namespaces
        if tag is not None:
            sql += " AND EXISTS (SELECT 1 FROM json_each(tags_json) WHERE value = ?)"
            args.append(tag)
        rows = self.con.execute(sql + " ORDER BY namespace, key", args).fetchall()
        return [_entry(r) for r in rows]

    def namespaces(self) -> list[dict[str, Any]]:
        rows = self.con.execute(
            "SELECT namespace, count(*) AS keys, max(updated_at) AS updated_at "
            "FROM lookups GROUP BY namespace ORDER BY namespace"
        )
        return [dict(r) for r in rows]

    def search(self, text: str, namespace: str | None = None) -> list[dict[str, Any]]:
        query = fts_query(text)
        if not query:
            raise _invalid("INVALID_PARAMS", "text must not be empty")
        sql = (
            "SELECT l.* FROM lookups_fts f JOIN lookups l "
            "ON l.namespace = f.namespace AND l.key = f.key WHERE lookups_fts MATCH ?"
        )
        args: list[Any] = [query]
        if namespace is not None:
            sql += " AND l.namespace = ?"
            args.append(namespace)
        rows = self.con.execute(sql + " ORDER BY rank LIMIT 200", args).fetchall()
        return [_entry(r) for r in rows]

    def history(self, namespace: str, key: str | None = None) -> list[dict[str, Any]]:
        check_name(namespace)
        sql, args = "SELECT * FROM lookup_history WHERE namespace = ?", [namespace]
        if key is not None:
            sql += " AND key = ?"
            args.append(key)
        rows = self.con.execute(
            sql + f" ORDER BY changed_at DESC, rowid DESC LIMIT {HISTORY_LIMIT}", args
        )
        return [
            {
                "namespace": r["namespace"],
                "key": r["key"],
                "op": r["op"],
                "value": None if r["value_json"] is None else json.loads(r["value_json"]),
                "changed_at": r["changed_at"],
            }
            for r in rows
        ]

    def compare(self, incoming: Iterable[dict[str, Any]]) -> dict[str, list]:
        """How ``incoming`` entries differ from the registry: added, changed, unchanged."""
        out: dict[str, list] = {"added": [], "changed": [], "unchanged": []}
        for entry in incoming:
            row = self._row(entry["namespace"], entry["key"])
            ref = {"namespace": entry["namespace"], "key": entry["key"]}
            if row is None:
                out["added"].append(ref)
            elif (
                json.loads(row["value_json"]) != entry["value"]
                or json.loads(row["tags_json"]) != sorted(set(entry.get("tags", [])))
                or row["description"] != entry.get("description")
            ):
                out["changed"].append(
                    {**ref, "current": json.loads(row["value_json"]), "incoming": entry["value"]}
                )
            else:
                out["unchanged"].append(ref)
        return out

    def diff(self, left: str, right: str) -> dict[str, list]:
        """Keys only in one namespace, and keys whose values differ."""
        a = {e["key"]: e["value"] for e in self.entries([left])}
        b = {e["key"]: e["value"] for e in self.entries([right])}
        return {
            "only_left": sorted(a.keys() - b.keys()),
            "only_right": sorted(b.keys() - a.keys()),
            "different": [
                {"key": k, "left": a[k], "right": b[k]}
                for k in sorted(a.keys() & b.keys())
                if a[k] != b[k]
            ],
        }

    def apply(self, incoming: list[dict[str, Any]]) -> None:
        with transaction(self.con):
            for e in incoming:
                self.set(
                    e["namespace"],
                    e["key"],
                    e["value"],
                    tags=e.get("tags", []),
                    description=e.get("description"),
                )

    # -- helpers ----------------------------------------------------------------------

    def _row(self, namespace: str, key: str) -> sqlite3.Row | None:
        return self.con.execute(
            "SELECT * FROM lookups WHERE namespace = ? AND key = ?", (namespace, key)
        ).fetchone()

    def _history(self, namespace, key, value_json, op, at) -> None:
        self.con.execute(
            "INSERT INTO lookup_history (namespace, key, value_json, changed_at, op) "
            "VALUES (?, ?, ?, ?, ?)",
            (namespace, key, value_json, at, op),
        )

    def _index(self, namespace, key, value_json, tags_json=None, description=None) -> None:
        self.con.execute(
            "DELETE FROM lookups_fts WHERE namespace = ? AND key = ?", (namespace, key)
        )
        if value_json is not None:
            self.con.execute(
                "INSERT INTO lookups_fts (namespace, key, description, tags, value) "
                "VALUES (?, ?, ?, ?, ?)",
                (namespace, key, description or "", " ".join(json.loads(tags_json)), value_json),
            )


def export_document(entries: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "format": FORMAT,
        "schema_version": SCHEMA_VERSION,
        "exported_at": _now(),
        "lookups": [
            {k: e[k] for k in ("namespace", "key", "value", "tags", "description")} for e in entries
        ],
    }


def parse_document(document: Any) -> list[dict[str, Any]]:
    """Entries of an export, checked for shape, names and values before any write."""
    if not isinstance(document, dict) or document.get("format") != FORMAT:
        raise _bad("not a debox lookup export")
    if document.get("schema_version") != SCHEMA_VERSION:
        raise _bad(f"unsupported schema_version {document.get('schema_version')!r}")
    entries = document.get("lookups")
    if not isinstance(entries, list):
        raise _bad("lookups must be a list")
    seen = set()
    for i, e in enumerate(entries):
        if not isinstance(e, dict) or "value" not in e:
            raise _bad(f"lookups[{i}] must be an object with a value")
        check_name(e.get("namespace"), e.get("key"))
        encode(e["value"])
        tags = e.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise _bad(f"lookups[{i}].tags must be a list of strings")
        if e.get("description") is not None and not isinstance(e["description"], str):
            raise _bad(f"lookups[{i}].description must be a string")
        if (e["namespace"], e["key"]) in seen:
            raise _bad(f"lookups[{i}] repeats {e['namespace']}/{e['key']}")
        seen.add((e["namespace"], e["key"]))
    return entries


def _entry(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "namespace": row["namespace"],
        "key": row["key"],
        "value": json.loads(row["value_json"]),
        "tags": json.loads(row["tags_json"]),
        "description": row["description"],
        "updated_at": row["updated_at"],
    }


def _secret_keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        found = {k for k in value if SECRET_KEY.match(str(k))}
        for v in value.values():
            found |= _secret_keys(v)
        return found
    if isinstance(value, list):
        return set().union(*(_secret_keys(v) for v in value)) if value else set()
    return set()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _bad(detail: str) -> HandlerError:
    return _invalid("BAD_IMPORT", f"Cannot import: {detail}.")


def _invalid(code: str, message: str) -> HandlerError:
    return HandlerError(ErrorCategory.INVALID_INPUT, code, message)
