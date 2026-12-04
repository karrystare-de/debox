"""Staged Oracle connection test.

Runs configuration, DNS, TCP, TLS, driver, login and session stages in order.
Each stage records its own outcome and timing, so a failure points at the
layer that broke. Later stages are skipped once an earlier one fails, and the
password never appears in a stage result.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from . import errors
from .settings import OracleSettings

PASSED = "passed"
FAILED = "failed"
SKIPPED = "skipped"

UNICODE_PROBE = "debox ✓ Tiếng Việt · 日本語 · Ελληνικά · 🚀"


@dataclass
class Stage:
    name: str
    status: str
    duration_ms: float = 0.0
    details: dict = field(default_factory=dict)
    error: errors.Diagnosis | None = None
    reason: str | None = None

    def as_dict(self) -> dict:
        out = {"name": self.name, "status": self.status, "duration_ms": round(self.duration_ms, 2)}
        if self.details:
            out["details"] = self.details
        if self.reason:
            out["reason"] = self.reason
        if self.error:
            out["error"] = self.error.as_dict()
        return out


@dataclass
class ConnectionReport:
    stages: list[Stage]

    @property
    def ok(self) -> bool:
        return all(s.status != FAILED for s in self.stages)

    @property
    def failure(self) -> Stage | None:
        return next((s for s in self.stages if s.status == FAILED), None)

    def stage(self, name: str) -> Stage:
        return next(s for s in self.stages if s.name == name)


def _timed(name: str, fn: Callable[[], dict], password: str | None) -> Stage:
    start = time.perf_counter()
    try:
        details = fn() or {}
    except Exception as exc:  # noqa: BLE001 - every failure becomes a stage result
        return Stage(
            name,
            FAILED,
            (time.perf_counter() - start) * 1000,
            error=errors.diagnose(exc, password=password),
        )
    return Stage(name, PASSED, (time.perf_counter() - start) * 1000, details=details)


def run_connection_test(
    settings: OracleSettings, *, connect: Callable | None = None
) -> ConnectionReport:
    """Run every stage and return the report. Never raises for database errors."""
    try:
        import oracledb
    except ImportError:  # the driver is an optional extra
        oracledb = None
    if connect is None and oracledb is not None:
        connect = oracledb.connect
    endpoint = settings.endpoint
    stages: list[Stage] = []
    addresses: list[tuple] = []
    blocked = False

    def add(stage: Stage) -> None:
        nonlocal blocked
        stages.append(stage)
        if stage.status == FAILED:
            blocked = True

    def skip(name: str, reason: str) -> None:
        stages.append(Stage(name, SKIPPED, reason=reason))

    # 1. Configuration
    def configuration() -> dict:
        info = {"dsn_form": "easy_connect" if endpoint else "alias_or_descriptor"}
        if endpoint:
            info.update(
                host=endpoint.host,
                port=endpoint.port,
                service_name=endpoint.service_name,
                protocol=endpoint.protocol,
            )
        return info

    add(_timed("configuration", configuration, settings.password))

    # 2. DNS
    if endpoint is None:
        skip("dns", "The DSN is a TNS alias or descriptor; network stages run inside the driver.")
    else:

        def dns() -> dict:
            infos = socket.getaddrinfo(endpoint.host, endpoint.port, type=socket.SOCK_STREAM)
            addresses.extend(info[4] for info in infos)
            return {"addresses": sorted({a[0] for a in addresses})}

        add(_timed("dns", dns, settings.password))

    # 3. TCP
    if endpoint is None:
        skip("tcp", "The DSN is a TNS alias or descriptor.")
    elif blocked:
        skip("tcp", "An earlier stage failed.")
    else:

        def tcp() -> dict:
            with socket.create_connection(
                (endpoint.host, endpoint.port), timeout=settings.connect_timeout
            ) as sock:
                peer = sock.getpeername()
            return {"peer": f"{peer[0]}:{peer[1]}"}

        add(_timed("tcp", tcp, settings.password))

    # 4. TLS
    if endpoint is None or endpoint.protocol != "tcps":
        skip("tls", "The connection does not use TCPS.")
    elif blocked:
        skip("tls", "An earlier stage failed.")
    else:

        def tls() -> dict:
            context = ssl.create_default_context()
            with (
                socket.create_connection(
                    (endpoint.host, endpoint.port), timeout=settings.connect_timeout
                ) as raw,
                context.wrap_socket(raw, server_hostname=endpoint.host) as sock,
            ):
                cert = sock.getpeercert() or {}
                info = {"tls_version": sock.version(), "cipher": sock.cipher()[0]}
            if cert:
                info["subject"] = dict(x[0] for x in cert.get("subject", ()))
                info["not_after"] = cert.get("notAfter")
            return info

        add(_timed("tls", tls, settings.password))

    # 5. Driver
    if oracledb is None:
        add(
            Stage(
                "driver",
                FAILED,
                error=errors.Diagnosis(
                    code=None,
                    category=errors.UNSUPPORTED,
                    message="python-oracledb is not installed.",
                    hint="Install it with `uv sync --extra oracle`.",
                ),
            )
        )
    else:

        def driver() -> dict:
            return {
                "driver": "python-oracledb",
                "version": oracledb.__version__,
                "mode": _driver_mode(oracledb),
            }

        add(_timed("driver", driver, settings.password))

    # 6. Login
    connection = None
    if blocked:
        skip("login", "An earlier stage failed.")
    else:

        def login() -> dict:
            nonlocal connection
            connection = connect(**settings.connect_params())
            return {"server_version": connection.version}

        add(_timed("login", login, settings.password))

    # 7-9. Session identity, round trip, time zone and Unicode
    session_stages = ("session", "round_trip", "timezone", "unicode")
    if connection is None:
        for name in session_stages:
            skip(name, "Login did not succeed.")
        return ConnectionReport(stages)

    try:
        add(_timed("session", lambda: _session_identity(connection), settings.password))
        add(_timed("round_trip", lambda: _round_trip(connection), settings.password))
        add(_timed("timezone", lambda: _timezone(connection), settings.password))
        add(_timed("unicode", lambda: _unicode(connection), settings.password))
    finally:
        with contextlib.suppress(Exception):
            connection.close()
    return ConnectionReport(stages)


def _driver_mode(oracledb) -> str:
    try:
        return "thin" if oracledb.is_thin_mode() else "thick"
    except Exception:  # noqa: BLE001
        return "unknown"


_IDENTITY_SQL = """
SELECT SYS_CONTEXT('USERENV', 'SESSION_USER'),
       SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA'),
       SYS_CONTEXT('USERENV', 'DB_NAME'),
       SYS_CONTEXT('USERENV', 'CON_NAME'),
       SYS_CONTEXT('USERENV', 'SERVICE_NAME'),
       SYS_CONTEXT('USERENV', 'INSTANCE_NAME'),
       SYS_CONTEXT('USERENV', 'AUTHENTICATION_METHOD'),
       SYS_CONTEXT('USERENV', 'NETWORK_PROTOCOL')
FROM dual
"""


def session_identity(connection) -> dict:
    with connection.cursor() as cur:
        cur.execute(_IDENTITY_SQL)
        row = cur.fetchone()
    keys = (
        "session_user",
        "current_schema",
        "db_name",
        "container",
        "service_name",
        "instance_name",
        "authentication_method",
        "network_protocol",
    )
    identity = dict(zip(keys, row, strict=True))
    identity["server_version"] = connection.version
    return {k: v for k, v in identity.items() if v is not None}


_session_identity = session_identity


def _round_trip(connection, samples: int = 3) -> dict:
    timings = []
    with connection.cursor() as cur:
        for _ in range(samples):
            start = time.perf_counter()
            cur.execute("SELECT 1 FROM dual")
            cur.fetchone()
            timings.append((time.perf_counter() - start) * 1000)
    return {"samples": samples, "min_ms": round(min(timings), 2), "max_ms": round(max(timings), 2)}


def _timezone(connection) -> dict:
    with connection.cursor() as cur:
        cur.execute(
            "SELECT DBTIMEZONE, SESSIONTIMEZONE, "
            "SYS_EXTRACT_UTC(SYSTIMESTAMP) FROM dual"
        )
        db_tz, session_tz, server_utc = cur.fetchone()
    client_utc = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    skew = (server_utc - client_utc).total_seconds()
    return {
        "database_time_zone": db_tz,
        "session_time_zone": session_tz,
        "client_time_zone": dt.datetime.now().astimezone().tzname(),
        "server_clock_skew_seconds": round(skew, 1),
    }


def _unicode(connection) -> dict:
    with connection.cursor() as cur:
        cur.execute(
            "SELECT :probe, TO_NCHAR(:probe), "
            "(SELECT value FROM nls_database_parameters "
            "WHERE parameter = 'NLS_CHARACTERSET'), "
            "(SELECT value FROM nls_database_parameters "
            "WHERE parameter = 'NLS_NCHAR_CHARACTERSET') "
            "FROM dual",
            probe=UNICODE_PROBE,
        )
        varchar_value, nchar_value, charset, ncharset = cur.fetchone()
    result = {
        "database_character_set": charset,
        "national_character_set": ncharset,
        "varchar_round_trip": varchar_value == UNICODE_PROBE,
        "nvarchar_round_trip": nchar_value == UNICODE_PROBE,
    }
    if not result["nvarchar_round_trip"]:
        raise UnicodeError("NVARCHAR round trip changed the probe text.")
    return result
