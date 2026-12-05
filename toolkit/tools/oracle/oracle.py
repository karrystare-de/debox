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

import re
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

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
        "Set ORACLE_CLIENT_LIB_DIR to the Instant Client folder.",
    ),
}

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
    """Read KEY=VALUE lines into ``environ``; variables already set win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_LINE.match(stripped)
        if match and match.group(1) not in environ:
            environ[match.group(1)] = _unquote(match.group(2))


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


def _scrub(text: str, password: str | None) -> str:
    if password:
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
            return CheckError(code, exit_code, f"{code}: {message} ({first})", hint)
    codes = _CODE.findall(text)
    code = f"{codes[0][0]}-{codes[0][1]}" if codes else "UNEXPECTED"
    message = first if codes else f"{type(exc).__name__}: {first}" if first else type(exc).__name__
    return CheckError(code, 1, message)
