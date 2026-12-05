"""Oracle connection check.

Logs in, runs ``select 1 from dual`` and, on request, prints account info and permissions.
Self-contained: needs only this file, ``.env`` and ``pyproject.toml``. Run it with::

    uv run oracle.py            # login check
    uv run oracle.py --all      # plus account info and permissions
    uv run oracle.py --json     # machine-readable output

Exit codes: 0 ok, 1 network or other failure, 2 invalid settings, 3 login or permission
problem, 4 driver problem or a feature that needs thick mode.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import socket
import sys
from collections.abc import Mapping, MutableMapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from types import ModuleType
from typing import Any, Literal

DEFAULT_ENV = Path(__file__).with_name(".env")

_ENV_LINE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_PLACEHOLDER = re.compile(r"^<[^<>]+>$")
_CODE = re.compile(r"\b(ORA|DPY|DPI|TNS)-(\d+)")

THICK_HINT = "Set ORACLE_MODE=thick and install Oracle Instant Client (ORACLE_CLIENT_LIB_DIR)."
NETWORK_HINT = "Check the host and port, and whether a firewall or VPN blocks the connection."

# code -> (exit code, message, hint)
KNOWN_ERRORS: dict[str, tuple[int, str, str]] = {
    "ORA-01017": (
        3,
        "Wrong user name or password.",
        "Check case and special characters in .env; quote the password if it has # or spaces.",
    ),
    "ORA-28000": (3, "The account is locked.", "Ask the DBA to unlock it."),
    "ORA-28001": (3, "The password has expired.", "Ask the DBA to reset it."),
    "ORA-01045": (
        3,
        "The account lacks the CREATE SESSION privilege.",
        "Ask the DBA to grant CREATE SESSION.",
    ),
    "ORA-12514": (
        2,
        "The listener does not know this service name.",
        "Check ORACLE_SERVICE, or set ORACLE_SID if it is a SID.",
    ),
    "DPY-6001": (
        2,
        "The listener does not know this service name.",
        "Check ORACLE_SERVICE, or set ORACLE_SID if it is a SID.",
    ),
    "ORA-12505": (
        2,
        "The listener does not know this SID.",
        "Try ORACLE_SERVICE instead of ORACLE_SID.",
    ),
    "ORA-12154": (
        2,
        "The connect identifier could not be resolved.",
        "Check the alias, and set ORACLE_CONFIG_DIR to the folder with tnsnames.ora.",
    ),
    "DPY-4027": (
        2,
        "The connect identifier could not be resolved.",
        "Check the alias, and set ORACLE_CONFIG_DIR to the folder with tnsnames.ora.",
    ),
    "DPY-4026": (
        2,
        "tnsnames.ora was not found.",
        "Set ORACLE_CONFIG_DIR to the folder with tnsnames.ora.",
    ),
    "ORA-12541": (1, "No listener at this host and port.", NETWORK_HINT),
    "DPY-6005": (1, "Could not connect to the database.", NETWORK_HINT),
    "DPY-6000": (1, "The listener refused the connection.", NETWORK_HINT),
    "ORA-12170": (1, "The connection timed out.", NETWORK_HINT),
    "ORA-12543": (1, "The destination host is unreachable.", NETWORK_HINT),
    "DPY-4011": (1, "The database or network closed the connection.", NETWORK_HINT),
    "DPY-3010": (4, "This database version is too old for thin mode (needs 12.1+).", THICK_HINT),
    "DPY-3001": (
        4,
        "The server requires native network encryption or checksumming.",
        THICK_HINT,
    ),
    "DPY-3015": (
        4,
        "The account uses a 10G password verifier, which thin mode cannot use.",
        THICK_HINT + " Or ask the DBA to reset the password.",
    ),
    "DPI-1047": (
        4,
        "Oracle Client libraries were not found.",
        "Set ORACLE_CLIENT_LIB_DIR to the Instant Client folder. On Linux the folder must also "
        "be on LD_LIBRARY_PATH before Python starts (run.sh does this for a bundled client).",
    ),
}

LIBAIO_HINT = (
    "Install the system library libaio (package libaio1, or libaio1t64 on Ubuntu 24.04 and "
    "then link libaio.so.1t64 to libaio.so.1). Thick mode on Linux needs it."
)

PRIVILEGES = ("SYSDBA", "SYSOPER", "SYSBACKUP", "SYSDG", "SYSKM", "SYSRAC", "SYSASM")


class CheckError(Exception):
    """A failure with a code, an exit code and a hint. Never contains the password."""

    def __init__(self, code: str, exit_code: int, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.message = message
        self.hint = hint


def _unquote(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    return raw.split(" #", 1)[0].strip()


def load_env(path: Path, environ: MutableMapping[str, str]) -> None:
    """Read KEY=VALUE lines into ``environ``.

    Variables already set in the environment win. Within the file, a later line for the same
    key replaces an earlier one, so uncommenting a line at the end of .env takes effect.
    """
    if not path.is_file():
        return
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_LINE.match(stripped)
        if match:
            values[match.group(1)] = _unquote(match.group(2))
    for key, value in values.items():
        if key not in environ:
            environ[key] = value


@dataclass(frozen=True)
class Settings:
    user: str
    password: str
    dsn: str
    host: str | None
    port: int | None
    mode: Literal["thin", "thick"]
    client_lib_dir: str | None
    config_dir: str | None
    wallet_dir: str | None
    wallet_password: str | None
    privilege: str | None
    timeout: float


def _bad(code: str, message: str, hint: str = "") -> CheckError:
    return CheckError(code, 2, message, hint)


def _port(raw: str) -> int:
    if not raw.isdigit() or not 0 < int(raw) < 65536:
        raise _bad("BAD_PORT", "ORACLE_PORT must be a number between 1 and 65535.")
    return int(raw)


def read_settings(env: Mapping[str, str]) -> Settings:
    def get(key: str) -> str | None:
        value = (env.get(key) or "").strip()
        if _PLACEHOLDER.match(value):
            raise _bad(
                "PLACEHOLDER_SETTING", f"{key} still has its placeholder value.", "Edit .env."
            )
        return value or None

    user, password = get("ORACLE_USER"), env.get("ORACLE_PASSWORD") or None
    if password is not None and _PLACEHOLDER.match(password.strip()):
        raise _bad("PLACEHOLDER_SETTING", "ORACLE_PASSWORD still has its placeholder value.")
    dsn, host = get("ORACLE_DSN"), get("ORACLE_HOST")
    service, sid = get("ORACLE_SERVICE"), get("ORACLE_SID")
    missing = [
        key
        for key, value in (("ORACLE_USER", user), ("ORACLE_PASSWORD", password))
        if value is None
    ]
    if dsn is None and host is None:
        missing.append("ORACLE_DSN (or ORACLE_HOST)")
    if missing:
        raise _bad("MISSING_SETTING", f"Missing settings: {', '.join(missing)}.", "Edit .env.")

    port: int | None = None
    if dsn is None:
        if service and sid:
            raise _bad("SID_AND_SERVICE", "Set ORACLE_SERVICE or ORACLE_SID, not both.")
        if not (service or sid):
            raise _bad("MISSING_SETTING", "Missing settings: ORACLE_SERVICE or ORACLE_SID.")
        port = _port(get("ORACLE_PORT") or "1521")
        if service:
            dsn = f"{host}:{port}/{service}"
        else:
            dsn = (
                f"(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST={host})(PORT={port}))"
                f"(CONNECT_DATA=(SID={sid})))"
            )
    else:
        host, port = _easy_connect_endpoint(dsn)

    mode = (get("ORACLE_MODE") or "thin").lower()
    if mode not in ("thin", "thick"):
        raise _bad("BAD_MODE", "ORACLE_MODE must be thin or thick.")
    privilege = get("ORACLE_PRIVILEGE")
    if privilege and privilege.upper() not in PRIVILEGES:
        raise _bad("BAD_PRIVILEGE", f"ORACLE_PRIVILEGE must be one of {', '.join(PRIVILEGES)}.")
    raw_timeout = get("ORACLE_TIMEOUT") or "10"
    try:
        timeout = float(raw_timeout)
    except ValueError:
        raise _bad("BAD_TIMEOUT", "ORACLE_TIMEOUT must be a number of seconds.") from None
    if timeout <= 0:
        raise _bad("BAD_TIMEOUT", "ORACLE_TIMEOUT must be a number of seconds.")
    return Settings(
        user=user or "",
        password=password or "",
        dsn=dsn,
        host=host,
        port=port,
        mode=mode,  # type: ignore[arg-type]
        client_lib_dir=get("ORACLE_CLIENT_LIB_DIR"),
        config_dir=get("ORACLE_CONFIG_DIR"),
        wallet_dir=get("ORACLE_WALLET_DIR"),
        wallet_password=env.get("ORACLE_WALLET_PASSWORD") or None,
        privilege=privilege.upper() if privilege else None,
        timeout=timeout,
    )


_EASY = re.compile(r"^(?:tcps?://)?(?P<host>[^:/\s()]+)(?::(?P<port>\d+))?(?:/[^\s]*)?$")


def _easy_connect_endpoint(dsn: str) -> tuple[str | None, int | None]:
    """Host and port of an Easy Connect string; (None, None) for aliases and descriptors."""
    if "/" not in dsn and ":" not in dsn:
        return None, None  # a TNS alias
    match = _EASY.match(dsn.strip())
    if not match:
        return None, None
    return match.group("host"), int(match.group("port") or 1521)


MIN_SCRUB_LENGTH = 3  # shorter "passwords" would blank out ordinary letters


def _scrub(text: str, password: str | None) -> str:
    if password and len(password) >= MIN_SCRUB_LENGTH:
        text = text.replace(password, "***")
    return text


def classify(exc: BaseException, password: str | None) -> CheckError:
    """Turn a driver or network exception into a CheckError with a hint."""
    text = _scrub(str(exc).strip(), password)
    first = text.splitlines()[0] if text else ""
    for prefix, number in _CODE.findall(text):
        code = f"{prefix}-{number}"
        if code in KNOWN_ERRORS:
            exit_code, message, hint = KNOWN_ERRORS[code]
            if code == "DPI-1047" and "libaio" in text:
                hint = LIBAIO_HINT
            detail = re.sub(rf"^{code}:\s*", "", first)
            return CheckError(code, exit_code, f"{message} Driver says: {detail}", hint)
    codes = _CODE.findall(text)
    code = f"{codes[0][0]}-{codes[0][1]}" if codes else "UNEXPECTED"
    if codes:
        message = re.sub(rf"^{code}:\s*", "", first)
    else:
        message = f"{type(exc).__name__}: {first}" if first else type(exc).__name__
    return CheckError(code, 1, message)


# -- checks --------------------------------------------------------------------------

NOT_VISIBLE_CODES = ("ORA-00942", "ORA-01031", "ORA-04043")
OBJECT_PRIVILEGE_ROWS = 20

INFO_QUERIES: tuple[tuple[str, str], ...] = (
    ("user", "select user from dual"),
    ("session_user", "select sys_context('USERENV', 'SESSION_USER') from dual"),
    ("current_schema", "select sys_context('USERENV', 'CURRENT_SCHEMA') from dual"),
    ("container", "select sys_context('USERENV', 'CON_NAME') from dual"),
    ("service", "select sys_context('USERENV', 'SERVICE_NAME') from dual"),
    ("instance", "select sys_context('USERENV', 'INSTANCE_NAME') from dual"),
    (
        "character_set",
        "select value from nls_database_parameters where parameter = 'NLS_CHARACTERSET'",
    ),
    ("account_status", "select account_status from user_users"),
    ("expiry_date", "select expiry_date from user_users"),
    ("default_tablespace", "select default_tablespace from user_users"),
)

PERMISSION_QUERIES: tuple[tuple[str, str], ...] = (
    ("session_roles", "select role from session_roles order by role"),
    ("granted_roles", "select * from user_role_privs order by granted_role"),
    ("system_privileges", "select privilege from user_sys_privs order by privilege"),
    ("object_privilege_count", "select count(*) from user_tab_privs"),
    (
        "object_privileges",
        "select owner, table_name, privilege from user_tab_privs "
        f"order by owner, table_name, privilege fetch first {OBJECT_PRIVILEGE_ROWS} rows only",
    ),
    ("tablespace_quotas", "select tablespace_name, bytes, max_bytes from user_ts_quotas"),
)


@dataclass
class Item:
    name: str
    value: Any
    status: Literal["ok", "not visible", "error"] = "ok"


@dataclass
class Report:
    steps: list[dict[str, str]] = field(default_factory=list)
    info: list[Item] = field(default_factory=list)
    permissions: list[Item] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: CheckError | None = None

    def step(self, name: str, detail: str = "", status: str = "ok") -> None:
        self.steps.append({"name": name, "status": status, "detail": detail})


def check_tcp(host: str, port: int, timeout: float) -> None:
    """Open and close a TCP connection, so network problems show before the login."""
    try:
        socket.create_connection((host, port), timeout=timeout).close()
    except TimeoutError:
        raise CheckError("TCP_TIMEOUT", 1, f"No answer from {host}:{port}.", NETWORK_HINT) from None
    except OSError as exc:
        raise CheckError(
            "TCP_FAILED",
            1,
            f"Cannot reach {host}:{port} ({type(exc).__name__}).",
            NETWORK_HINT,
        ) from None


def _local_path(value: str | None) -> str | None:
    """Relative folders in .env are relative to this script, not the current directory."""
    if not value:
        return value
    path = Path(value).expanduser()
    return str(path if path.is_absolute() else (Path(__file__).resolve().parent / path))


def connect(settings: Settings, driver: ModuleType) -> Any:
    settings = replace(
        settings,
        client_lib_dir=_local_path(settings.client_lib_dir),
        config_dir=_local_path(settings.config_dir),
        wallet_dir=_local_path(settings.wallet_dir),
    )
    if settings.mode == "thick":
        init: dict[str, str] = {}
        if settings.client_lib_dir:
            init["lib_dir"] = settings.client_lib_dir
        if settings.config_dir:
            init["config_dir"] = settings.config_dir
        driver.init_oracle_client(**init)
    params: dict[str, Any] = {
        "user": settings.user,
        "password": settings.password,
        "dsn": settings.dsn,
        "tcp_connect_timeout": settings.timeout,
    }
    if settings.config_dir and settings.mode == "thin":
        params["config_dir"] = settings.config_dir
    if settings.wallet_dir:
        params["wallet_location"] = settings.wallet_dir
    if settings.wallet_password:
        params["wallet_password"] = settings.wallet_password
    if settings.privilege:
        params["mode"] = getattr(driver, f"AUTH_MODE_{settings.privilege}")
    return driver.connect(**params)


def _rows_value(rows: list[tuple]) -> Any:
    if len(rows) == 1 and len(rows[0]) == 1:
        return rows[0][0]
    if rows and all(len(r) == 1 for r in rows):
        return [r[0] for r in rows]
    return [list(r) for r in rows]


def _query(conn: Any, sql: str) -> list[tuple]:
    cursor = conn.cursor()
    try:
        cursor.execute(sql)
        return list(cursor.fetchall())
    finally:
        cursor.close()


def basic_check(conn: Any) -> list[Item]:
    return [
        Item("select 1 from dual", _rows_value(_query(conn, "select 1 from dual"))),
        Item("server_version", getattr(conn, "version", None)),
    ]


def _run_items(conn: Any, queries: tuple[tuple[str, str], ...], password: str) -> list[Item]:
    items = []
    for name, sql in queries:
        try:
            items.append(Item(name, _rows_value(_query(conn, sql))))
        except Exception as exc:  # noqa: BLE001 - each probe stands alone
            err = classify(exc, password)
            if any(code in str(exc) for code in NOT_VISIBLE_CODES):
                items.append(Item(name, None, "not visible"))
            else:
                items.append(Item(name, err.message, "error"))
    return items


def account_info(conn: Any, password: str = "") -> list[Item]:
    return _run_items(conn, INFO_QUERIES, password)


def permissions(conn: Any, password: str = "") -> list[Item]:
    return _run_items(conn, PERMISSION_QUERIES, password)


# -- output --------------------------------------------------------------------------


def _format_value(value: Any) -> str:
    if isinstance(value, list):
        if not value:
            return "(none)"
        return "\n      " + "\n      ".join(
            ", ".join(map(str, v)) if isinstance(v, list) else str(v) for v in value
        )
    return str(value)


def _print_human(report: Report) -> None:
    for step in report.steps:
        detail = f": {step['detail']}" if step["detail"] else ""
        print(f"[{step['status']}] {step['name']}{detail}")
    for title, items in (("Account info", report.info), ("Permissions", report.permissions)):
        if not items:
            continue
        print(f"\n{title}")
        for item in items:
            shown = item.status if item.status != "ok" else _format_value(item.value)
            if item.status == "error":
                shown = f"error: {item.value}"
            print(f"  {item.name}: {shown}")
    for warning in report.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if report.error:
        print(f"error: {report.error.code}: {report.error.message}", file=sys.stderr)
        if report.error.hint:
            print(f"hint: {report.error.hint}", file=sys.stderr)


def _print_json(report: Report, exit_code: int) -> None:
    error = report.error
    data = {
        "ok": error is None,
        "exit_code": exit_code,
        "steps": report.steps,
        "info": [asdict(i) for i in report.info],
        "permissions": [asdict(i) for i in report.permissions],
        "warnings": report.warnings,
        "error": (
            {"code": error.code, "message": error.message, "hint": error.hint} if error else None
        ),
    }
    print(json.dumps(data, indent=2, default=str))


# -- entry point ---------------------------------------------------------------------


def _flag(environ: Mapping[str, str], key: str) -> bool:
    return (environ.get(key) or "").strip().lower() in ("1", "true", "yes", "on")


def main(
    argv: list[str] | None = None,
    *,
    driver: ModuleType | None = None,
    environ: MutableMapping[str, str] | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Oracle connection check.")
    parser.add_argument("--info", action="store_true", help="print account and session info")
    parser.add_argument("--perms", action="store_true", help="print roles and privileges")
    parser.add_argument("--all", action="store_true", help="same as --info --perms")
    parser.add_argument("--json", action="store_true", help="print JSON on stdout")
    parser.add_argument(
        "--env", type=Path, help="settings file (default: .env next to this script)"
    )
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ
    load_env(args.env or DEFAULT_ENV, environ)
    show_info = args.info or args.all or _flag(environ, "SHOW_INFO")
    show_perms = args.perms or args.all or _flag(environ, "SHOW_PERMISSIONS")

    report = Report()
    password = environ.get("ORACLE_PASSWORD")
    conn = None
    try:
        settings = read_settings(environ)
        target = f"{settings.host}:{settings.port}" if settings.host else "TNS alias/descriptor"
        report.step("settings", f"{settings.user} @ {target}, {settings.mode} mode")
        if settings.host and settings.port:
            check_tcp(settings.host, settings.port, settings.timeout)
            report.step("network", f"{settings.host}:{settings.port} reachable")
        if driver is None:
            try:
                import oracledb as driver  # noqa: PLC0415 - optional until here
            except ImportError:
                raise CheckError(
                    "DRIVER_MISSING",
                    4,
                    "The oracledb driver is not installed.",
                    "Run with `uv run oracle.py`, not `python oracle.py`.",
                ) from None
        try:
            conn = connect(settings, driver)
        except Exception as exc:  # noqa: BLE001 - classified below
            raise classify(exc, password) from None
        report.step("login", f"driver {getattr(driver, '__version__', '?')}")
        warning = getattr(conn, "warning", None)
        if warning:
            report.warnings.append(_scrub(str(warning), password))
        try:
            for item in basic_check(conn):
                report.step(item.name, str(item.value))
        except Exception as exc:  # noqa: BLE001
            raise classify(exc, password) from None
        if show_info:
            report.info = account_info(conn, password or "")
        if show_perms:
            report.permissions = permissions(conn, password or "")
    except CheckError as exc:
        report.error = exc
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):  # closing is best effort
                conn.close()

    exit_code = report.error.exit_code if report.error else 0
    if args.json:
        _print_json(report, exit_code)
        if report.error:
            print(f"error: {report.error.code}: {report.error.message}", file=sys.stderr)
    else:
        _print_human(report)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
