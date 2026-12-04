"""The Oracle batch reader against the real driver and the disposable fixture."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from debox.modules.database.types.oracle.extract import OracleBatchReader

oracledb = pytest.importorskip("oracledb")
pa = pytest.importorskip("pyarrow")


def read_all(reader, conn, plan):
    # size=1 exercises multiple batches with a consistent schema.
    return pa.concat_tables(list(reader.batches(conn, plan, size=1)))


def plan_table(conn, table, **kw):
    args = dict(columns=None, exclude=[], where=None, binds={}, limit=101, options={})
    args.update(kw)
    return OracleBatchReader().plan_table(conn, table, **args)


def test_decimal_and_date_round_trip_exactly(connect):
    conn = connect("reader")
    reader = OracleBatchReader()
    plan = plan_table(conn, "DEBOX_OWNER.ACCOUNTS")
    table = read_all(reader, conn, plan)
    assert table.schema == plan.schema
    assert str(table.schema.field("BALANCE").type) == "decimal128(18, 2)"
    assert str(table.schema.field("ACCOUNT_ID").type) == "int64"
    rows = {r["ACCOUNT_ID"]: r for r in table.to_pylist()}
    assert rows[100]["BALANCE"] == Decimal("2500000.00")
    assert rows[101]["BALANCE"] == Decimal("1200.50")
    assert rows[100]["OPENED_ON"] == datetime(2024, 1, 15)


def test_zoned_timestamps_keep_their_instant_and_unicode_survives(connect):
    conn = connect("reader")
    reader = OracleBatchReader()
    table = read_all(reader, conn, plan_table(conn, "DEBOX_OWNER.CUSTOMERS"))
    assert str(table.schema.field("CREATED_AT").type).endswith("tz=UTC]")
    with conn.cursor() as cur:
        cur.execute("SELECT customer_id, SYS_EXTRACT_UTC(created_at) FROM debox_owner.customers")
        expected = {cid: ts.replace(tzinfo=UTC) for cid, ts in cur}
    rows = {r["CUSTOMER_ID"]: r for r in table.to_pylist()}
    assert {cid: r["CREATED_AT"] for cid, r in rows.items()} == expected
    assert rows[1]["FULL_NAME"] == "Nguyễn Văn An"
    assert rows[1]["COUNTRY_CODE"] == "VN"


def test_limit_is_pushed_down_with_binds(connect):
    conn = connect("reader")
    reader = OracleBatchReader()
    plan = plan_table(
        conn, "debox_owner.accounts", where="currency = :ccy", binds={"ccy": "GBP"}, limit=5
    )
    assert read_all(reader, conn, plan).column("ACCOUNT_ID").to_pylist() == [101]
    one = plan_table(conn, "debox_owner.accounts", limit=1)
    assert read_all(reader, conn, one).num_rows == 1


def test_query_mode_maps_unconstrained_numbers_to_fixed_scale_decimals(connect):
    conn = connect("reader")
    reader = OracleBatchReader()
    plan = reader.plan_query(
        conn,
        "SELECT customer_id, total_balance FROM debox_owner.customer_balances "
        "WHERE customer_id = :id",
        binds={"id": 2},
        options={},
    )
    assert [w.code for w in plan.warnings] == ["UNCONSTRAINED_NUMBER"]
    (row,) = read_all(reader, conn, plan).to_pylist()
    assert row["TOTAL_BALANCE"] == Decimal("1200.50")


def test_a_table_the_account_cannot_see_fails_while_planning(connect):
    with pytest.raises(oracledb.DatabaseError):
        plan_table(connect("reader"), "DEBOX_OWNER.TRANSACTIONS")
