"""dataset.reconcile: do two lake tables (or two versions of one) hold the same rows?"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal

import pyarrow as pa
import pytest
from plugins.dataset.tests.dataset_helpers import error, ok, orders, write

import debox_dataset
from debox.contracts import Status
from debox.testing import inline_session
from debox_dataset import quality
from debox_dataset.configs import DatasetConfig


def reconcile(s, left="sales.a", right="sales.b", **params):
    params.setdefault("keys", ["id"])
    return s.dispatch("dataset.reconcile", left=left, right=right, **params)


def two(s, a: pa.Table, b: pa.Table) -> None:
    ok(write(s, "sales.a", a))
    ok(write(s, "sales.b", b))


def mismatches(res) -> list[tuple]:
    return [
        (tuple(m["key"].values()), m["column"], m["left_value"], m["right_value"])
        for m in res.report["mismatches"]
    ]


def accounts(balances: list[str]) -> pa.Table:
    return pa.table(
        {
            "account_id": [1, 2, 3, 4],
            "branch": ["HN", "HN", "SG", "SG"],
            "currency": ["VND", "USD", "VND", "VND"],
            "balance": pa.array([Decimal(b) for b in balances], pa.decimal128(38, 2)),
        }
    )


# -- ported from the old reconcile tests ---------------------------------------------------


def test_canonical_forms_match_and_null_is_not_empty(s):
    instant = dt.datetime(2026, 3, 29, 1, 30, tzinfo=dt.UTC)
    two(
        s,
        pa.table(
            {
                "ID": pa.array([1, 2], pa.int32()),  # upper-case names, like Oracle
                "NAME": ["Zo\u00eb", "x"],  # NFC
                "AMOUNT": pa.array([Decimal("1.5"), Decimal("2")], pa.decimal128(10, 1)),
                "AT": pa.array([instant, instant], pa.timestamp("us", tz="UTC")),
                "RATIO": [0.3, 1.0],
                "NOTE": ["", "same"],
            }
        ),
        pa.table(
            {
                "id": pa.array([1, 2], pa.int64()),
                "name": ["Zoe\u0308", "x"],  # NFD
                "amount": pa.array([Decimal("1.50"), Decimal("2.00")], pa.decimal128(12, 2)),
                "at": pa.array([instant] * 2, pa.timestamp("us", tz="UTC")),
                "ratio": [0.1 + 0.2, 1.0],  # within the float tolerance
                "note": [None, "same"],
            }
        ),
    )
    res = reconcile(s)
    e = error(res)
    assert e.code == "TABLES_DIFFER"
    assert mismatches(res) == [(("1",), "note", "", None)]
    assert res.report["summary"]["float_columns"] == "ratio"


def test_a_one_cent_change_is_localized_to_key_column_and_group(s):
    two(s, accounts(["100.00", "5.25", "7.00", "9.99"]), accounts(["100", "5.25", "7.01", "9.99"]))
    res = reconcile(s, keys=["account_id"], group_by=["branch", "currency"], measures=["balance"])
    assert error(res).code == "TABLES_DIFFER"
    assert mismatches(res) == [(("3",), "balance", "7.00", "7.01")]
    assert [(g["group"], g["difference"]) for g in res.report["groups"]] == [
        ({"branch": "SG", "currency": "VND"}, "-0.01")
    ]
    assert res.report["groups"][0]["measure"] == "balance"


def test_identical_tables_match(s):
    two(s, accounts(["1", "2", "3", "4"]), accounts(["1", "2", "3", "4"]))
    res = ok(reconcile(s, keys=["account_id"], group_by=["branch"], measures=["balance"]))
    assert res.report["matched"] is True and res.report["summary"]["matched_keys"] == 4
    assert res.report["mismatches"] == [] and res.report["groups"] == []
    assert res.metrics["matched_keys"] == 4 and res.metrics["left_rows"] == 4
    assert res.report["left"] == "sales.a" and res.report["left_version"] == 0
    assert res.report["right"] == "sales.b" and res.report["right_version"] == 0


def test_key_coverage_only_left_only_right(s):
    two(
        s,
        pa.table({"id": [1, 2, 3], "v": ["a", "b", "c"]}),
        pa.table({"id": [2, 4], "v": ["b", "e"]}),
    )
    res = reconcile(s)
    summary = res.report["summary"]
    assert (summary["only_left"], summary["only_right"], summary["matched_keys"]) == (2, 1, 1)
    assert (summary["left_rows"], summary["right_rows"]) == (3, 2)
    assert mismatches(res) == [
        (("1",), "<row>", "present", None),
        (("3",), "<row>", "present", None),
        (("4",), "<row>", None, "present"),
    ]
    assert error(res).code == "TABLES_DIFFER"


def test_float_tolerance(s):
    two(
        s,
        pa.table({"id": [1, 2], "x": [1.0, 2.0]}),
        pa.table({"id": [1, 2], "x": [1.0 + 1e-12, 2.5]}),
    )
    res = reconcile(s)
    assert mismatches(res) == [(("2",), "x", "2.0", "2.5")]
    assert ok(reconcile(s, float_tolerance=0.6)).report["matched"] is True


def test_exclude_skips_columns_that_differ_by_design(s):
    two(
        s,
        pa.table({"id": [1, 2], "v": ["a", "b"], "loaded": ["x", "x"]}),
        pa.table({"id": [1, 2], "v": ["a", "b"], "loaded": ["y", "y"]}),
    )
    assert error(reconcile(s)).code == "TABLES_DIFFER"
    res = ok(reconcile(s, exclude=["LOADED"]))
    assert res.report["summary"]["excluded_columns"] == "loaded"


def test_null_is_not_empty_string_and_names_are_case_insensitive(s):
    two(
        s,
        pa.table({"ID": [1], "Note": [None]}),
        pa.table({"id": [1], "NOTE": [""]}),
    )
    res = reconcile(s, keys=["Id"])
    assert mismatches(res) == [(("1",), "note", None, "")]


def test_decimals_at_different_scales_match(s):
    two(
        s,
        pa.table({"id": [1], "m": pa.array([Decimal("1.5")], pa.decimal128(10, 1))}),
        pa.table({"id": [1], "m": pa.array([Decimal("1.500")], pa.decimal128(12, 3))}),
    )
    ok(reconcile(s, group_by=["id"], measures=["m"]))


def test_bad_parameters(s):
    two(s, accounts(["1", "2", "3", "4"]), accounts(["1", "2", "3", "4"]))
    assert error(reconcile(s, keys=["nope"])).code == "UNKNOWN_COLUMNS"
    assert error(reconcile(s, keys=[])).code == "INVALID_PARAMS"
    assert error(reconcile(s, keys=["account_id"], group_by=["branch"])).code == "INVALID_PARAMS"
    bad = reconcile(s, keys=["account_id"], group_by=["branch"], measures=["currency"])
    assert error(bad).code == "INVALID_PARAMS"
    assert error(reconcile(s, left="sales.nope")).code == "TABLE_NOT_FOUND"


# -- the four fixes and the rest of the scope -----------------------------------------------


def test_duplicate_keys_differ(s):
    two(
        s,
        pa.table({"id": [1, 1, 2], "v": ["a", "b", "c"]}),
        pa.table({"id": [1, 1, 2], "v": ["a", "b", "c"]}),  # the same rows, a duplicate key
    )
    res = reconcile(s)
    e = error(res)
    assert e.code == "TABLES_DIFFER"
    assert "duplicate keys: 1 left, 1 right" in e.message
    assert "0 value, 0 key-only" in e.message and not res.report["mismatches"]
    assert res.report["summary"]["left_duplicate_keys"] == 1
    assert res.report["summary"]["right_duplicate_keys"] == 1
    assert res.report["duplicate_keys"] == {"left": [{"id": "1"}], "right": [{"id": "1"}]}
    assert res.report["matched"] is False


def test_same_table_two_versions(s):
    ok(write(s, "sales.orders", orders(2)))
    ok(write(s, "sales.orders", orders(3), mode="overwrite"))  # version 1 adds id 2
    res = reconcile(s, left="sales.orders@0", right="sales.orders")
    assert error(res).code == "TABLES_DIFFER"
    assert res.report["left_version"] == 0 and res.report["right_version"] == 1
    assert res.report["left"] == res.report["right"] == "sales.orders"
    assert res.report["summary"]["left_rows"] == 2 and res.report["summary"]["right_rows"] == 3
    assert res.report["summary"]["only_right"] == 1
    same = reconcile(s, left="sales.orders@1", right="sales.orders")
    assert ok(same).report["matched"] is True


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), -1.0, float("-inf")])
def test_tolerance_inf_nan_negative_refused_at_plan_time(s, bad, monkeypatch):
    two(s, orders(), orders())

    def reached(*args, **kwargs):
        raise AssertionError("the call reached the runtime")

    monkeypatch.setattr(quality.Reconcile, "on_handle", reached)  # only plan() may run
    e = error(reconcile(s, float_tolerance=bad))
    assert e.code == "INVALID_PARAMS" and "1e-9" in e.hint


def test_offset_timestamp_equals_utc(s):
    london = dt.timezone(dt.timedelta(hours=1))
    instant = dt.datetime(2026, 3, 29, 1, 30, tzinfo=dt.UTC)
    two(
        s,
        pa.table({"id": [1, 2], "at": pa.array([instant] * 2, pa.timestamp("us", tz="UTC"))}),
        pa.table(
            {
                "id": [1, 2],
                "at": pa.array(  # id 1 the same instant at +01:00, id 2 an hour later
                    [
                        instant.astimezone(london),
                        (instant + dt.timedelta(hours=1)).astimezone(london),
                    ],
                    pa.timestamp("us", tz="+01:00"),
                ),
            }
        ),
    )
    res = reconcile(s)
    assert mismatches(res) == [
        (("2",), "at", "2026-03-29T01:30:00.000000Z", "2026-03-29T02:30:00.000000Z")
    ]


def test_unknown_key_suggests_close_name(s):
    two(s, orders(), orders())
    e = error(reconcile(s, keys=["idd"]))
    assert e.code == "UNKNOWN_COLUMNS" and "idd" in e.message
    assert "`id` for `idd`" in e.hint
    ok(write(s, "sales.c", pa.table({"id": [1], "extra": [1]})))
    ok(write(s, "sales.d", pa.table({"id": [1]})))
    lacking = reconcile(s, left="sales.c", right="sales.d", group_by=["id"], measures=["extra"])
    assert error(lacking).code == "UNKNOWN_COLUMNS"  # a column only one side has


def test_report_json_safe_and_capped_at_sample_rows():
    small = DatasetConfig(sample_rows=3)
    with inline_session("u", modules=(debox_dataset.MODULE,), dataset=small) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        stamp = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC)
        left = pa.table(
            {
                "id": list(range(10)),
                "d": pa.array([Decimal("1.50")] * 10, pa.decimal128(10, 2)),
                "t": pa.array([stamp] * 10, pa.timestamp("us", "UTC")),
                "b": pa.array([b"\x01"] * 10, pa.binary()),
            }
        )
        right = left.set_column(1, "d", pa.array([Decimal("2.50")] * 10, pa.decimal128(10, 2)))
        two(s, left, right)
        res = reconcile(s, group_by=["id"], measures=["d"])
        assert error(res).code == "TABLES_DIFFER"
        assert len(res.report["mismatches"]) == 3 and len(res.report["groups"]) == 3
        assert res.report["summary"]["mismatched_values"] == 10  # counted in full
        assert res.report["summary"]["group_differences"] == 10
        json.dumps(res.report, default=dict)


def test_reconcile_classification_is_strictest_side(s):
    ok(s.dispatch("storage.create", scope="work/hr", kind="lake", classification="restricted"))
    ok(write(s, "hr.staff", pa.table({"id": [1]}), allow_classification="restricted"))
    ok(write(s, "sales.people", pa.table({"id": [1]})))
    plain = ok(reconcile(s, left="sales.people", right="sales.people"))
    assert plain.classification == "internal"
    for left, right in (("hr.staff", "sales.people"), ("sales.people", "hr.staff")):
        res = ok(reconcile(s, left=left, right=right))
        assert res.classification == "restricted"
    ok(write(s, "sales.other", pa.table({"id": [2]})))
    failed = reconcile(s, left="hr.staff", right="sales.other")
    assert failed.status is Status.FAILED and failed.classification == "restricted"


def test_differ_message_has_no_values(s):
    secret = "SECRET-VALUE-77"
    two(
        s,
        pa.table({"id": ["KEY-ONLY-LEFT", "k2", "k2", "k3"], "v": ["z", "a", "b", secret]}),
        pa.table({"id": ["KEY-ONLY-RIGHT", "k2", "k2", "k3"], "v": ["z", "a", "b", "other-77"]}),
    )
    res = reconcile(s)
    e = error(res)
    text = e.message + e.hint
    for value in (secret, "KEY-ONLY", "other-77", "k2", "k3"):
        assert value not in text
    assert any(ch.isdigit() for ch in e.message)
    assert secret in json.dumps(res.report, default=dict)  # the report holds the values, capped


def test_the_temp_tables_it_makes_are_all_named_debox(s):
    import duckdb

    from debox_dataset.types.duckdb import reconcile as sql

    con = duckdb.connect()
    try:
        con.register(sql.LEFT, pa.table({"id": [1, 2], "x": [1.0, 2.0], "m": [1, 2]}))
        con.register(sql.RIGHT, pa.table({"id": [1, 3], "x": [1.0, 2.5], "m": [1, 2]}))
        con.execute("CREATE TEMP TABLE cl AS SELECT 1 AS id")  # a user's table of that name
        got = sql.compare(
            con, keys=["id"], group_by=["id"], measures=["m"], exclude=[], tolerance=0.0, sample=5
        )
        assert got.summary["only_left"] == 1
        made = [r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()]
        assert "cl" in made and sorted(m for m in made if m != "cl") == [
            "__debox_cg",
            "__debox_cl",
            "__debox_cm",
            "__debox_cr",
        ]
    finally:
        con.close()


def test_views_do_not_clash_with_columns_named_like_them(s):
    two(
        s,
        pa.table({"id": [1], "l": [1], "r": [2], "k": ["x"], "h": ["y"]}),
        pa.table({"id": [1], "l": [1], "r": [2], "k": ["x"], "h": ["z"]}),
    )
    assert mismatches(reconcile(s)) == [(("1",), "h", "y", "z")]


def test_nan_equals_nan_and_a_float_measure_is_refused(s):
    nan = float("nan")
    two(s, pa.table({"id": [1, 2], "x": [nan, 1.0]}), pa.table({"id": [1, 2], "x": [nan, 1.0]}))
    ok(reconcile(s))
    e = error(reconcile(s, group_by=["id"], measures=["x"]))
    assert e.code == "INVALID_PARAMS" and "x" in e.message


def test_facade_reconcile_returns_the_report_and_raises_on_a_difference(s):
    import inspect

    from debox.api import Item, OperationError

    two(s, orders(2), orders(2))
    same = s.dataset.reconcile(left="sales.a", right="sales.b", keys=["id"])
    assert isinstance(same, Item) and same["matched"] is True
    assert list(inspect.signature(s.dataset.reconcile).parameters)[:3] == [
        "left",
        "right",
        "keys",
    ]
    assert "OperationError" in s.dataset.reconcile.__doc__
    ok(write(s, "sales.c", orders(2, note="y")))
    with pytest.raises(OperationError) as e:
        s.dataset.reconcile(left="sales.a", right="sales.c", keys=["id"])
    assert e.value.result.report["summary"]["mismatched_values"] == 2
    assert e.value.result.errors[0].code == "TABLES_DIFFER"


def test_cli_reconcile_exits_1_on_a_difference_and_prints_the_report(s, cli):
    two(s, accounts(["1", "2", "3", "4"]), accounts(["1", "2", "3", "5"]))
    args = ("dataset", "reconcile", "sales.a", "sales.b", "--keys", "account_id")
    code, out, err = cli(*args)
    assert code == 1 and "TABLES_DIFFER" in err and "hint:" in err
    assert "balance" in out  # the mismatch row is on stdout
    code, out, err = cli(*args, "--json")
    data = json.loads(out)
    assert code == 1 and data["errors"][0]["code"] == "TABLES_DIFFER"
    assert data["report"]["summary"]["mismatched_values"] == 1
    code, out, err = cli(*args, "--group-by", "branch", "--measures", "balance", "--json")
    assert code == 1 and json.loads(out)["report"]["summary"]["group_differences"] == 1
    code, out, err = cli("dataset", "reconcile", "sales.a", "sales.a", "--keys", "account_id")
    assert code == 0, err


def test_a_decimal_too_wide_for_the_common_scale_fails_safely_and_closes(s, monkeypatch):
    from debox_dataset.types.duckdb import engine

    huge = Decimal(10**37 + 12345)
    two(
        s,
        pa.table({"id": [1], "v": pa.array([huge], pa.decimal128(38, 0))}),
        pa.table({"id": [1], "v": pa.array([Decimal("1.5")], pa.decimal128(38, 10))}),
    )
    opened = []
    real = engine.sandboxed

    class Watched:
        def __init__(self, con):
            self.con, self.closed = con, False

        def __getattr__(self, name):
            return getattr(self.con, name)

        def close(self):
            self.closed = True
            self.con.close()

    def sandboxed(temp):
        opened.append(Watched(real(temp)))
        return opened[-1]

    monkeypatch.setattr(engine, "sandboxed", sandboxed)
    e = error(reconcile(s))
    assert e.code == "SQL_ERROR"
    assert "12345" not in e.message and "10000000" not in e.message
    assert "DECIMAL" in e.hint and "exclude" in e.hint
    assert len(opened) == 1 and opened[0].closed


def test_an_unknown_exclude_is_ignored_with_a_warning(s):
    two(s, orders(), orders())
    res = ok(reconcile(s, exclude=["nte", "id"]))  # `nte` is nowhere, `id` is the key
    (w,) = res.warnings
    assert w.code == "EXCLUDE_NOT_FOUND" and "nte" in w.message and "`note` for `nte`" in w.hint
    assert not ok(reconcile(s, exclude=["note"])).warnings


def test_a_group_on_one_side_only_is_reported_whatever_its_sum(s):
    two(
        s,
        pa.table(
            {
                "id": [1, 2],
                "branch": ["HN", "SG"],
                "m": pa.array([Decimal("1"), None], pa.decimal128(10, 0)),
            }
        ),
        pa.table(
            {
                "id": [1],
                "branch": ["HN"],
                "m": pa.array([Decimal("1")], pa.decimal128(10, 0)),
            }
        ),
    )
    res = reconcile(s, group_by=["branch"], measures=["m"])
    assert res.report["summary"]["group_differences"] == 1
    (g,) = res.report["groups"]
    assert g["group"] == {"branch": "SG"} and g["left_value"] is None and g["right_value"] is None


def test_duplicate_keys_are_capped_at_sample_rows():
    small = DatasetConfig(sample_rows=2)
    with inline_session("u", modules=(debox_dataset.MODULE,), dataset=small) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        dup = pa.table({"id": [1, 1, 2, 2, 3, 3, 4, 4], "v": list("abcdefgh")})
        two(s, dup, dup)
        res = reconcile(s)
        assert res.report["summary"]["left_duplicate_keys"] == 4
        assert len(res.report["duplicate_keys"]["left"]) == 2
        assert len(res.report["duplicate_keys"]["right"]) == 2
