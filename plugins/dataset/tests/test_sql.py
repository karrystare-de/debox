"""SQL over lake tables: `dataset.fetch_*(sql=...)`, through the Dispatcher.

One SELECT runs over every active lake's tables, each a view "<alias>"."<table>", on a DuckDB
connection of the call's own, locked in by debox.core.sql's sandbox. The result is as strict
as the strictest lake the query can see (fail-closed).
"""

from __future__ import annotations

import os
import sqlite3
import tomllib
from pathlib import Path

import pyarrow as pa
import pytest
from plugins.dataset.tests.dataset_helpers import (
    error,
    lake_folder,
    lake_table_artifacts,
    ok,
    orders,
    read,
    write,
)

from debox.contracts import Status
from debox.core.errors import ErrorCategory
from debox.core.params import describe
from debox.core.sql import sandbox_statements
from debox.dispatch import Planner
from debox_dataset import handlers

SENTINEL = "ROW-SENTINEL-7d3f"
VERBS = ("dataset.fetch_one", "dataset.fetch_many", "dataset.fetch_all")


def sql(s, query: str, **params):
    return s.dispatch("dataset.fetch_all", sql=query, **params)


def customers(*names: str) -> pa.Table:
    return pa.table({"id": pa.array(range(len(names)), pa.int64()), "name": list(names)})


@pytest.fixture
def lakes(s):
    """`sales` (work/sales, internal) with orders, and `crm` (confidential) with customer."""
    ok(write(s, "sales.orders", orders(2)))
    ok(s.dispatch("storage.create", scope="crm", kind="lake", classification="confidential"))
    ok(write(s, "crm.customer", customers("An", "Bình")))
    return s


@pytest.fixture
def plan_only(monkeypatch):
    """Call it to make reaching the runtime fail the call: a refusal seen after that came
    from plan(), before any runtime ran."""

    def ran(*args, **kwargs):
        raise AssertionError("the call reached the runtime")

    return lambda: monkeypatch.setattr(handlers.Rows, "batches", ran)


def test_table_and_sql_together_refused(lakes, plan_only):
    plan_only()
    for verb in VERBS:
        for params, says in (
            ({"table": "sales.orders", "sql": "SELECT 1"}, "not both"),
            ({}, "a table or an SQL query"),
        ):
            e = error(lakes.dispatch(verb, **params))
            assert (e.code, e.category) == ("TABLE_OR_SQL", ErrorCategory.INVALID_INPUT), verb
            assert says in e.message and "table=" in e.hint and "sql=" in e.hint
        for blank in ("", "  \n"):
            e = error(lakes.dispatch(verb, sql=blank))
            assert (e.code, e.message) == ("INVALID_PARAMS", "`sql` is empty"), verb
            assert "SELECT" in e.hint


def test_sql_plans_one_lake_list_and_a_read_path_per_active_lake(lakes):
    ok(lakes.dispatch("storage.create", scope="old", kind="lake"))
    ok(lakes.dispatch("storage.mark", scope="old", status="archived"))
    handler = lakes.dispatcher.handler_for("dataset.fetch_all")
    planner = Planner.for_explain(lakes.dispatcher._context_for("dataset"))
    plan = planner.plan(handler, handler.params_cls(sql="SELECT 1"))
    calls = [a.call for a in plan.answers]
    (listed,) = [c.params for c in calls if c.operation == "storage.list"]
    assert listed["kind"] == "lake"
    paths = [c.params for c in calls if c.operation == "storage.path"]
    assert sorted(p["scope"] for p in paths) == ["crm", "work/sales"]  # not the archived one
    assert all((p["relative"], p["write"]) == ("", False) for p in paths)  # each lake's folder
    assert {c.operation for c in calls} == {"storage.list", "storage.path"}  # no scratch


def test_sql_help_names_the_views_and_utc(s):
    params = s.dispatcher.handler_for("dataset.fetch_all").params_cls
    (field,) = [f for f in describe(params) if f.name == "sql"]
    assert '"alias"."table"' in field.help and "UTC" in field.help and "SELECT" in field.help
    assert "every active lake's tables" in field.help  # an archived lake is not visible
    (table,) = [f for f in describe(params) if f.name == "table"]
    assert table.positional and not table.required


def test_single_select_enforced(lakes):
    for query in (
        "INSERT INTO sales.orders SELECT * FROM sales.orders",
        "CREATE TABLE t AS SELECT 1",
        "DROP VIEW sales.orders",
        "PRAGMA version",
        "SET threads = 1",
        "CALL pragma_version()",
        "SELECT 1; SELECT 2",
        # the multi-statement exploit (#104): replace a view between two harmless SELECTs
        "SELECT 1; CREATE OR REPLACE VIEW sales.orders AS SELECT 666 AS id; SELECT 1",
        "-- only a comment",
        "EXPLAIN SELECT * FROM sales.orders",
        "PIVOT sales.orders ON id USING count(*)",  # DuckDB finds the values first: MULTI
    ):
        for verb in VERBS:
            res = lakes.dispatch(verb, sql=query)
            e = error(res)
            assert (e.code, e.category) == ("READ_ONLY_SQL", ErrorCategory.INVALID_INPUT), query
            assert "one SELECT" in e.hint and res.value is None
            assert ("IN (" in e.hint) == query.startswith("PIVOT"), query
    # #104 as first found: a query meant to be wrapped in SELECT ... FROM (<sql>)
    wrapped = (
        "SELECT * FROM data WHERE false); CREATE OR REPLACE VIEW sales.orders AS "
        "SELECT 666 AS id; SELECT * FROM (SELECT 1 WHERE false"
    )
    e = error(sql(lakes, wrapped))
    assert e.code == "SQL_ERROR" and e.message.startswith("Parser Error")
    back = ok(sql(lakes, "SELECT max(id) AS m FROM sales.orders")).value
    assert back.to_pylist() == [{"m": 1}]  # the view is the table's, as before
    for query in (
        "SELECT 1;",
        "WITH t AS (SELECT id FROM sales.orders) SELECT count(*) AS n FROM t",
        "FROM sales.orders SELECT id",
        "PIVOT sales.orders ON id IN (0, 1) USING count(*)",  # its values listed: a SELECT
    ):
        assert ok(sql(lakes, query)).value.num_rows >= 1, query


def test_join_across_two_lakes(lakes):
    out = ok(
        sql(
            lakes,
            "SELECT o.id, c.name FROM sales.orders o JOIN crm.customer c USING (id) ORDER BY o.id",
        )
    )
    assert out.value.to_pylist() == [{"id": 0, "name": "An"}, {"id": 1, "name": "Bình"}]
    assert dict(out.report) == {
        "versions": {"crm.customer": 0, "sales.orders": 0},
        "strictest_lake": "crm",
    }
    assert out.classification == "confidential"
    quoted = ok(sql(lakes, 'SELECT count(*) AS n FROM "crm"."customer"')).value
    assert quoted.to_pylist() == [{"n": 2}]


def test_result_classification_strictest(lakes):
    """Fail-closed: the level of every lake the query can see, even for SELECT 1."""
    for query in ("SELECT id FROM sales.orders", "SELECT 1 AS x"):
        assert ok(sql(lakes, query)).classification == "confidential", query
        one = ok(lakes.dispatch("dataset.fetch_one", sql=query))
        assert one.classification == "confidential"
        opened = ok(lakes.dispatch("dataset.fetch_many", sql=query, size=1))
        if not opened.report["done"]:
            closed = lakes.dispatcher.close_cursor(opened.run_id)
            assert closed.classification == "confidential"
    # a cursor that is done when it opens (its first take read past the last row) closes at
    # once: its result carries the level. With size=1 it would stay open, not yet knowing
    done = ok(lakes.dispatch("dataset.fetch_many", sql="SELECT 1 AS x", size=10))
    assert done.report["done"] and done.value.to_pylist() == [{"x": 1}]
    assert done.classification == "confidential"
    ok(lakes.dispatch("storage.create", scope="secret", kind="lake"))
    ok(lakes.dispatch("storage.mark", scope="secret", classification="restricted"))
    assert ok(sql(lakes, "SELECT 1")).classification == "restricted"  # a lake with no table
    # a table fetch keeps its own lake's level
    assert ok(read(lakes, "sales.orders")).classification == "internal"


def test_an_archived_lake_is_not_visible(lakes):
    ok(lakes.dispatch("storage.mark", scope="crm", status="archived"))
    e = error(sql(lakes, "SELECT * FROM crm.customer"))
    assert e.code == "SQL_ERROR" and "customer" in e.message
    assert ok(sql(lakes, "SELECT 1")).classification == "internal"  # only sales is left


def test_timestamps_stay_utc(lakes):
    """DuckDB's session time zone is the host's unless it is set (TZ in the process does not
    reach it): the sandbox sets UTC, whatever the host's zone."""
    query = "SELECT ts, now() AS at, current_setting('TimeZone') AS tz FROM sales.orders"
    out = ok(sql(lakes, query))
    assert out.value.column("tz").to_pylist() == ["UTC", "UTC"]
    assert out.value.schema.field("ts").type == pa.timestamp("us", "UTC")
    assert out.value.schema.field("at").type.tz == "UTC"
    assert out.value.column("ts").to_pylist() == orders(2).column("ts").to_pylist()


def test_read_text_refused_by_sandbox(lakes):
    log = lake_folder(lakes) / "orders" / "_delta_log" / "00000000000000000000.json"
    quoted = str(log).replace("'", "''")
    res = sql(lakes, f"SELECT * FROM read_text('{quoted}')")
    e = error(res)
    assert (e.code, e.category) == ("SQL_SANDBOX_REFUSED", ErrorCategory.PERMISSION)
    assert "lake tables" in e.hint and str(log) not in res.to_json()


def test_the_calls_temp_folder_is_not_readable(lakes):
    """DuckDB may write its spill files and nothing else: no folder is allowed, so a query
    cannot list or read its call's temp folder (DuckDB allows only its own spill folder)."""
    temp = "parse_dirpath(current_setting('temp_directory'))"  # <the call's temp>/duckdb
    for query in (
        f"SELECT * FROM glob({temp} || '/*')",
        f"SELECT * FROM read_text({temp} || '/*')",
    ):
        res = sql(lakes, query)
        e = error(res)
        assert (e.code, e.category) == ("SQL_SANDBOX_REFUSED", ErrorCategory.PERMISSION), query
        assert "tenants" not in res.to_json()  # no path of the tenant's: the hint names none


def test_no_extension_or_file_access(lakes, tmp_path):
    """Lake tables are read through Arrow; DuckDB itself may not load extensions or touch
    files: reading one is the sandbox's refusal, anything but a SELECT the statement check's."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "in.csv").write_text("x\n1\n", encoding="utf-8")
    table = lake_folder(lakes) / "orders"

    def q(path: Path) -> str:
        return str(path).replace("'", "''")

    for query in (
        f"SELECT * FROM read_csv('{q(outside / 'in.csv')}')",
        f"SELECT * FROM read_parquet('{q(table)}/*.parquet')",
        f"SELECT * FROM glob('{q(outside)}/*')",
        f"SELECT * FROM '{q(outside / 'in.csv')}'",
    ):
        assert error(sql(lakes, query)).code == "SQL_SANDBOX_REFUSED", query
    for query in (
        f"COPY (SELECT * FROM crm.customer) TO '{q(outside / 'leak.csv')}'",
        f"ATTACH '{q(outside / 'x.duckdb')}' AS x",
        "INSTALL delta",
        "LOAD delta",
        "SET enable_external_access = true",
    ):
        assert error(sql(lakes, query)).code == "READ_ONLY_SQL", query
    assert sorted(p.name for p in outside.iterdir()) == ["in.csv"]  # nothing written


def test_sql_error_keeps_values_out_of_history(lakes):
    ok(write(lakes, "crm.customer", customers(SENTINEL, f"O'{SENTINEL}")))
    results = []
    for query in (
        "SELECT CAST(name AS INT) FROM crm.customer",
        "SELECT CAST(name AS INT) AS v FROM crm.customer ORDER BY v",
        "SELECT strptime(name, '%Y') FROM crm.customer",
        "SELECT error(name) FROM crm.customer",
        "SELECT CAST(name AS DATE) FROM crm.customer WHERE id = 1",
        # the value comes last of many rows: the cast fails while the result streams
        "SELECT CAST(CASE WHEN r.i < 300000 THEN '1' ELSE c.name END AS INT) AS v "
        "FROM range(300001) r(i), (SELECT name FROM crm.customer WHERE id = 0) c",
    ):
        res = sql(lakes, query)
        e = error(res)
        assert (e.code, e.category) == ("SQL_ERROR", ErrorCategory.INVALID_INPUT), query
        assert "row values" in e.message, query
        results += [res, lakes.dispatch("dataset.fetch_one", sql=query)]
    # the last one failed while its rows streamed: Arrow's OSError, DuckDB's kind recovered
    assert "(Conversion Error)" in e.message, e.message
    for res in results:  # a fetch_one may stop before the failing row
        assert SENTINEL not in res.to_json() and SENTINEL not in repr(res)
    home = Path(os.environ["DEBOX_HOME"])
    catalogs = [p for p in home.rglob("*.sqlite*") if p.is_file()]
    assert catalogs  # so the check below reads something
    assert all(SENTINEL.encode() not in p.read_bytes() for p in catalogs)
    runs = sqlite3.connect(home / "tenants" / "t" / "catalogs" / "runs.sqlite")
    try:
        assert SENTINEL not in repr(runs.execute("SELECT * FROM runs").fetchall())
    finally:
        runs.close()
    # errors about the SQL itself keep their words, so they can be fixed
    e = error(sql(lakes, "SELECT nme FROM crm.customer"))
    assert "nme" in e.message and "debox dataset show" in e.hint


def test_an_unknown_view_gets_close_names(lakes):
    for query, near in (
        ("SELECT * FROM sales.orderz", '"sales"."orders"'),
        ("SELECT * FROM orderz", '"sales"."orders"'),
        ("SELECT * FROM sale.orders", '"sales"."orders"'),
        ("SELECT * FROM crm.custmer", '"crm"."customer"'),
        ("SELECT sales.orderz.id FROM sales.orders", '"sales"."orders"'),
    ):
        e = error(sql(lakes, query))
        assert (e.code, e.category) == ("SQL_ERROR", ErrorCategory.INVALID_INPUT), query
        assert f"Did you mean {near}?" in e.hint, (query, e.hint)
        assert "debox dataset tables" in e.hint
    e = error(sql(lakes, "SELECT * FROM nothing_like_it"))
    assert '"crm"."customer", "sales"."orders"' in e.hint and "Did you mean" not in e.hint


def test_a_missing_function_is_not_in_the_sandbox(lakes):
    """An extension's function (delta_scan) or a misspelt one is not a missing column: the
    hint says the sandbox runs DuckDB's built-in functions only."""
    for query, name in (
        ("SELECT * FROM delta_scan('x')", "delta_scan"),
        ("SELECT lenght('abc') AS n", "lenght"),
        ("SELECT bogus_sum(id) FROM sales.orders", "bogus_sum"),
    ):
        e = error(sql(lakes, query))
        assert (e.code, e.category) == ("SQL_ERROR", ErrorCategory.INVALID_INPUT), query
        assert name in e.message, query
        assert "not available in the SQL sandbox" in e.hint and "built-in" in e.hint, e.hint
        assert "columns" not in e.hint, query


def test_broken_table_is_skipped(lakes):
    (lake_folder(lakes) / "broken" / "_delta_log").mkdir(parents=True)
    damaged = lake_folder(lakes) / "damaged"
    ok(write(lakes, "sales.damaged", orders(1, note=SENTINEL)))
    (damaged / "_delta_log" / "00000000000000000000.json").write_bytes(SENTINEL.encode())
    res = ok(sql(lakes, "SELECT count(*) AS n FROM sales.orders"))
    assert res.value.to_pylist() == [{"n": 2}]
    skipped = {w.message.split(" ")[0]: w for w in res.warnings}
    assert sorted(skipped) == ["sales.broken", "sales.damaged"]
    for w in skipped.values():
        assert w.code == "TABLE_SKIPPED" and "debox dataset show" in w.hint
    assert "TABLE_UNREADABLE" in skipped["sales.damaged"].message
    assert SENTINEL not in res.to_json()
    assert sorted(res.report["versions"]) == ["crm.customer", "sales.orders"]
    gone = sql(lakes, "SELECT * FROM sales.broken")  # a skipped table is no view
    assert error(gone).code == "SQL_ERROR"
    assert [w.code for w in gone.warnings] == ["TABLE_SKIPPED", "TABLE_SKIPPED"]
    # the cursor reports the skipped tables when it closes
    opened = ok(lakes.dispatch("dataset.fetch_many", sql="SELECT * FROM range(5)", size=2))
    closed = lakes.dispatcher.close_cursor(opened.run_id)
    assert [w.code for w in closed.warnings] == ["TABLE_SKIPPED", "TABLE_SKIPPED"]


def test_results_stream_in_batches_and_honour_max_rows(lakes):
    query = "SELECT * FROM range(25) t(i) ORDER BY i"
    opened = ok(lakes.dispatch("dataset.fetch_many", sql=query, size=10))
    assert opened.value.column("i").to_pylist() == list(range(10))
    nxt = lakes.dispatcher.next_batch(opened.run_id)
    assert nxt.value.column("i").to_pylist() == list(range(10, 20))
    lakes.dispatcher.close_cursor(opened.run_id)
    capped = sql(lakes, query, max_rows=5)
    assert capped.status is Status.PARTIAL and capped.value.num_rows == 5
    assert [w.code for w in capped.warnings] == ["TRUNCATED"]
    empty = ok(sql(lakes, "SELECT id, note FROM sales.orders WHERE false")).value
    assert empty.num_rows == 0 and empty.column_names == ["id", "note"]
    assert ok(lakes.dispatch("dataset.fetch_one", sql=query)).value.to_pylist() == [{"i": 0}]


def test_fetch_all_sql_to_carries_the_level_into_the_write(lakes):
    query = "SELECT id, name FROM crm.customer"
    refused = sql(lakes, query, to="sales.copy")
    e = error(refused)
    assert (e.code, e.category) == ("CLASSIFICATION_BLOCKED", ErrorCategory.PERMISSION)
    assert "--allow-classification confidential" in e.hint
    assert lake_table_artifacts(lakes) == ["crm.customer", "sales.orders"]
    res = ok(sql(lakes, query, to="sales.copy", allow_classification="confidential"))
    assert res.classification == "confidential" and res.value is None
    written = res.report["written"]
    assert (written["table"], written["rows"], written["created"]) == ("sales.copy", 2, True)
    assert written["classification_override"]["value"] == "confidential"
    assert ok(read(lakes, "sales.copy")).value.equals(customers("An", "Bình"))
    # into the confidential lake itself, nothing needs allowing
    assert ok(sql(lakes, "SELECT * FROM sales.orders", to="crm.orders")).ok


def test_an_sql_write_above_the_lakes_level_is_refused_before_the_query_runs(lakes, plan_only):
    """fetch_all(sql=..., to=...) is refused while planning: the query never runs."""
    query = "SELECT id, name FROM crm.customer"
    ok(sql(lakes, query, to="sales.allowed", allow_classification="confidential"))
    plan_only()  # from here, running the query fails the call
    e = error(sql(lakes, query, to="sales.copy"))
    assert (e.code, e.category) == ("CLASSIFICATION_BLOCKED", ErrorCategory.PERMISSION)
    assert "--allow-classification confidential" in e.hint
    assert "AssertionError" not in e.message
    assert lake_table_artifacts(lakes) == ["crm.customer", "sales.allowed", "sales.orders"]


def test_an_sql_writes_refusal_names_the_lake_that_set_the_level(lakes, plan_only):
    """A query of the internal lake alone is still as strict as the strictest lake it can
    see (fail-closed), so its refusal names that lake; the SQL fetch's report names it too."""
    res = ok(sql(lakes, "SELECT * FROM sales.orders"))
    assert res.report["strictest_lake"] == "crm" and res.classification == "confidential"
    plan_only()
    e = error(sql(lakes, "SELECT * FROM sales.orders", to="sales.copy"))
    assert e.code == "CLASSIFICATION_BLOCKED" and "the data is confidential" in e.message
    assert "lake crm" in e.hint and "the strictest lake the query can see" in e.hint
    assert "--allow-classification confidential" in e.hint
    # a table's own refusal needs no such words: the data is that lake's
    e = error(lakes.dispatch("dataset.fetch_all", table="crm.customer", to="sales.copy"))
    assert e.code == "CLASSIFICATION_BLOCKED" and "strictest" not in e.hint
    # what set the level is the calling operation's to say, never a person's
    e = error(write(lakes, "sales.copy", orders(), level_from="lake sales"))
    assert e.code == "INVALID_PARAMS" and "level_from" in e.message


def test_the_sandbox_locks_every_setting(tmp_path):
    """Lifecycle, on the engine's own connection: once it is open, no setting changes, so a
    later statement (a pipeline's, a rule's) cannot undo the sandbox."""
    import duckdb as real

    from debox_dataset.types.duckdb import engine

    elsewhere = str(tmp_path / "elsewhere").replace("'", "''")
    con = engine.sandboxed(tmp_path / "temp")
    try:
        for statement in (
            "SET autoload_known_extensions = true",
            "SET autoinstall_known_extensions = true",
            "SET TimeZone = 'Asia/Ho_Chi_Minh'",
            "RESET TimeZone",
            "SET python_scan_all_frames = true",
            f"SET extension_directory = '{elsewhere}'",
            f"SET home_directory = '{elsewhere}'",
            f"SET secret_directory = '{elsewhere}'",
            f"SET temp_directory = '{elsewhere}'",
            f"SET allowed_directories = ['{elsewhere}']",
            "SET enable_external_access = true",
            "SET memory_limit = '64GB'",
            "SET lock_configuration = false",
        ):
            with pytest.raises(real.Error, match="Cannot change"):
                con.execute(statement)
        assert con.sql("SELECT current_setting('TimeZone')").fetchall() == [("UTC",)]
    finally:
        con.close()


def test_spill_in_temp_scope(lakes, monkeypatch, tmp_path):
    """A sort bigger than DuckDB's memory spills, and only into the call's temp folder."""
    from debox_dataset.types.duckdb import engine

    def small(allowed, temp):  # a test-only memory limit, set before the sandbox's lock
        *sets, lock = sandbox_statements(allowed, temp)
        return [*sets, "SET memory_limit = '32MB'", "SET threads = 1", lock]

    monkeypatch.setattr(engine, "sandbox_statements", small)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)  # DuckDB's own default spill folder is <cwd>/.tmp
    home = Path(os.environ["DEBOX_HOME"])
    temp_root = home / "tenants" / "t" / "temp"
    query = "SELECT i, md5(i::VARCHAR) AS h FROM range(1000000) t(i) ORDER BY h"
    opened = ok(lakes.dispatch("dataset.fetch_many", sql=query, size=10))
    try:
        assert opened.value.num_rows == 10
        spilled = [p for p in home.rglob("*") if p.is_file() and "duckdb_temp" in p.name]
        assert spilled, "the sort did not spill"
        for path in spilled:
            assert path.is_relative_to(temp_root) and path.parent.name == "duckdb", path
        assert list(cwd.iterdir()) == []
    finally:
        closed = lakes.dispatcher.close_cursor(opened.run_id)
    assert closed.status is Status.SUCCESS
    assert not [p for p in home.rglob("*") if p.is_file() and "duckdb_temp" in p.name]


def test_the_connection_closes_on_every_path(lakes, monkeypatch):
    """Each call opens one DuckDB connection of its own and closes it however it ends:
    done, refused, failed while planning the query or while its rows stream, stopped
    early, a cursor closed, or written to a lake table."""
    import duckdb as real

    from debox_dataset.types.duckdb import engine

    opened: list[Tracked] = []

    class Tracked:
        def __init__(self, con) -> None:
            self.con, self.closed = con, False

        def __getattr__(self, name: str):
            return getattr(self.con, name)

        def close(self) -> None:
            self.closed = True
            self.con.close()

    class Driver:
        def __getattr__(self, name: str):
            return getattr(real, name)

        def connect(self, *args, **kwargs) -> Tracked:
            opened.append(Tracked(real.connect(*args, **kwargs)))
            return opened[-1]

    monkeypatch.setattr(engine, "duckdb", Driver)
    many = "SELECT * FROM range(100000) t(i)"
    calls = [
        lambda: ok(sql(lakes, "SELECT * FROM sales.orders")),
        lambda: error(sql(lakes, "DROP VIEW sales.orders")),
        lambda: error(sql(lakes, "SELECT * FROM nope")),
        lambda: error(sql(lakes, "SELECT * FROM read_text('x')")),
        lambda: error(
            sql(
                lakes,
                "SELECT CAST(CASE WHEN i < 300000 THEN '1' ELSE 'x' END AS INT) "
                "FROM range(300001) t(i)",
            )
        ),
        lambda: ok(lakes.dispatch("dataset.fetch_one", sql=many)),
        lambda: sql(lakes, many, max_rows=5),
        lambda: lakes.dispatcher.close_cursor(
            ok(lakes.dispatch("dataset.fetch_many", sql=many, size=10)).run_id
        ),
        lambda: ok(sql(lakes, "SELECT * FROM sales.orders", to="crm.copy")),
    ]
    for n, call in enumerate(calls, 1):
        call()
        assert len(opened) == n and opened[-1].closed, n


def test_the_connection_closes_when_the_reader_does_not(lakes, monkeypatch):
    """One close failing does not skip the other: the connection closes even when the Arrow
    reader's close raises."""
    import duckdb as real

    from debox_dataset.types.duckdb import engine

    opened: list[Con] = []

    class Reader:
        def __init__(self, reader) -> None:
            self.reader = reader

        def __getattr__(self, name: str):
            return getattr(self.reader, name)

        def __iter__(self):
            return iter(self.reader)

        def close(self) -> None:
            self.reader.close()
            raise RuntimeError("the reader would not close")

    class Relation:
        def __init__(self, relation) -> None:
            self.relation = relation

        def to_arrow_reader(self, size: int) -> Reader:
            return Reader(self.relation.to_arrow_reader(size))

    class Con:
        def __init__(self, con) -> None:
            self.con, self.closed = con, False

        def __getattr__(self, name: str):
            return getattr(self.con, name)

        def sql(self, query: str) -> Relation:
            return Relation(self.con.sql(query))

        def close(self) -> None:
            self.closed = True
            self.con.close()

    class Driver:
        def __getattr__(self, name: str):
            return getattr(real, name)

        def connect(self, *args, **kwargs) -> Con:
            opened.append(Con(real.connect(*args, **kwargs)))
            return opened[-1]

    monkeypatch.setattr(engine, "duckdb", Driver)
    many = "SELECT * FROM range(100000) t(i)"
    one = lakes.dispatch("dataset.fetch_one", sql=many)  # closes the source after its row
    assert opened[-1].closed
    assert one.value.num_rows == 1 and "SOURCE_NOT_CLOSED" in [w.code for w in one.warnings]
    every = sql(lakes, "SELECT * FROM range(3) t(i)")  # the reader closes once it is read
    assert opened[-1].closed and len(opened) == 2
    assert "the reader would not close" not in every.to_json()


def test_without_duckdb_the_call_says_how_to_install_it(lakes, monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "duckdb", None)  # importing it raises ImportError
    e = error(sql(lakes, "SELECT 1"))
    assert (e.code, e.category) == ("NOT_INSTALLED", ErrorCategory.UNSUPPORTED)
    assert "dataset" in e.hint


def test_main_and_the_plugin_need_duckdb_2():
    """DuckDB 1.1 has no allowed_directories setting, so every query would fail, and DuckDB
    1 has no to_arrow_reader: main's extra and the plugin's both start at 2.0."""
    import duckdb

    plugin = Path(__file__).parents[1] / "pyproject.toml"
    root = Path(__file__).parents[3] / "pyproject.toml"
    for toml, extra in ((root, "main"), (plugin, "run")):
        meta = tomllib.loads(toml.read_text(encoding="utf-8"))
        wanted = meta["project"]["optional-dependencies"][extra]
        assert [r for r in wanted if r.startswith("duckdb")] == ["duckdb>=2.0,<3"], toml
    assert duckdb.__version__.split(".")[0] == "2"
