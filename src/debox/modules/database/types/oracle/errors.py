"""Classify Oracle and python-oracledb errors into safe, actionable diagnostics."""

from __future__ import annotations

import re

from debox.modules.database.diagnostics import (
    AUTHENTICATION,
    CONFIGURATION,
    EXECUTION,
    NETWORK,
    PERMISSION,
    UNSUPPORTED,
    Diagnosis,
)

__all__ = [
    "AUTHENTICATION",
    "CONFIGURATION",
    "EXECUTION",
    "NETWORK",
    "PERMISSION",
    "UNSUPPORTED",
    "Diagnosis",
    "diagnose",
    "error_codes",
    "first_line",
    "is_permission_error",
]

_CODE = re.compile(r"\b(ORA|DPY|TNS)-(\d+)")

_RULES: dict[str, tuple[str, str]] = {
    "ORA-01017": (AUTHENTICATION, "The user name or password was rejected."),
    "ORA-28000": (AUTHENTICATION, "The account is locked."),
    "ORA-28001": (AUTHENTICATION, "The password has expired."),
    "ORA-28002": (AUTHENTICATION, "The password will expire soon."),
    "ORA-01005": (AUTHENTICATION, "No password was supplied."),
    "DPY-4001": (AUTHENTICATION, "No credentials were supplied."),
    "ORA-01045": (PERMISSION, "The account lacks the CREATE SESSION privilege."),
    "ORA-01031": (PERMISSION, "Insufficient privileges."),
    "ORA-00942": (
        PERMISSION,
        "The table or view does not exist or is not visible to this account.",
    ),
    "ORA-04043": (PERMISSION, "The object does not exist or is not visible to this account."),
    "ORA-06550": (
        PERMISSION,
        "A PL/SQL reference could not be resolved, often because of missing privileges.",
    ),
    "ORA-31603": (
        PERMISSION,
        "DBMS_METADATA could not find the object or the account cannot see it; "
        "other schemas' DDL needs SELECT_CATALOG_ROLE.",
    ),
    "ORA-12514": (CONFIGURATION, "The listener does not know the requested service name."),
    "ORA-12505": (CONFIGURATION, "The listener does not know the requested SID."),
    "ORA-12154": (CONFIGURATION, "The connect identifier could not be resolved."),
    "DPY-4027": (CONFIGURATION, "The connect identifier could not be resolved."),
    "DPY-4026": (CONFIGURATION, "The tnsnames.ora file could not be found."),
    "DPY-6001": (CONFIGURATION, "The listener does not know the requested service name."),
    "ORA-12541": (NETWORK, "No listener is running at the host and port."),
    "ORA-12543": (NETWORK, "The destination host is unreachable."),
    "ORA-12170": (NETWORK, "The connection timed out."),
    "DPY-6005": (NETWORK, "The client could not connect to the database."),
    "DPY-6000": (NETWORK, "The listener refused the connection."),
    "DPY-4011": (NETWORK, "The database or network closed the connection."),
    "DPY-4024": (EXECUTION, "The statement exceeded the call timeout and was cancelled."),
    "ORA-01013": (EXECUTION, "The statement was cancelled."),
}


def error_codes(exc: BaseException) -> list[str]:
    return [f"{p}-{n}" for p, n in _CODE.findall(str(exc))]


def first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return text.splitlines()[0] if text else type(exc).__name__


def diagnose(exc: BaseException, *, password: str | None = None) -> Diagnosis:
    """Map an exception to a category and hint, scrubbing any password text."""
    codes = error_codes(exc)
    message = first_line(exc)
    if password:
        message = message.replace(password, "***")
    # Drivers often wrap a specific server error in a generic one, such as
    # DPY-6005 around ORA-12514, so prefer ORA and TNS codes when present.
    for code in sorted(codes, key=lambda c: c.startswith("DPY")):
        if code in _RULES:
            category, hint = _RULES[code]
            return Diagnosis(code=code, category=category, message=message, hint=hint)
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return Diagnosis(code=None, category=NETWORK, message=message, hint=None)
    return Diagnosis(
        code=codes[0] if codes else None, category=EXECUTION, message=message, hint=None
    )


def is_permission_error(exc: BaseException) -> bool:
    return diagnose(exc).category == PERMISSION
