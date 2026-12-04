"""Oracle batch reader: bounded, exact-typed extracts as Arrow batches.

The driver's DataFrame fetch (python-oracledb >= 3.4) is given an explicit Arrow
schema, because its defaults lose precision: an unconstrained or scaled ``NUMBER``
becomes a float unless decimals are requested, and ``TIMESTAMP WITH TIME ZONE``
loses its offset. The type policy (docs/plans, task 1.3) is decided per column from
the statement's description, before any row is fetched, and recorded in the plan's
columns so it lands in the dataset manifest.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

from debox.contracts import ColumnSchema, ErrorCategory, Issue
from debox.modules.database.adapter import ExtractPlan, UnsupportedColumnsError
from debox.runtime import HandlerError

from .permissions import ObjectRef, RequirementError

LIMIT_BIND = "debox_limit"
# Oracle describes CAST(x AS NUMBER) and FLOAT with scale -127, and expressions such as
# SUM(x) or a * b with no precision or scale at all (None). Both are unconstrained.
UNCONSTRAINED_SCALE = -127
DEFAULT_NUMBER_SCALE = 10
NUMBER_AS = frozenset({"decimal", "double"})


class OracleBatchReader:
    def plan_table(
        self,
        connection: Any,
        table: str,
        *,
        columns: list[str] | None,
        exclude: list[str],
        where: str | None,
        binds: Mapping[str, Any],
        limit: int,
        options: Mapping[str, Any],
    ) -> ExtractPlan:
        pa = _pyarrow()
        try:
            ref = ObjectRef.parse(table)
        except RequirementError as exc:
            raise ValueError(str(exc)) from exc
        if LIMIT_BIND in binds:
            raise ValueError(f"The bind name {LIMIT_BIND!r} is reserved.")
        number_as, number_scale = _number_options(options)
        _apply_call_timeout(connection, options)
        described = _describe(connection, f"SELECT * FROM {ref.sql()}", {})
        selected = _select(described, columns, exclude)

        select_list, fields, schema_cols, warnings, unsupported = [], [], [], [], {}
        for d in selected:
            name, quoted = d[0], _quote(d[0])
            mapped = _map(pa, d, number_as, number_scale)
            if mapped is None:
                unsupported[name] = _native(d)
                continue
            fetch_type, final_type, warning = mapped
            if _is_zoned_timestamp(d[1]):
                # Normalize to UTC in the database so the instant survives the fetch.
                select_list.append(f"SYS_EXTRACT_UTC({quoted}) AS {quoted}")
                final_type = pa.timestamp(fetch_type.unit, tz="UTC")
            else:
                select_list.append(quoted)
            if warning:
                warnings.append(Issue(warning, f"{name}: {_WARNINGS[warning]}"))
            fields.append((name, fetch_type, final_type))
            schema_cols.append(ColumnSchema(name, str(final_type), _native(d), bool(d[6])))
        if unsupported:
            raise UnsupportedColumnsError(unsupported)

        sql = f"SELECT {', '.join(select_list)} FROM {ref.sql()}"
        if where:
            sql += f" WHERE ({where})"  # trusted operator input; values still go through binds
        sql += f" FETCH FIRST :{LIMIT_BIND} ROWS ONLY"  # Oracle 12c+
        return _plan(pa, sql, {**binds, LIMIT_BIND: limit}, fields, schema_cols, warnings, True)

    def plan_query(
        self, connection: Any, sql: str, *, binds: Mapping[str, Any], options: Mapping[str, Any]
    ) -> ExtractPlan:
        pa = _pyarrow()
        number_as, number_scale = _number_options(options)
        _apply_call_timeout(connection, options)
        fields, schema_cols, warnings, unsupported = [], [], [], {}
        for d in _describe(connection, sql, binds):
            mapped = _map(pa, d, number_as, number_scale)
            if mapped is None:
                unsupported[d[0]] = _native(d)
                continue
            fetch_type, final_type, warning = mapped
            if _is_zoned_timestamp(d[1]):
                warning = "TZ_OFFSET_DROPPED"
            if warning:
                warnings.append(Issue(warning, f"{d[0]}: {_WARNINGS[warning]}"))
            fields.append((d[0], fetch_type, final_type))
            schema_cols.append(ColumnSchema(d[0], str(final_type), _native(d), bool(d[6])))
        if unsupported:
            raise UnsupportedColumnsError(unsupported)
        return _plan(pa, sql, dict(binds), fields, schema_cols, warnings, False)

    def batches(self, connection: Any, plan: ExtractPlan, size: int) -> Iterator[Any]:
        pa = _pyarrow()
        for frame in connection.fetch_df_batches(
            plan.sql,
            parameters=dict(plan.binds),
            size=size,
            fetch_decimals=True,
            requested_schema=plan.fetch_schema,
        ):
            yield _to_table(pa, frame).cast(plan.schema)

    def cancel(self, connection: Any) -> None:
        connection.cancel()


_WARNINGS = {
    "UNCONSTRAINED_NUMBER": "NUMBER without precision is extracted as a fixed-scale decimal; "
    "values that do not fit the scale fail rather than round.",
    "NUMBER_AS_DOUBLE": "NUMBER is extracted as a double by request; precision may be lost.",
    "TZ_OFFSET_DROPPED": "the time zone offset is lost in query mode; select "
    "SYS_EXTRACT_UTC(column) to keep the instant.",
}


def _plan(pa, sql, binds, fields, schema_cols, warnings, pushed) -> ExtractPlan:
    fetch = pa.schema([(n, f) for n, f, _ in fields])
    final = pa.schema([(n, t) for n, _, t in fields])
    return ExtractPlan(
        sql=sql,
        binds=binds,
        columns=tuple(schema_cols),
        schema=final,
        fetch_schema=fetch,
        warnings=tuple(warnings),
        limit_pushed_down=pushed,
    )


def _map(pa, d, number_as: str, number_scale: int):
    """(type requested from the driver, final type, warning code) or None if unsupported."""
    import oracledb

    type_code, precision, scale = d[1], d[4] or 0, d[5]
    if type_code is oracledb.DB_TYPE_NUMBER:
        if scale is None or scale == UNCONSTRAINED_SCALE:
            if number_as == "double":
                return pa.float64(), pa.float64(), "NUMBER_AS_DOUBLE"
            t = pa.decimal128(38, number_scale)
            return t, t, "UNCONSTRAINED_NUMBER"
        scale = scale or 0
        precision = precision or 38
        if scale < 0:  # NUMBER(p,-s): integers rounded to 10^s
            t = pa.decimal128(min(38, precision - scale), 0)
        elif scale == 0 and precision <= 18:
            t = pa.int64()
        else:
            t = pa.decimal128(precision, scale)
        return t, t, None
    if type_code is oracledb.DB_TYPE_BINARY_DOUBLE:
        return pa.float64(), pa.float64(), None
    if type_code is oracledb.DB_TYPE_BINARY_FLOAT:
        return pa.float32(), pa.float32(), None
    if type_code is oracledb.DB_TYPE_DATE:
        return pa.timestamp("s"), pa.timestamp("s"), None
    if type_code in (
        oracledb.DB_TYPE_TIMESTAMP,
        oracledb.DB_TYPE_TIMESTAMP_TZ,
        oracledb.DB_TYPE_TIMESTAMP_LTZ,
    ):
        t = pa.timestamp(_unit(scale))
        return t, t, None
    if type_code in _string_types(oracledb):
        return pa.large_string(), pa.large_string(), None
    if type_code in (oracledb.DB_TYPE_RAW, oracledb.DB_TYPE_BLOB):
        return pa.large_binary(), pa.large_binary(), None
    if type_code is getattr(oracledb, "DB_TYPE_BOOLEAN", None):
        return pa.bool_(), pa.bool_(), None
    return None


def _string_types(oracledb) -> tuple:
    return (
        oracledb.DB_TYPE_VARCHAR,
        oracledb.DB_TYPE_NVARCHAR,
        oracledb.DB_TYPE_CHAR,
        oracledb.DB_TYPE_NCHAR,
        oracledb.DB_TYPE_CLOB,
        oracledb.DB_TYPE_NCLOB,
    )


def _is_zoned_timestamp(type_code: Any) -> bool:
    import oracledb

    return type_code in (oracledb.DB_TYPE_TIMESTAMP_TZ, oracledb.DB_TYPE_TIMESTAMP_LTZ)


def _unit(fractional_digits: int | None) -> str:
    if fractional_digits is None:
        return "us"
    if fractional_digits == 0:
        return "s"
    if fractional_digits <= 3:
        return "ms"
    if fractional_digits <= 6:
        return "us"
    return "ns"


def _native(d) -> str:
    name = getattr(d[1], "name", str(d[1])).removeprefix("DB_TYPE_")
    precision, scale = d[4], d[5]
    if name == "NUMBER" and scale not in (None, UNCONSTRAINED_SCALE) and precision:
        return f"NUMBER({precision},{scale or 0})"
    if name.startswith("TIMESTAMP") and scale is not None:
        return f"{name}({scale})"
    return name


def _describe(connection: Any, sql: str, binds: Mapping[str, Any]) -> list[tuple]:
    """Column descriptions without fetching rows."""
    with connection.cursor() as cur:
        cur.parse(sql)
        if cur.description:
            return list(cur.description)
        # Fallback for drivers that do not describe on parse: a query that returns nothing.
        cur.execute(f"SELECT * FROM ({sql}) WHERE 1 = 0", dict(binds))
        return list(cur.description or [])


def _select(described: list[tuple], columns: list[str] | None, exclude: list[str]) -> list[tuple]:
    by_name = {d[0]: d for d in described}

    def resolve(name: str) -> str:
        for candidate in (name, name.upper()):
            if candidate in by_name:
                return candidate
        raise ValueError(f"No column named {name!r} in the table.")

    wanted = [resolve(c) for c in columns] if columns else list(by_name)
    dropped = {resolve(c) for c in exclude}
    chosen = [by_name[n] for n in wanted if n not in dropped]
    if not chosen:
        raise ValueError("No columns left to extract.")
    return chosen


def _number_options(options: Mapping[str, Any]) -> tuple[str, int]:
    number_as = options.get("number_as", "decimal")
    if number_as not in NUMBER_AS:
        raise ValueError("number_as must be 'decimal' or 'double'.")
    scale = options.get("number_scale", DEFAULT_NUMBER_SCALE)
    if not isinstance(scale, int) or not 0 <= scale <= 38:
        raise ValueError("number_scale must be an integer from 0 to 38.")
    return number_as, scale


def _apply_call_timeout(connection: Any, options: Mapping[str, Any]) -> None:
    seconds = options.get("call_timeout")
    if seconds is None:
        return
    if isinstance(seconds, bool) or not isinstance(seconds, int | float) or seconds <= 0:
        raise ValueError("call_timeout must be a positive number of seconds.")
    connection.call_timeout = int(seconds * 1000)  # per round trip, in milliseconds


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _to_table(pa, frame: Any) -> Any:
    try:
        return pa.table(frame)  # Arrow PyCapsule interface
    except TypeError:  # older drivers without the capsule interface
        return pa.Table.from_arrays(frame.column_arrays(), names=frame.column_names())


def _pyarrow():
    try:
        import pyarrow
    except ImportError as exc:
        raise HandlerError(
            ErrorCategory.UNSUPPORTED,
            "DRIVER_MISSING",
            "Extracts need pyarrow: install the 'data' extra (uv sync --extra data).",
        ) from exc
    return pyarrow
