"""Small helpers for strict-but-tolerant JSON decoding.

Readers tolerate additive fields within the same schema version (docs/architecture.md),
so unknown keys are ignored. Missing required fields and wrong types raise ContractError.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from debox.contracts.errors import ContractError


def require(data: dict[str, Any], key: str, kind: type | tuple[type, ...], where: str) -> Any:
    if key not in data:
        raise ContractError(f"{where}: missing required field '{key}'")
    return check(data[key], kind, f"{where}.{key}")


def optional(
    data: dict[str, Any], key: str, kind: type | tuple[type, ...], where: str, default: Any = None
) -> Any:
    if data.get(key) is None:
        return default
    return check(data[key], kind, f"{where}.{key}")


def check(value: Any, kind: type | tuple[type, ...], where: str) -> Any:
    # bool is a subclass of int; never accept it where a number is expected.
    if isinstance(value, bool) and bool not in (kind if isinstance(kind, tuple) else (kind,)):
        raise ContractError(f"{where}: expected {kind}, got bool")
    if not isinstance(value, kind):
        raise ContractError(f"{where}: expected {kind}, got {type(value).__name__}")
    return value


def as_mapping(data: Any, where: str) -> dict[str, Any]:
    return check(data, dict, where)


def parse_timestamp(value: str, where: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ContractError(f"{where}: invalid ISO-8601 timestamp {value!r}") from exc
    if parsed.tzinfo is None:
        raise ContractError(f"{where}: timestamp must include a UTC offset")
    return parsed.astimezone(UTC)


def format_timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        raise ContractError("timestamps must be timezone-aware")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def check_schema_version(data: dict[str, Any], supported: int, where: str) -> int:
    version = require(data, "schema_version", int, where)
    if version != supported:
        raise ContractError(f"{where}: unsupported schema_version {version} (expected {supported})")
    return version
