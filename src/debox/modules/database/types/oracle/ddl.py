"""Oracle DDL export through DBMS_METADATA.

``GET_DDL`` on another schema's objects needs SELECT_CATALOG_ROLE (or ownership);
without it Oracle answers ORA-31603 as if the object did not exist.
"""

from __future__ import annotations

from typing import Any

from debox.modules.database.adapter import DdlObject

from .catalog import OracleCatalogCollector

# ALL_OBJECTS type -> DBMS_METADATA type, in creation order for unrelated objects.
# PACKAGE and TYPE map to their spec only: GET_DDL('PACKAGE') returns the body too.
_TYPES = {
    "SEQUENCE": "SEQUENCE",
    "TYPE": "TYPE_SPEC",
    "TABLE": "TABLE",
    "INDEX": "INDEX",
    "VIEW": "VIEW",
    "MATERIALIZED VIEW": "MATERIALIZED_VIEW",
    "FUNCTION": "FUNCTION",
    "PROCEDURE": "PROCEDURE",
    "PACKAGE": "PACKAGE_SPEC",
    "TYPE BODY": "TYPE_BODY",
    "PACKAGE BODY": "PACKAGE_BODY",
    "TRIGGER": "TRIGGER",
    "SYNONYM": "SYNONYM",
}
_RANK = {t: i for i, t in enumerate(_TYPES.values())}

_VISIBLE_SCHEMAS = (
    "SELECT u.username FROM all_users u WHERE u.oracle_maintained = 'N' "
    "AND EXISTS (SELECT 1 FROM all_objects o WHERE o.owner = u.username) ORDER BY u.username"
)


class OracleDdlExporter:
    def parse_schemas(self, schemas: list[str]) -> tuple[str, ...]:
        return OracleCatalogCollector().parse_schemas(schemas)

    def list_objects(
        self, connection: Any, schemas: tuple[str, ...]
    ) -> tuple[list[DdlObject], list[tuple[DdlObject, DdlObject]]]:
        with connection.cursor() as cur:
            cur.callproc(
                "DBMS_METADATA.SET_TRANSFORM_PARAM",
                [-1, "SQLTERMINATOR", True],  # -1 is DBMS_METADATA.SESSION_TRANSFORM
            )
            if not schemas:
                cur.execute(_VISIBLE_SCHEMAS)
                schemas = tuple(r[0] for r in cur)
            if not schemas:
                return [], []
            binds = {f"s{i}": s for i, s in enumerate(schemas)}
            owners = ", ".join(f":{k}" for k in binds)
            types = ", ".join(f"'{t}'" for t in _TYPES)
            cur.execute(
                "SELECT o.owner, o.object_type, o.object_name FROM all_objects o "
                f"WHERE o.owner IN ({owners}) AND o.object_type IN ({types}) "
                "AND o.generated = 'N' AND o.secondary = 'N' "
                "AND o.object_name NOT LIKE 'BIN$%' "
                # Indexes behind constraints come with their table's DDL.
                "AND NOT (o.object_type = 'INDEX' AND EXISTS (SELECT 1 FROM all_constraints c "
                "WHERE c.owner = o.owner AND c.index_name = o.object_name)) "
                # A materialized view's container table comes with the view.
                "AND NOT (o.object_type = 'TABLE' AND EXISTS (SELECT 1 FROM all_mviews m "
                "WHERE m.owner = o.owner AND m.mview_name = o.object_name))",
                binds,
            )
            objects = {(o, t, n): _object(o, t, n) for o, t, n in cur}
            cur.execute(
                "SELECT owner, type, name, referenced_owner, referenced_type, referenced_name "
                f"FROM all_dependencies WHERE owner IN ({owners}) "
                "AND referenced_link_name IS NULL "
                "UNION ALL SELECT owner, 'INDEX', index_name, table_owner, 'TABLE', table_name "
                f"FROM all_indexes WHERE owner IN ({owners}) "
                # Foreign keys are not in ALL_DEPENDENCIES; the parent table goes first.
                "UNION ALL SELECT c.owner, 'TABLE', c.table_name, p.owner, 'TABLE', p.table_name "
                "FROM all_constraints c JOIN all_constraints p "
                "ON p.owner = c.r_owner AND p.constraint_name = c.r_constraint_name "
                f"WHERE c.constraint_type = 'R' AND c.owner IN ({owners})",
                binds,
            )
            edges = [
                (objects[(o, t, n)], objects[(ro, rt, rn)])
                for o, t, n, ro, rt, rn in cur
                if (o, t, n) in objects and (ro, rt, rn) in objects
            ]
        return list(objects.values()), edges

    def ddl(self, connection: Any, obj: DdlObject) -> str:
        with connection.cursor() as cur:
            cur.execute(
                "SELECT DBMS_METADATA.GET_DDL(:t, :n, :o) FROM dual",
                t=obj.object_type,
                n=obj.name,
                o=obj.schema,
            )
            (lob,) = cur.fetchone()
        return (lob.read() if hasattr(lob, "read") else lob).strip() + "\n"


def _object(owner: str, oracle_type: str, name: str) -> DdlObject:
    kind = _TYPES[oracle_type]
    return DdlObject(owner, kind, name, _RANK[kind])
