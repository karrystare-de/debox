"""Oracle extract planning and the exact type policy, with a fake cursor."""

import pytest

from debox.modules.database import UnsupportedColumnsError
from debox.modules.database.types.oracle.extract import LIMIT_BIND, OracleBatchReader

oracledb = pytest.importorskip("oracledb")
pa = pytest.importorskip("pyarrow")


def col(name, type_code, precision=None, scale=None, null_ok=True):
    return (name, type_code, None, None, precision, scale, null_ok)


TABLE = [
    col("CUSTOMER_ID", oracledb.DB_TYPE_NUMBER, 10, 0, False),
    col("BALANCE", oracledb.DB_TYPE_NUMBER, 18, 2),
    col("BIG_ID", oracledb.DB_TYPE_NUMBER, 30, 0),
    col("SCORE", oracledb.DB_TYPE_NUMBER, 0, -127),
    col("TOTAL", oracledb.DB_TYPE_NUMBER, None, None),  # how SUM(x) and a * b describe
    col("WIDTH", oracledb.DB_TYPE_NUMBER, 126, -127),  # FLOAT
    col("ROUNDED", oracledb.DB_TYPE_NUMBER, 5, -2),
    col("OPENED_ON", oracledb.DB_TYPE_DATE),
    col("CREATED_AT", oracledb.DB_TYPE_TIMESTAMP_TZ, 0, 6),
    col("UPDATED_AT", oracledb.DB_TYPE_TIMESTAMP, 0, 3),
    col("NAME", oracledb.DB_TYPE_NVARCHAR),
    col("NOTE", oracledb.DB_TYPE_CLOB),
    col("PHOTO", oracledb.DB_TYPE_BLOB),
    col("RATE", oracledb.DB_TYPE_BINARY_DOUBLE),
]

BY_NAME = {d[0]: d for d in TABLE}


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def parse(self, sql):
        self.conn.parsed.append(sql)
        self.description = self.conn.description

    def execute(self, sql, binds=None):
        raise AssertionError("parse should be enough to describe")


class FakeConnection:
    def __init__(self, description, frames=()):
        self.description = description
        self.frames = list(frames)
        self.parsed = []
        self.fetched = None
        self.cancelled = False

    def cursor(self):
        return FakeCursor(self)

    def fetch_df_batches(self, sql, parameters, size, fetch_decimals, requested_schema):
        self.fetched = dict(
            sql=sql,
            parameters=parameters,
            size=size,
            fetch_decimals=fetch_decimals,
            schema=requested_schema,
        )
        yield from self.frames

    def cancel(self):
        self.cancelled = True


def plan_table(conn, **kw):
    args = dict(columns=None, exclude=[], where=None, binds={}, limit=101, options={})
    args.update(kw)
    return OracleBatchReader().plan_table(conn, "debox_owner.customers", **args)


def test_type_policy_is_exact_and_recorded_with_native_types():
    plan = plan_table(FakeConnection(TABLE))
    types = {c.name: c.type for c in plan.columns}
    assert types == {
        "CUSTOMER_ID": "int64",
        "BALANCE": "decimal128(18, 2)",
        "BIG_ID": "decimal128(30, 0)",
        "SCORE": "decimal128(38, 10)",
        "TOTAL": "decimal128(38, 10)",
        "WIDTH": "decimal128(38, 10)",
        "ROUNDED": "decimal128(7, 0)",
        "OPENED_ON": "timestamp[s]",
        "CREATED_AT": "timestamp[us, tz=UTC]",
        "UPDATED_AT": "timestamp[ms]",
        "NAME": "large_string",
        "NOTE": "large_string",
        "PHOTO": "large_binary",
        "RATE": "double",
    }
    natives = {c.name: c.native_type for c in plan.columns}
    assert natives["BALANCE"] == "NUMBER(18,2)"
    assert natives["SCORE"] == natives["TOTAL"] == natives["WIDTH"] == "NUMBER"
    assert natives["CREATED_AT"] == "TIMESTAMP_TZ(6)"
    assert [c.nullable for c in plan.columns][:2] == [False, True]
    assert [w.code for w in plan.warnings] == ["UNCONSTRAINED_NUMBER"] * 3


def test_table_sql_pushes_the_limit_and_normalizes_zoned_timestamps_to_utc():
    conn = FakeConnection(TABLE)
    plan = plan_table(conn, where="RUNDATE = :d", binds={"d": "2026-12-04"}, limit=101)
    assert conn.parsed == ['SELECT * FROM "DEBOX_OWNER"."CUSTOMERS"']
    assert 'SYS_EXTRACT_UTC("CREATED_AT") AS "CREATED_AT"' in plan.sql
    assert plan.sql.endswith(f"WHERE (RUNDATE = :d) FETCH FIRST :{LIMIT_BIND} ROWS ONLY")
    assert plan.binds == {"d": "2026-12-04", LIMIT_BIND: 101}
    assert plan.limit_pushed_down
    # The driver is asked for a naive timestamp; batches are cast to UTC afterwards.
    assert str(plan.fetch_schema.field("CREATED_AT").type) == "timestamp[us]"


def test_column_selection_is_case_insensitive_and_validated():
    plan = plan_table(FakeConnection(TABLE), columns=["customer_id", "BALANCE"])
    assert [c.name for c in plan.columns] == ["CUSTOMER_ID", "BALANCE"]
    assert plan.sql.startswith('SELECT "CUSTOMER_ID", "BALANCE" FROM')
    excluded = plan_table(FakeConnection(TABLE), exclude=["photo", "note"])
    assert "PHOTO" not in {c.name for c in excluded.columns}
    with pytest.raises(ValueError, match="No column named 'nope'"):
        plan_table(FakeConnection(TABLE), columns=["nope"])
    with pytest.raises(ValueError, match="No columns left"):
        plan_table(FakeConnection(TABLE[:1]), exclude=["customer_id"])


def test_unsupported_types_are_refused_up_front_unless_excluded():
    described = [
        *TABLE[:1],
        col("SHAPE", oracledb.DB_TYPE_OBJECT),
        col("DOC", oracledb.DB_TYPE_JSON),
    ]
    with pytest.raises(UnsupportedColumnsError) as exc:
        plan_table(FakeConnection(described))
    assert set(exc.value.columns) == {"SHAPE", "DOC"}
    plan = plan_table(FakeConnection(described), exclude=["shape", "doc"])
    assert [c.name for c in plan.columns] == ["CUSTOMER_ID"]


@pytest.mark.parametrize("table", ["a;b", "x.y.z", "1abc", ""])
def test_bad_table_names_are_invalid(table):
    with pytest.raises(ValueError):
        OracleBatchReader().plan_table(
            FakeConnection(TABLE),
            table,
            columns=None,
            exclude=[],
            where=None,
            binds={},
            limit=10,
            options={},
        )


def test_reserved_bind_and_bad_options_are_refused():
    with pytest.raises(ValueError, match="reserved"):
        plan_table(FakeConnection(TABLE), binds={LIMIT_BIND: 1})
    with pytest.raises(ValueError, match="number_as"):
        plan_table(FakeConnection(TABLE), options={"number_as": "float"})
    with pytest.raises(ValueError, match="number_scale"):
        plan_table(FakeConnection(TABLE), options={"number_scale": 50})


def test_number_as_double_is_an_explicit_lossy_choice():
    plan = plan_table(FakeConnection(TABLE), options={"number_as": "double"})
    assert {c.name: c.type for c in plan.columns}["SCORE"] == "double"
    assert {w.code for w in plan.warnings} == {"NUMBER_AS_DOUBLE"}


def test_query_mode_keeps_sql_and_warns_about_zoned_timestamps():
    described = [BY_NAME["BALANCE"], BY_NAME["CREATED_AT"]]
    plan = OracleBatchReader().plan_query(
        FakeConnection(described), "SELECT balance, created_at FROM t", binds={"x": 1}, options={}
    )
    assert plan.sql == "SELECT balance, created_at FROM t"
    assert not plan.limit_pushed_down
    assert [w.code for w in plan.warnings] == ["TZ_OFFSET_DROPPED"]
    assert {c.name: c.type for c in plan.columns}["CREATED_AT"] == "timestamp[us]"


def test_batches_request_the_planned_schema_and_cast_to_utc():
    from datetime import datetime
    from decimal import Decimal

    described = [BY_NAME["BALANCE"], BY_NAME["CREATED_AT"]]
    frame = pa.table(
        {
            "BALANCE": pa.array([Decimal("12.34")], pa.decimal128(18, 2)),
            "CREATED_AT": pa.array([datetime(2026, 3, 29, 1, 30)], pa.timestamp("us")),
        }
    )
    conn = FakeConnection(described, frames=[frame])
    reader = OracleBatchReader()
    plan = plan_table(conn)
    (batch,) = list(reader.batches(conn, plan, size=500))
    assert conn.fetched["fetch_decimals"] is True
    assert conn.fetched["schema"] == plan.fetch_schema
    assert conn.fetched["size"] == 500
    assert batch.schema == plan.schema
    assert batch.column("BALANCE")[0].as_py() == Decimal("12.34")
    assert batch.column("CREATED_AT")[0].as_py().isoformat() == "2026-03-29T01:30:00+00:00"
    reader.cancel(conn)
    assert conn.cancelled
