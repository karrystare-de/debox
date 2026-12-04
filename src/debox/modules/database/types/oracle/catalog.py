"""Oracle catalog collection into the normalized catalog datasets.

Reads only ``ALL_*`` dictionary views (plus ``DBA_SEGMENTS`` or ``USER_SEGMENTS`` for
sizes), so it works with a scoped read-only account. Each dataset runs on its own:
a denied view is recorded as a collection error and in that dataset's coverage, and
the other datasets are still collected. Nothing here writes to the database.

Visibility: ``ALL_*`` views show only objects the account owns or has privileges on.
Coverage records this as ``visibility = "accessible"`` unless the session can read
the whole dictionary (``SELECT ANY DICTIONARY`` or ``SELECT_CATALOG_ROLE``).
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from typing import Any

from debox.contracts import Issue
from debox.contracts.catalog import COLLECTED, DENIED, PARTIAL, Coverage
from debox.modules.database.catalog import CatalogCollection

from . import errors
from .connection_test import session_identity
from .permissions import ObjectRef, RequirementError

# Dictionary rows that are parts of other objects or dropped objects in the recycle bin.
_SKIPPED_OBJECT_TYPES = (
    "LOB",
    "LOB PARTITION",
    "LOB SUBPARTITION",
    "TABLE PARTITION",
    "TABLE SUBPARTITION",
    "INDEX PARTITION",
    "INDEX SUBPARTITION",
)

_OBJECT_TYPES = {
    "TABLE": "table",
    "VIEW": "view",
    "MATERIALIZED VIEW": "materialized_view",
    "INDEX": "index",
    "SEQUENCE": "sequence",
    "SYNONYM": "synonym",
    "PROCEDURE": "procedure",
    "FUNCTION": "function",
    "PACKAGE": "package",
    "PACKAGE BODY": "package_body",
    "TRIGGER": "trigger",
    "TYPE": "type",
    "TYPE BODY": "type_body",
    "JOB": "job",
    "DATABASE LINK": "database_link",
}

_CONSTRAINT_TYPES = {
    "P": "primary_key",
    "U": "unique",
    "R": "foreign_key",
    "C": "check",
    "V": "view_check",
    "O": "read_only_view",
}
_NOT_NULL = re.compile(r'^\s*"[^"]+"\s+IS\s+NOT\s+NULL\s*$', re.IGNORECASE)
_QUOTED = re.compile(r'^"([^"]+)"$')

_DICTIONARY_READERS = {"SELECT ANY DICTIONARY", "SELECT_CATALOG_ROLE"}


def logical_type(data_type: str, precision: int | None, scale: int | None) -> str:
    """Map an Oracle data type onto a portable logical type."""
    base = re.sub(r"\(.*?\)", "", data_type or "").strip().upper()
    if base == "NUMBER":
        if scale == 0 and precision is not None:
            return "integer"
        return "decimal"
    if base in ("FLOAT", "BINARY_FLOAT", "BINARY_DOUBLE"):
        return "float"
    if base in ("VARCHAR2", "NVARCHAR2", "CHAR", "NCHAR", "VARCHAR", "LONG"):
        return "string"
    if base in ("CLOB", "NCLOB"):
        return "text"
    if base in ("BLOB", "RAW", "LONG RAW", "BFILE"):
        return "binary"
    if base == "DATE":
        return "datetime"
    if base.startswith("TIMESTAMP"):
        if "LOCAL TIME ZONE" in base:
            return "timestamp_ltz"
        if "TIME ZONE" in base:
            return "timestamp_tz"
        return "timestamp"
    if base.startswith("INTERVAL"):
        return "interval"
    if base == "BOOLEAN":
        return "boolean"
    if base == "JSON":
        return "json"
    if base in ("XMLTYPE", "SYS.XMLTYPE"):
        return "xml"
    return "other"


def native_type(
    data_type: str,
    length: int | None,
    char_length: int | None,
    char_used: str | None,
    precision: int | None,
    scale: int | None,
) -> str:
    """Spell the type as it would appear in DDL, e.g. ``VARCHAR2(200 CHAR)``."""
    if data_type in ("VARCHAR2", "CHAR"):
        unit = "CHAR" if char_used == "C" else "BYTE"
        return f"{data_type}({char_length if char_used == 'C' else length} {unit})"
    if data_type in ("NVARCHAR2", "NCHAR"):
        return f"{data_type}({char_length})"
    if data_type == "RAW":
        return f"RAW({length})"
    if data_type == "NUMBER":
        if precision is None and scale is None:
            return "NUMBER"
        if precision is None:
            return f"NUMBER(*,{scale})"
        return f"NUMBER({precision})" if not scale else f"NUMBER({precision},{scale})"
    if data_type == "FLOAT" and precision is not None:
        return f"FLOAT({precision})"
    return data_type


class OracleCatalogCollector:
    def parse_schemas(self, schemas: list[str]) -> tuple[str, ...]:
        names = []
        for text in schemas:
            try:
                ref = ObjectRef.parse(text)
            except RequirementError as exc:
                raise ValueError(f"Not a valid schema name: {text!r}.") from exc
            if ref.owner is not None:
                raise ValueError(f"Not a valid schema name: {text!r}.")
            if ref.name not in names:
                names.append(ref.name)
        return tuple(names)

    def collect(self, connection: Any, schemas: tuple[str, ...]) -> CatalogCollection:
        return _Collection(connection, schemas).run()


class _Collection:
    def __init__(self, connection: Any, schemas: tuple[str, ...]) -> None:
        self.connection = connection
        self.requested = schemas
        self.result = CatalogCollection(scope={})
        self.failed: dict[str, list[str]] = defaultdict(list)
        self.sources: dict[str, list[str]] = defaultdict(list)
        self.notes: dict[str, list[str]] = defaultdict(list)

    # -- query helpers ----------------------------------------------------------------

    def query(self, dataset: str, source: str, sql: str, binds: dict | None = None) -> list[dict]:
        if source not in self.sources[dataset]:
            self.sources[dataset].append(source)
        try:
            with self.connection.cursor() as cur:
                cur.execute(sql, binds or {})
                names = [d[0].lower() for d in cur.description]
                return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
        except Exception as exc:  # noqa: BLE001 - recorded per dataset
            self.failed[dataset].append(source)
            self.result.collection_errors.append(
                {"dataset": dataset, "source": source, **errors.diagnose(exc).as_dict()}
            )
            return []

    def scoped(self, column: str) -> tuple[str, dict]:
        binds = {f"s{i}": s for i, s in enumerate(self.schemas)}
        placeholders = ", ".join(f":{k}" for k in binds) or "NULL"
        return f"{column} IN ({placeholders})", binds

    # -- run --------------------------------------------------------------------------

    def run(self) -> CatalogCollection:
        identity = self._identity()
        self.session_user = identity.get("session_user")
        self.full_dictionary = self._can_read_dictionary()
        self.schemas = self._resolve_scope()
        self.result.scope = {
            "schemas": list(self.schemas),
            "requested": list(self.requested),
            "default_scope": not self.requested,
            "session_user": self.session_user,
        }
        self.result.system = {"platform": "oracle", **identity}

        steps: Sequence[tuple[str, Callable[[], list[dict]]]] = (
            ("schemas", self._schemas),
            ("objects", self._objects),
            ("columns", self._columns),
            ("constraints", self._constraints),
            ("constraint_columns", self._constraint_columns),
            ("indexes", self._indexes),
            ("index_columns", self._index_columns),
            ("partitions", self._partitions),
            ("statistics", self._statistics),
            ("source_code", self._source_code),
            ("dependencies", self._dependencies),
        )
        for name, step in steps:
            self.result.rows[name] = step() if self.schemas else []
            self.result.coverage.append(self._coverage(name))

        if not self.schemas:
            self.result.warnings.append(
                Issue(
                    "EMPTY_CATALOG_SCOPE",
                    "No user schema with visible objects was found; nothing was collected.",
                )
            )
        if not self.full_dictionary and any(s != self.session_user for s in self.schemas):
            self.result.warnings.append(
                Issue(
                    "LIMITED_CATALOG_VISIBILITY",
                    "The catalog lists only objects this account can access; objects in other "
                    "schemas without grants, and package bodies it does not own, are not visible.",
                )
            )
        return self.result

    def _coverage(self, dataset: str) -> Coverage:
        sources = tuple(self.sources[dataset])
        failed = self.failed[dataset]
        if not failed:
            status = COLLECTED
        elif len(failed) == len(sources):
            status = DENIED
        else:
            status = PARTIAL
        return Coverage(
            dataset=dataset,
            status=status,
            sources=sources,
            visibility="all" if self.full_dictionary else "accessible",
            notes=tuple(self.notes[dataset]),
        )

    def _identity(self) -> dict:
        try:
            return session_identity(self.connection)
        except Exception as exc:  # noqa: BLE001
            self.result.collection_errors.append(
                {"dataset": "system", "source": "SYS_CONTEXT", **errors.diagnose(exc).as_dict()}
            )
            return {}

    def _can_read_dictionary(self) -> bool:
        rows = []
        for sql in (
            "SELECT privilege AS name FROM session_privs",
            "SELECT role AS name FROM session_roles",
        ):
            try:
                with self.connection.cursor() as cur:
                    cur.execute(sql)
                    rows += [r[0] for r in cur.fetchall()]
            except Exception:  # noqa: BLE001 - treated as not privileged
                pass
        return bool(_DICTIONARY_READERS & set(rows))

    def _resolve_scope(self) -> tuple[str, ...]:
        if self.requested:
            return self.requested
        rows = self.query(
            "schemas",
            "ALL_USERS",
            "SELECT u.username FROM all_users u "
            "WHERE u.oracle_maintained = 'N' "
            "AND EXISTS (SELECT 1 FROM all_objects o WHERE o.owner = u.username) "
            "ORDER BY u.username",
        )
        return tuple(r["username"] for r in rows)

    # -- datasets ---------------------------------------------------------------------

    def _schemas(self) -> list[dict]:
        where, binds = self.scoped("username")
        rows = self.query(
            "schemas",
            "ALL_USERS",
            f"SELECT username, created, oracle_maintained, common FROM all_users WHERE {where} "
            "ORDER BY username",
            binds,
        )
        found = {r["username"] for r in rows}
        missing = [s for s in self.schemas if s not in found]
        if missing:
            self.notes["schemas"].append(f"not visible or not found: {', '.join(missing)}")
        return [
            {
                "schema": r["username"],
                "created": r["created"],
                "native": {
                    "oracle_maintained": r["oracle_maintained"] == "Y",
                    "common": r["common"] == "YES",
                },
            }
            for r in rows
        ]

    def _objects(self) -> list[dict]:
        where, binds = self.scoped("o.owner")
        skipped = ", ".join(f"'{t}'" for t in _SKIPPED_OBJECT_TYPES)
        rows = self.query(
            "objects",
            "ALL_OBJECTS",
            "SELECT o.owner, o.object_name, o.object_type, o.status, o.created, "
            "o.last_ddl_time, o.temporary, o.generated "
            f"FROM all_objects o WHERE {where} AND o.object_type NOT IN ({skipped}) "
            "AND o.object_name NOT LIKE 'BIN$%' "
            "ORDER BY o.owner, o.object_name, o.object_type",
            binds,
        )
        where_c, binds_c = self.scoped("owner")
        comments = {
            (c["owner"], c["table_name"]): c["comments"]
            for c in self.query(
                "objects",
                "ALL_TAB_COMMENTS",
                "SELECT owner, table_name, comments FROM all_tab_comments "
                f"WHERE {where_c} AND comments IS NOT NULL",
                binds_c,
            )
        }
        self.notes["objects"].append(
            "package and type bodies appear only for owners or holders of ANY privileges"
        )
        return [
            {
                "schema": r["owner"],
                "name": r["object_name"],
                "object_type": _OBJECT_TYPES.get(r["object_type"], "other"),
                "status": r["status"].lower() if r["status"] else None,
                "created": r["created"],
                "last_ddl_at": r["last_ddl_time"],
                "comment": comments.get((r["owner"], r["object_name"]))
                if r["object_type"] in ("TABLE", "VIEW", "MATERIALIZED VIEW")
                else None,
                "native": {
                    "object_type": r["object_type"],
                    "temporary": r["temporary"] == "Y",
                    "generated": r["generated"] == "Y",
                },
            }
            for r in rows
        ]

    def _columns(self) -> list[dict]:
        where, binds = self.scoped("c.owner")
        rows = self.query(
            "columns",
            "ALL_TAB_COLUMNS",
            "SELECT c.owner, c.table_name, c.column_name, c.column_id, c.data_type, "
            "c.data_type_owner, c.data_length, c.char_length, c.char_used, c.data_precision, "
            "c.data_scale, c.nullable, c.data_default, c.default_on_null, c.virtual_column "
            "FROM all_tab_cols c "
            f"WHERE {where} AND c.hidden_column = 'NO' AND c.table_name NOT LIKE 'BIN$%' "
            "ORDER BY c.owner, c.table_name, c.column_id",
            binds,
        )
        where_c, binds_c = self.scoped("owner")
        comments = {
            (c["owner"], c["table_name"], c["column_name"]): c["comments"]
            for c in self.query(
                "columns",
                "ALL_COL_COMMENTS",
                "SELECT owner, table_name, column_name, comments FROM all_col_comments "
                f"WHERE {where_c} AND comments IS NOT NULL",
                binds_c,
            )
        }
        out = []
        for r in rows:
            default = r["data_default"]
            out.append(
                {
                    "schema": r["owner"],
                    "table": r["table_name"],
                    "column": r["column_name"],
                    "position": r["column_id"],
                    "data_type": native_type(
                        r["data_type"],
                        r["data_length"],
                        r["char_length"],
                        r["char_used"],
                        r["data_precision"],
                        r["data_scale"],
                    ),
                    "logical_type": logical_type(
                        r["data_type"], r["data_precision"], r["data_scale"]
                    ),
                    "length": r["char_length"] or None
                    if r["data_type"] in ("VARCHAR2", "NVARCHAR2", "CHAR", "NCHAR")
                    else None,
                    "precision": r["data_precision"],
                    "scale": r["data_scale"],
                    "nullable": r["nullable"] == "Y",
                    "default": default.strip() if isinstance(default, str) else default,
                    "comment": comments.get((r["owner"], r["table_name"], r["column_name"])),
                    "native": {
                        "data_type": r["data_type"],
                        "data_type_owner": r["data_type_owner"],
                        "data_length": r["data_length"],
                        "char_used": r["char_used"],
                        "default_on_null": r["default_on_null"] == "YES",
                        "virtual": r["virtual_column"] == "YES",
                    },
                }
            )
        return out

    def _constraints(self) -> list[dict]:
        where, binds = self.scoped("c.owner")
        rows = self.query(
            "constraints",
            "ALL_CONSTRAINTS",
            "SELECT c.owner, c.constraint_name, c.constraint_type, c.table_name, "
            "c.search_condition_vc, c.r_owner, c.r_constraint_name, c.delete_rule, c.status, "
            "c.deferrable, c.deferred, c.validated, c.generated, c.index_owner, c.index_name, "
            "r.table_name AS r_table_name "
            "FROM all_constraints c "
            "LEFT JOIN all_constraints r "
            "ON r.owner = c.r_owner AND r.constraint_name = c.r_constraint_name "
            f"WHERE {where} AND c.table_name NOT LIKE 'BIN$%' "
            "ORDER BY c.owner, c.table_name, c.constraint_name",
            binds,
        )
        out = []
        for r in rows:
            kind = _CONSTRAINT_TYPES.get(r["constraint_type"], "other")
            condition = r["search_condition_vc"]
            if kind == "check" and condition and _NOT_NULL.match(condition):
                kind = "not_null"
            out.append(
                {
                    "schema": r["owner"],
                    "table": r["table_name"],
                    "constraint": r["constraint_name"],
                    "constraint_type": kind,
                    "enabled": r["status"] == "ENABLED",
                    "validated": r["validated"] == "VALIDATED",
                    "deferrable": r["deferrable"] == "DEFERRABLE",
                    "condition": condition,
                    "referenced_schema": r["r_owner"],
                    "referenced_table": r["r_table_name"],
                    "referenced_constraint": r["r_constraint_name"],
                    "delete_rule": r["delete_rule"] if kind == "foreign_key" else None,
                    "system_named": r["generated"] == "GENERATED NAME",
                    "native": {
                        "constraint_type": r["constraint_type"],
                        "deferred": r["deferred"],
                        "index_owner": r["index_owner"],
                        "index_name": r["index_name"],
                    },
                }
            )
        return out

    def _constraint_columns(self) -> list[dict]:
        where, binds = self.scoped("owner")
        rows = self.query(
            "constraint_columns",
            "ALL_CONS_COLUMNS",
            "SELECT owner, constraint_name, table_name, column_name, position "
            f"FROM all_cons_columns WHERE {where} AND table_name NOT LIKE 'BIN$%' "
            "ORDER BY owner, constraint_name, position, column_name",
            binds,
        )
        return [
            {
                "schema": r["owner"],
                "constraint": r["constraint_name"],
                "table": r["table_name"],
                "column": r["column_name"],
                "position": r["position"],
            }
            for r in rows
        ]

    def _indexes(self) -> list[dict]:
        where, binds = self.scoped("owner")
        rows = self.query(
            "indexes",
            "ALL_INDEXES",
            "SELECT owner, index_name, table_owner, table_name, index_type, uniqueness, "
            "status, partitioned, generated, visibility, tablespace_name "
            f"FROM all_indexes WHERE {where} AND table_name NOT LIKE 'BIN$%' "
            "ORDER BY owner, index_name",
            binds,
        )
        return [
            {
                "schema": r["owner"],
                "index": r["index_name"],
                "table_schema": r["table_owner"],
                "table": r["table_name"],
                "index_type": (r["index_type"] or "").lower().replace(" ", "_") or None,
                "unique": r["uniqueness"] == "UNIQUE",
                "status": (r["status"] or "").lower() or None,
                "partitioned": r["partitioned"] == "YES",
                "system_named": r["generated"] == "Y",
                "native": {
                    "index_type": r["index_type"],
                    "visibility": r["visibility"],
                    "tablespace": r["tablespace_name"],
                },
            }
            for r in rows
        ]

    def _index_columns(self) -> list[dict]:
        where, binds = self.scoped("index_owner")
        rows = self.query(
            "index_columns",
            "ALL_IND_COLUMNS",
            "SELECT index_owner, index_name, table_owner, table_name, column_name, "
            f"column_position, descend FROM all_ind_columns WHERE {where} "
            "ORDER BY index_owner, index_name, column_position",
            binds,
        )
        expressions = {
            (e["index_owner"], e["index_name"], e["column_position"]): e["column_expression"]
            for e in self.query(
                "index_columns",
                "ALL_IND_EXPRESSIONS",
                "SELECT index_owner, index_name, column_position, column_expression "
                f"FROM all_ind_expressions WHERE {where}",
                binds,
            )
        }
        out = []
        for r in rows:
            column = r["column_name"]
            expression = expressions.get((r["index_owner"], r["index_name"], r["column_position"]))
            if expression is not None:
                quoted = _QUOTED.match(expression.strip())
                # A descending key is stored as an expression over a plain column.
                if quoted:
                    column, expression = quoted.group(1), None
                else:
                    column = None
            out.append(
                {
                    "schema": r["index_owner"],
                    "index": r["index_name"],
                    "table_schema": r["table_owner"],
                    "table": r["table_name"],
                    "position": r["column_position"],
                    "column": column,
                    "expression": expression.strip() if expression else None,
                    "descending": r["descend"] == "DESC",
                }
            )
        return out

    def _partitions(self) -> list[dict]:
        where, binds = self.scoped("owner")
        tables = {
            (t["owner"], t["table_name"]): t
            for t in self.query(
                "partitions",
                "ALL_PART_TABLES",
                "SELECT owner, table_name, partitioning_type, subpartitioning_type, "
                f"interval FROM all_part_tables WHERE {where}",
                binds,
            )
        }
        keys: dict[tuple, list[str]] = defaultdict(list)
        for k in self.query(
            "partitions",
            "ALL_PART_KEY_COLUMNS",
            "SELECT owner, name, column_name, column_position FROM all_part_key_columns "
            f"WHERE {where} AND object_type = 'TABLE' ORDER BY owner, name, column_position",
            binds,
        ):
            keys[(k["owner"], k["name"])].append(k["column_name"])
        where_p, binds_p = self.scoped("table_owner")
        rows = self.query(
            "partitions",
            "ALL_TAB_PARTITIONS",
            "SELECT table_owner, table_name, partition_name, partition_position, high_value, "
            "subpartition_count, num_rows, last_analyzed, tablespace_name "
            f"FROM all_tab_partitions WHERE {where_p} "
            "ORDER BY table_owner, table_name, partition_position",
            binds_p,
        )
        out = []
        for r in rows:
            table = tables.get((r["table_owner"], r["table_name"]), {})
            out.append(
                {
                    "schema": r["table_owner"],
                    "table": r["table_name"],
                    "partition": r["partition_name"],
                    "position": r["partition_position"],
                    "partitioning_type": (table.get("partitioning_type") or "").lower() or None,
                    "key_columns": keys.get((r["table_owner"], r["table_name"]), []),
                    "bound": r["high_value"],
                    "row_estimate": r["num_rows"],
                    "last_analyzed": r["last_analyzed"],
                    "native": {
                        "subpartitioning_type": table.get("subpartitioning_type"),
                        "subpartition_count": r["subpartition_count"],
                        "interval": table.get("interval"),
                        "tablespace": r["tablespace_name"],
                    },
                }
            )
        return out

    def _statistics(self) -> list[dict]:
        where, binds = self.scoped("owner")
        rows = self.query(
            "statistics",
            "ALL_TAB_STATISTICS",
            "SELECT owner, table_name, num_rows, blocks, avg_row_len, last_analyzed, "
            "stale_stats, stattype_locked FROM all_tab_statistics "
            f"WHERE {where} AND object_type = 'TABLE' AND table_name NOT LIKE 'BIN$%' "
            "ORDER BY owner, table_name",
            binds,
        )
        sizes = self._segment_sizes()
        return [
            {
                "schema": r["owner"],
                "table": r["table_name"],
                "row_estimate": r["num_rows"],
                "size_bytes": sizes.get((r["owner"], r["table_name"])),
                "last_analyzed": r["last_analyzed"],
                "stale": None if r["stale_stats"] is None else r["stale_stats"] == "YES",
                "native": {
                    "blocks": r["blocks"],
                    "avg_row_len": r["avg_row_len"],
                    "stattype_locked": r["stattype_locked"],
                },
            }
            for r in rows
        ]

    def _segment_sizes(self) -> dict[tuple, int]:
        where, binds = self.scoped("owner")
        sql = (
            "SELECT owner, segment_name, SUM(bytes) AS bytes FROM {view} "
            "WHERE {where} AND segment_type LIKE 'TABLE%' GROUP BY owner, segment_name"
        )
        try:
            with self.connection.cursor() as cur:
                cur.execute(sql.format(view="dba_segments", where=where), binds)
                self.sources["statistics"].append("DBA_SEGMENTS")
                return {(o, n): b for o, n, b in cur.fetchall()}
        except Exception as exc:  # noqa: BLE001
            if not errors.is_permission_error(exc):
                raise
        # USER_SEGMENTS has no owner column and covers only the account's own schema.
        self.sources["statistics"].append("USER_SEGMENTS")
        self.notes["statistics"].append(
            "DBA_SEGMENTS is not accessible; sizes are only reported for the account's own schema"
        )
        if self.session_user not in self.schemas:
            return {}
        try:
            with self.connection.cursor() as cur:
                cur.execute(
                    "SELECT segment_name, SUM(bytes) FROM user_segments "
                    "WHERE segment_type LIKE 'TABLE%' GROUP BY segment_name"
                )
                return {(self.session_user, n): b for n, b in cur.fetchall()}
        except Exception as exc:  # noqa: BLE001
            self.failed["statistics"].append("USER_SEGMENTS")
            self.result.collection_errors.append(
                {
                    "dataset": "statistics",
                    "source": "USER_SEGMENTS",
                    **errors.diagnose(exc).as_dict(),
                }
            )
            return {}

    def _source_code(self) -> list[dict]:
        out = []
        where, binds = self.scoped("owner")
        for r in self.query(
            "source_code",
            "ALL_VIEWS",
            f"SELECT owner, view_name, text FROM all_views WHERE {where} ORDER BY owner, view_name",
            binds,
        ):
            out.append(_source(r["owner"], r["view_name"], "view", "sql", r["text"]))
        for r in self.query(
            "source_code",
            "ALL_MVIEWS",
            f"SELECT owner, mview_name, query FROM all_mviews WHERE {where} "
            "ORDER BY owner, mview_name",
            binds,
        ):
            out.append(_source(r["owner"], r["mview_name"], "materialized_view", "sql", r["query"]))
        lines: dict[tuple, list[str]] = defaultdict(list)
        for r in self.query(
            "source_code",
            "ALL_SOURCE",
            f"SELECT owner, name, type, text FROM all_source WHERE {where} "
            "ORDER BY owner, name, type, line",
            binds,
        ):
            lines[(r["owner"], r["name"], r["type"])].append(r["text"] or "")
        for (owner, name, kind), text in lines.items():
            out.append(
                _source(owner, name, _OBJECT_TYPES.get(kind, "other"), "plsql", "".join(text))
            )
        self.notes["source_code"].append(
            "ALL_SOURCE shows only code the account owns or can execute; bodies of packages "
            "owned by others are not visible"
        )
        return out

    def _dependencies(self) -> list[dict]:
        where, binds = self.scoped("owner")
        rows = self.query(
            "dependencies",
            "ALL_DEPENDENCIES",
            "SELECT owner, name, type, referenced_owner, referenced_name, referenced_type, "
            f"referenced_link_name, dependency_type FROM all_dependencies WHERE {where} "
            "ORDER BY owner, name, type, referenced_owner, referenced_name",
            binds,
        )
        return [
            {
                "schema": r["owner"],
                "name": r["name"],
                "object_type": _OBJECT_TYPES.get(r["type"], "other"),
                "referenced_schema": r["referenced_owner"],
                "referenced_name": r["referenced_name"],
                "referenced_type": _OBJECT_TYPES.get(r["referenced_type"], "other"),
                "referenced_link": r["referenced_link_name"],
                "native": {
                    "type": r["type"],
                    "referenced_type": r["referenced_type"],
                    "dependency_type": r["dependency_type"],
                },
            }
            for r in rows
        ]


def _source(owner: str, name: str, object_type: str, language: str, text: str | None) -> dict:
    text = text or ""
    return {
        "schema": owner,
        "name": name,
        "object_type": object_type,
        "language": language,
        "text": text,
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "lines": text.count("\n") + (0 if text.endswith("\n") or not text else 1),
    }
