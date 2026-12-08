"""What the dataset plugin's tests share: a table of orders, checks on a result, and
shortcuts for the calls they make."""

from __future__ import annotations

import datetime as dt
import decimal
from pathlib import Path

import pyarrow as pa

from debox.contracts import Status


def orders(n: int = 2, note: str = "x") -> pa.Table:
    return pa.table(
        {
            "id": pa.array(range(n), pa.int64()),
            "amt": pa.array(
                [decimal.Decimal("1.50"), None][:n] + [None] * max(0, n - 2), pa.decimal128(18, 2)
            ),
            "ts": pa.array(
                [dt.datetime(2026, 12, 6, tzinfo=dt.UTC)] * n, pa.timestamp("us", "UTC")
            ),
            "note": pa.array([note] * n, pa.string()),
        }
    )


def ok(res):
    assert res.status is Status.SUCCESS, res.errors
    return res


def error(res):
    assert res.status is Status.FAILED, res.report
    (e,) = res.errors
    assert e.hint, e.code
    return e


def write(s, table, value, **params):
    return s.dispatch("dataset.write", value, table=table, **params)


def read(s, table, **params):
    return s.dispatch("dataset.fetch_all", table=table, **params)


def own(report) -> dict:
    """A write's own report: main adds the deferred writes it applied as `effects`."""
    return {k: v for k, v in report.items() if k != "effects"}


def lake_table_artifacts(s) -> list[str]:
    found = s.dispatch("artifacts.find", type="lake_table").raise_for_error()
    return sorted(a["name"] for a in found.report["artifacts"])


def lake_folder(s) -> Path:
    return Path(s.dispatch("storage.path", scope="work/sales").raise_for_error().report["path"])


def tables(s, **params) -> list[dict]:
    return [dict(row) for row in ok(s.dispatch("dataset.tables", **params)).report["tables"]]


def artifact_ids(s, status: str = "active") -> dict[str, str]:
    found = s.dispatch("artifacts.find", type="lake_table", status=status).raise_for_error()
    return {a["name"]: a["id"] for a in found.report["artifacts"]}
