"""Oracle account permissions report.

Collects what the account was granted (roles, system and object privileges)
and, separately, what it can actually do right now (capability probes). Each
probe runs on its own, so one denied view never hides the other observations.
Probes are read-only: nothing here creates, changes or drops an object.

Observation statuses follow the design docs:

* ``supported``   - the probe ran successfully in this session.
* ``denied``      - the database refused it (missing privilege or not visible).
* ``unverified``  - not tested; may be declared by a grant but not exercised.
* ``unsupported`` - the feature is not available on this database or driver.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import errors
from .connection_test import session_identity

SUPPORTED = "supported"
DENIED = "denied"
UNVERIFIED = "unverified"
UNSUPPORTED = "unsupported"

# Catalog views an engineering account commonly needs, grouped by purpose.
METADATA_VIEWS = (
    "ALL_USERS",
    "ALL_TABLES",
    "ALL_TAB_COLUMNS",
    "ALL_CONSTRAINTS",
    "ALL_INDEXES",
    "ALL_VIEWS",
    "ALL_SOURCE",
    "ALL_DEPENDENCIES",
    "ALL_TAB_PRIVS",
    "DBA_USERS",
    "DBA_TABLES",
    "DBA_ROLE_PRIVS",
    "DBA_SYS_PRIVS",
    "DBA_TAB_PRIVS",
    "DBA_SEGMENTS",
)
MONITORING_VIEWS = (
    "V$INSTANCE",
    "V$DATABASE",
    "V$SESSION",
    "V$SQL",
    "V$PARAMETER",
    "GV$SESSION",
)

# System privileges whose presence declares a DDL capability. They are
# reported as declared and unverified; the report never runs DDL.
DDL_PRIVILEGES = {
    "create_table": ("CREATE TABLE", "CREATE ANY TABLE"),
    "create_view": ("CREATE VIEW", "CREATE ANY VIEW"),
    "create_procedure": ("CREATE PROCEDURE", "CREATE ANY PROCEDURE"),
    "alter_any_table": ("ALTER ANY TABLE",),
    "select_any_table": ("SELECT ANY TABLE", "READ ANY TABLE"),
    "select_any_dictionary": ("SELECT ANY DICTIONARY",),
}

_IDENTIFIER = re.compile(r'^(?:"[^"]+"|[A-Za-z][A-Za-z0-9_$#]*)$')
_PRIVILEGE = re.compile(r"^[A-Z][A-Z ]*[A-Z]$")


class RequirementError(ValueError):
    """A requested table or privilege is malformed."""


@dataclass(frozen=True)
class ObjectRef:
    owner: str | None
    name: str

    @classmethod
    def parse(cls, text: str) -> ObjectRef:
        parts = _split_qualified(text.strip())
        if len(parts) not in (1, 2) or not all(_IDENTIFIER.match(p) for p in parts):
            raise RequirementError(f"Not a valid object name: {text!r}. Use OWNER.NAME or NAME.")
        normalized = [p[1:-1] if p.startswith('"') else p.upper() for p in parts]
        return (
            cls(owner=normalized[0], name=normalized[1])
            if len(parts) == 2
            else cls(None, normalized[0])
        )

    def sql(self) -> str:
        quoted = '"' + self.name.replace('"', '""') + '"'
        if self.owner:
            return '"' + self.owner.replace('"', '""') + '".' + quoted
        return quoted

    def __str__(self) -> str:
        return f"{self.owner}.{self.name}" if self.owner else self.name


def _split_qualified(text: str) -> list[str]:
    parts, buf, quoted = [], "", False
    for ch in text:
        if ch == '"':
            quoted = not quoted
        if ch == "." and not quoted:
            parts.append(buf)
            buf = ""
        else:
            buf += ch
    parts.append(buf)
    return parts


def normalize_privilege(text: str) -> str:
    priv = " ".join(text.upper().split())
    if not _PRIVILEGE.match(priv):
        raise RequirementError(f"Not a valid system privilege: {text!r}.")
    return priv


@dataclass
class Observation:
    capability: str
    status: str
    target: str | None = None
    method: str = "probe"
    evidence: str | None = None
    error: errors.Diagnosis | None = None

    def as_dict(self) -> dict:
        out = {"capability": self.capability, "status": self.status, "method": self.method}
        if self.target:
            out["target"] = self.target
        if self.evidence:
            out["evidence"] = self.evidence
        if self.error:
            out["error"] = self.error.as_dict()
        return out


@dataclass
class PermissionsReport:
    identity: dict
    roles: list[dict]
    session_roles: list[str]
    system_privileges: list[dict]
    session_privileges: list[str]
    object_privileges: list[dict]
    observations: list[Observation]
    missing: list[dict] = field(default_factory=list)
    proposed_grants: list[str] = field(default_factory=list)
    collection_errors: list[dict] = field(default_factory=list)

    def counts(self) -> dict:
        totals = {SUPPORTED: 0, DENIED: 0, UNVERIFIED: 0, UNSUPPORTED: 0}
        for obs in self.observations:
            totals[obs.status] += 1
        return totals

    def as_dict(self) -> dict:
        return {
            "identity": self.identity,
            "roles": self.roles,
            "session_roles": self.session_roles,
            "system_privileges": self.system_privileges,
            "session_privileges": self.session_privileges,
            "object_privileges": self.object_privileges,
            "capabilities": [o.as_dict() for o in self.observations],
            "summary": self.counts(),
            "missing": self.missing,
            "proposed_grants": self.proposed_grants,
            "collection_errors": self.collection_errors,
        }


def collect_permissions(
    connection,
    *,
    tables: list[ObjectRef] | tuple = (),
    routines: list[ObjectRef] | tuple = (),
    required_privileges: list[str] | tuple = (),
) -> PermissionsReport:
    """Collect declared grants and run read-only capability probes."""
    collection_errors: list[dict] = []

    def query(source: str, sql: str, **binds) -> list[tuple]:
        try:
            with connection.cursor() as cur:
                cur.execute(sql, binds)
                return cur.fetchall()
        except Exception as exc:  # noqa: BLE001
            collection_errors.append({"source": source, **errors.diagnose(exc).as_dict()})
            return []

    identity = session_identity(connection)
    session_user = identity.get("session_user")

    roles = [
        {"role": r, "admin_option": a == "YES", "default_role": d == "YES"}
        for r, a, d in query(
            "USER_ROLE_PRIVS",
            "SELECT granted_role, admin_option, default_role FROM user_role_privs "
            "ORDER BY granted_role",
        )
    ]
    session_roles = [
        r for (r,) in query("SESSION_ROLES", "SELECT role FROM session_roles ORDER BY role")
    ]
    system_privileges = [
        {"privilege": p, "admin_option": a == "YES", "source": "direct"}
        for p, a in query(
            "USER_SYS_PRIVS",
            "SELECT privilege, admin_option FROM user_sys_privs ORDER BY privilege",
        )
    ]
    system_privileges += [
        {"privilege": p, "admin_option": a == "YES", "source": f"role:{r}"}
        for r, p, a in query(
            "ROLE_SYS_PRIVS",
            "SELECT role, privilege, admin_option FROM role_sys_privs ORDER BY role, privilege",
        )
    ]
    session_privileges = [
        p
        for (p,) in query("SESSION_PRIVS", "SELECT privilege FROM session_privs ORDER BY privilege")
    ]
    object_privileges = [
        {"owner": o, "object": n, "privilege": p, "grantable": g == "YES", "source": "direct"}
        for o, n, p, g in query(
            "USER_TAB_PRIVS",
            "SELECT owner, table_name, privilege, grantable FROM user_tab_privs "
            "WHERE grantee = :me ORDER BY owner, table_name, privilege",
            me=session_user,
        )
    ]
    object_privileges += [
        {"owner": o, "object": n, "privilege": p, "grantable": g == "YES", "source": f"role:{r}"}
        for r, o, n, p, g in query(
            "ROLE_TAB_PRIVS",
            "SELECT role, owner, table_name, privilege, grantable FROM role_tab_privs "
            "ORDER BY role, owner, table_name, privilege",
        )
    ]

    observations: list[Observation] = []
    for view in METADATA_VIEWS:
        observations.append(
            _probe_select(connection, "metadata_view", ObjectRef("SYS", view), str(view))
        )
    for view in MONITORING_VIEWS:
        observations.append(
            _probe_select(connection, "monitoring_view", ObjectRef("SYS", view), view)
        )

    session_priv_set = set(session_privileges)
    for capability, privs in DDL_PRIVILEGES.items():
        held = [p for p in privs if p in session_priv_set]
        observations.append(
            Observation(
                capability=capability,
                status=UNVERIFIED if held else DENIED,
                method="declared",
                evidence=(
                    f"session holds {held[0]}; not exercised"
                    if held
                    else f"session holds none of: {', '.join(privs)}"
                ),
            )
        )

    observations.append(_probe_ddl_export(connection, tables, session_user))

    missing: list[dict] = []
    proposed: list[str] = []
    for table in tables:
        obs = _probe_select(connection, "select_table", table, str(table))
        observations.append(obs)
        if obs.status != SUPPORTED:
            missing.append({"type": "object", "privilege": "SELECT", "object": str(table)})
            proposed.append(f"GRANT SELECT ON {table.sql()} TO {_quote(session_user)};")
    for routine in routines:
        obs = _probe_execute(connection, routine)
        observations.append(obs)
        if obs.status == DENIED:
            missing.append({"type": "object", "privilege": "EXECUTE", "object": str(routine)})
            proposed.append(f"GRANT EXECUTE ON {routine.sql()} TO {_quote(session_user)};")
    for priv in required_privileges:
        if priv not in session_priv_set:
            missing.append({"type": "system", "privilege": priv})
            proposed.append(f"GRANT {priv} TO {_quote(session_user)};")

    return PermissionsReport(
        identity=identity,
        roles=roles,
        session_roles=session_roles,
        system_privileges=system_privileges,
        session_privileges=session_privileges,
        object_privileges=object_privileges,
        observations=observations,
        missing=missing,
        proposed_grants=proposed,
        collection_errors=collection_errors,
    )


def _quote(name: str | None) -> str:
    return '"' + (name or "").replace('"', '""') + '"'


def _probe_select(connection, capability: str, obj: ObjectRef, label: str) -> Observation:
    # WHERE 1 = 0 checks parse-time access without reading any rows.
    sql = f"SELECT 1 FROM {obj.sql()} WHERE 1 = 0"
    try:
        with connection.cursor() as cur:
            cur.execute(sql)
            cur.fetchall()
    except Exception as exc:  # noqa: BLE001
        diagnosis = errors.diagnose(exc)
        status = DENIED if diagnosis.category == errors.PERMISSION else UNVERIFIED
        return Observation(capability, status, target=label, error=diagnosis)
    return Observation(
        capability, SUPPORTED, target=label, evidence="SELECT ... WHERE 1 = 0 succeeded"
    )


def _probe_execute(connection, routine: ObjectRef) -> Observation:
    """Check that a routine resolves and is executable, without calling it.

    ``DBMS_UTILITY.NAME_RESOLVE`` with context 1 resolves a PL/SQL name the
    way a call would, which fails when the account cannot execute it.
    """
    sql = """
    DECLARE
      l_schema VARCHAR2(128); l_part1 VARCHAR2(128); l_part2 VARCHAR2(128);
      l_dblink VARCHAR2(128); l_part1_type NUMBER; l_object NUMBER;
    BEGIN
      DBMS_UTILITY.NAME_RESOLVE(:name, 1, l_schema, l_part1, l_part2, l_dblink,
                                l_part1_type, l_object);
    END;"""
    name = f"{routine.owner}.{routine.name}" if routine.owner else routine.name
    try:
        with connection.cursor() as cur:
            cur.execute(sql, name=name)
    except Exception as exc:  # noqa: BLE001
        diagnosis = errors.diagnose(exc)
        # ORA-06564 / ORA-04047: object does not exist or is not visible.
        codes = errors.error_codes(exc)
        if diagnosis.category == errors.PERMISSION or {"ORA-06564", "ORA-04047"} & set(codes):
            return Observation("execute_routine", DENIED, target=str(routine), error=diagnosis)
        return Observation("execute_routine", UNVERIFIED, target=str(routine), error=diagnosis)
    return Observation(
        "execute_routine",
        SUPPORTED,
        target=str(routine),
        evidence="name resolved for execution; not called",
    )


def _probe_ddl_export(connection, tables, session_user: str | None) -> Observation:
    """Try DBMS_METADATA.GET_DDL on a supplied table, else on an owned table."""
    target: ObjectRef | None = next((t for t in tables if t.owner), None)
    if target is None:
        try:
            with connection.cursor() as cur:
                cur.execute("SELECT table_name FROM user_tables WHERE ROWNUM = 1")
                row = cur.fetchone()
        except Exception:  # noqa: BLE001
            row = None
        if row:
            target = ObjectRef(session_user, row[0])
    if target is None:
        return Observation(
            "ddl_export",
            UNVERIFIED,
            evidence="no table supplied with --table and the account owns none",
        )
    try:
        with connection.cursor() as cur:
            cur.execute(
                "SELECT DBMS_METADATA.GET_DDL('TABLE', :name, :owner) FROM dual",
                name=target.name,
                owner=target.owner,
            )
            ddl = cur.fetchone()[0]
            if hasattr(ddl, "read"):
                ddl = ddl.read()
    except Exception as exc:  # noqa: BLE001
        diagnosis = errors.diagnose(exc)
        status = DENIED if diagnosis.category == errors.PERMISSION else UNVERIFIED
        return Observation("ddl_export", status, target=str(target), error=diagnosis)
    return Observation(
        "ddl_export",
        SUPPORTED,
        target=str(target),
        evidence=f"DBMS_METADATA.GET_DDL returned {len(ddl or '')} characters",
    )
