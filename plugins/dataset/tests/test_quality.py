"""dataset.profile, dataset.check and dataset.read_rules: quality rules over lake tables."""

from __future__ import annotations

import datetime as dt
import json

import pyarrow as pa
import pytest
from plugins.dataset.tests.dataset_helpers import error, lake_folder, ok, orders, write

import debox_dataset
from debox.contracts import Status
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import debox_home
from debox.testing import inline_session
from debox_dataset import quality
from debox_dataset.configs import DatasetConfig

SENTINEL = "ROW-SENTINEL-5b1e"
NOTE_TOML = '[[rules]]\ntype = "not_null"\ncolumn = "note"\n'

RULES_TOML = """
[[rules]]
type = "not_null"
column = "id"

[[rules]]
type = "row_count"
min = 1
"""


@pytest.fixture
def rules_scope(s) -> str:
    ok(s.dispatch("storage.create", scope="work/rules"))
    return "work/rules"


def put_rules(s, scope: str, path: str, text: str | bytes = RULES_TOML):
    data = text.encode("utf-8") if isinstance(text, str) else text
    return ok(s.dispatch("storage.write_file", data, scope=scope, path=path))


def read_rules(s, **params):
    """read_rules is child-only: the session runs it as the planner of check does."""
    return s.dispatcher.session_call("dataset.read_rules", **params)


def host_paths() -> list[str]:
    """What a message must not hold: the home and the tenant's files folder, as given and
    resolved. (Not the anchor: on POSIX that is `/`, which every `scope/path` holds.)"""
    home = debox_home()
    folders = [home, home / "tenants", home / "tenants" / "t" / "files"]
    return sorted({str(p) for f in folders for p in (f, f.resolve())})


def leaks(text: str, forbidden: list[str]) -> bool:
    return any(path in text for path in forbidden)


def assert_no_host_path(*texts: str) -> None:
    forbidden = host_paths()
    for text in texts:
        assert not leaks(text, forbidden), text


def test_the_host_path_check_works_for_posix_paths():
    posix = ["/home/u/.debox", "/home/u/.debox/tenants/t/files"]
    assert not leaks("work/rules:a.toml: '../../x.toml' resolves outside the scope", posix)
    assert leaks("cannot read /home/u/.debox/tenants/t/files/work/a.toml", posix)
    assert all(str(debox_home()) in p or p == str(debox_home().resolve()) for p in host_paths())


def test_read_rules_parses_a_toml_file_in_main(s, rules_scope):
    put_rules(s, rules_scope, "orders.toml")
    got = ok(read_rules(s, scope=rules_scope, path="orders.toml"))
    assert got.report == {
        "rules": [
            {"type": "not_null", "column": "id", "level": "error"},
            {"type": "row_count", "min": 1, "level": "error"},
        ]
    }


def test_read_rules_is_hidden_child_only_and_main(s):
    cls = s.dispatcher.handler_for("dataset.read_rules")
    assert (cls.hidden, cls.child_only, cls.runs_in, cls.safety_tier) == (
        True,
        True,
        "main",
        "S0",
    )
    assert s.dispatch("dataset.read_rules", scope="work/x", path="a.toml").errors[0].code == (
        "CHILD_ONLY"
    )


def test_read_rules_refuses_large_file(s, rules_scope):
    put_rules(s, rules_scope, "big.toml", b"#" * (1024 * 1024 + 1))
    e = error(read_rules(s, scope=rules_scope, path="big.toml"))
    assert e.code == "RULES_TOO_LARGE" and "1 MiB" in e.message
    assert_no_host_path(e.message, e.hint)
    pad = 1024 * 1024 - len(RULES_TOML)
    put_rules(s, rules_scope, "edge.toml", RULES_TOML + "#" * pad)  # exactly 1 MiB is allowed
    assert len(read_rules(s, scope=rules_scope, path="edge.toml").report["rules"]) == 2


def test_read_rules_missing_file(s, rules_scope):
    e = error(read_rules(s, scope=rules_scope, path="nope.toml"))
    assert e.code == "RULES_UNREADABLE"
    assert "nope.toml" in e.message and e.category is ErrorCategory.NOT_FOUND
    assert_no_host_path(e.message, e.hint)
    put_rules(s, rules_scope, "people.toml")
    close = error(read_rules(s, scope=rules_scope, path="peple.toml"))
    assert "Did you mean `people.toml`?" in close.hint
    assert_no_host_path(close.message, close.hint)
    put_rules(s, rules_scope, "sub/inner.toml")
    folder = error(read_rules(s, scope=rules_scope, path="sub"))  # a folder is not a file
    assert folder.code == "RULES_UNREADABLE"


@pytest.mark.parametrize("path", ["", " ", ".", "./"])
def test_read_rules_refuses_an_empty_path_before_it_looks_beside_it(s, rules_scope, path):
    put_rules(s, rules_scope, "people.toml")
    e = error(read_rules(s, scope=rules_scope, path=path))
    assert (e.code, e.category) == ("INVALID_PARAMS", ErrorCategory.INVALID_INPUT)
    assert "Did you mean" not in e.hint and "--rules-file" in e.hint
    assert_no_host_path(e.message, e.hint)


def test_check_refuses_an_empty_rules_file_while_planning(t, rules_scope):
    e = error(check(t, rules_scope=rules_scope, rules_file=""))
    assert e.code == "INVALID_PARAMS" and "empty" in e.message


def test_read_rules_reads_a_file_with_a_byte_order_mark(s, rules_scope):
    put_rules(s, rules_scope, "bom.toml", b"\xef\xbb\xbf" + RULES_TOML.encode("utf-8"))
    assert len(read_rules(s, scope=rules_scope, path="bom.toml").report["rules"]) == 2


def test_read_rules_not_utf8_is_unreadable(s, rules_scope):
    put_rules(s, rules_scope, "bad.toml", b"\xff\xfe\x00 not text")
    e = error(read_rules(s, scope=rules_scope, path="bad.toml"))
    assert (e.code, e.category) == ("RULES_UNREADABLE", ErrorCategory.INVALID_INPUT)
    assert_no_host_path(e.message, e.hint)


def test_read_rules_escape(s, rules_scope):
    put_rules(s, rules_scope, "a.toml")
    e = error(read_rules(s, scope=rules_scope, path="../../outside.toml"))
    assert e.code == "PATH_OUTSIDE_SCOPE"
    assert_no_host_path(e.message, e.hint)


def test_read_rules_bad_toml_names_the_source_not_the_path(s, rules_scope):
    put_rules(s, rules_scope, "bad.toml", "[[rules]\ntype =")
    e = error(read_rules(s, scope=rules_scope, path="bad.toml"))
    assert e.code == "INVALID_RULES" and "work/rules:bad.toml" in e.message
    assert_no_host_path(e.message, e.hint)


def test_sample_rows_config_bounds():
    assert DatasetConfig().sample_rows == 20
    assert DatasetConfig.from_dict({"sample_rows": 5}).sample_rows == 5
    assert DatasetConfig(sample_rows=0).sample_rows == 0
    assert DatasetConfig(sample_rows=1000).sample_rows == 1000
    for bad in (-1, 1001):
        with pytest.raises(DeboxError) as e:
            DatasetConfig(sample_rows=bad)
        assert e.value.code == "INVALID_CONFIG" and "sample_rows" in e.value.hint


# -- the table and the calls ---------------------------------------------------------------


def people() -> pa.Table:
    """ids 1, 2, 2 (a duplicate), notes a, null, c: every rule has something to find."""
    return pa.table({"id": [1, 2, 2], "note": ["a", None, "c"]})


@pytest.fixture
def t(s):
    """The session with sales.people written."""
    ok(write(s, "sales.people", people()))
    return s


def check(s, table="sales.people", **params):
    return s.dispatch("dataset.check", table=table, **params)


def verdicts(res) -> list[dict]:
    return [dict(v) for v in res.report["verdicts"]]


@pytest.fixture
def plan_only(monkeypatch):
    """Call it to make reaching the runtime fail the call: a refusal seen after that came
    from plan(), before any runtime ran."""

    def ran(*args, **kwargs):
        raise AssertionError("the call reached the runtime")

    def forbid() -> None:
        monkeypatch.setattr(quality.Check, "on_handle", ran)
        monkeypatch.setattr(quality.Profile, "on_handle", ran)

    return forbid


# -- profile -------------------------------------------------------------------------------


def test_profile_reports_every_column_json_safe(s):
    ok(write(s, "sales.orders", orders()))  # a decimal and a UTC timestamp column
    res = ok(s.dispatch("dataset.profile", table="sales.orders"))
    assert res.report["table"] == "sales.orders" and res.report["version"] == 0
    columns = [dict(c) for c in res.report["columns"]]
    assert [c["column_name"] for c in columns] == ["id", "amt", "ts", "note"]
    by_name = {c["column_name"]: c for c in columns}
    assert by_name["amt"]["min"] == "1.50"  # a Decimal, as text
    assert by_name["ts"]["min"].startswith("2026-12-06")  # a timestamp, as ISO text
    assert by_name["amt"]["null_percentage"] is not None and by_name["id"]["count"] == 2
    json.dumps(res.to_dict())  # nothing JSON cannot hold
    assert res.classification == "internal"
    assert res.metrics["columns"] == 4


def test_profile_maps_a_driver_error_while_reading_the_data(s):
    ok(write(s, "sales.orders", orders()))
    for data in (lake_folder(s) / "orders").glob("*.parquet"):
        data.unlink()  # the log still names the files: reading them fails inside the driver
    e = error(s.dispatch("dataset.profile", table="sales.orders"))
    assert e.code != "UNEXPECTED_ERROR" and "bug in debox" not in (e.hint or "")
    assert not leaks(e.message + (e.hint or ""), host_paths())


def test_profile_and_check_read_version_n(s):
    ok(write(s, "sales.orders", orders(2)))
    ok(write(s, "sales.orders", orders(3)))  # version 1: 5 rows
    old = ok(s.dispatch("dataset.profile", table="sales.orders@0"))
    new = ok(s.dispatch("dataset.profile", table="sales.orders"))
    assert (old.report["version"], new.report["version"]) == (0, 1)
    assert old.report["table"] == "sales.orders"  # the name, never `@N`
    assert (old.report["columns"][0]["count"], new.report["columns"][0]["count"]) == (2, 5)
    rules = [{"type": "row_count", "max": 3}]
    at0 = ok(check(s, "sales.orders@0", rules=rules))
    assert at0.report["version"] == 0 and verdicts(at0)[0]["passed"] is True
    latest = check(s, "sales.orders", rules=rules)
    assert latest.status is Status.FAILED and latest.report["version"] == 1
    e = error(s.dispatch("dataset.profile", table="sales.orders@9"))
    assert e.code == "TABLE_VERSION_NOT_FOUND"


def test_profile_unknown_table_suggests_a_name(t):
    e = error(s_profile(t, "sales.peple"))
    assert e.code == "TABLE_NOT_FOUND" and "sales.people" in e.hint


def s_profile(s, table):
    return s.dispatch("dataset.profile", table=table)


# -- check: every rule type, passing and failing -------------------------------------------

RULE_CASES = [
    # (rule, violations when it fails, a rule that passes)
    ({"type": "not_null", "column": "note"}, 1, {"type": "not_null", "column": "id"}),
    ({"type": "unique", "columns": ["id"]}, 1, {"type": "unique", "columns": ["id", "note"]}),
    (
        {"type": "accepted_values", "column": "id", "values": [1]},
        2,
        {"type": "accepted_values", "column": "id", "values": [1, 2]},
    ),
    (
        {"type": "range", "column": "id", "min": 2},
        1,
        {"type": "range", "column": "id", "min": 1, "max": 2},
    ),
    (
        {"type": "sql", "sql": "SELECT * FROM data WHERE id > 1"},
        2,
        {"type": "sql", "sql": "SELECT * FROM data WHERE id > 5"},
    ),
    (
        {"type": "expect", "expr": "id < 2"},
        2,
        {"type": "expect", "expr": "id < 3"},
    ),
]


@pytest.mark.parametrize(("failing", "violations", "passing"), RULE_CASES)
def test_each_rule_type_fails_and_passes(t, failing, violations, passing):
    bad = check(t, rules=[failing])
    assert bad.status is Status.FAILED
    (v,) = verdicts(bad)
    assert (v["type"], v["passed"], v["violations"]) == (failing["type"], False, violations)
    assert v["sample"]  # the violating rows
    good = ok(check(t, rules=[passing]))
    assert verdicts(good)[0]["passed"] is True and verdicts(good)[0]["sample"] == []


def test_a_sql_rule_may_end_in_a_line_comment(t):
    rule = {"type": "sql", "sql": "SELECT * FROM data WHERE id < 0 -- negatives"}
    (v,) = verdicts(ok(check(t, rules=[rule])))
    assert v["passed"] is True and v["violations"] == 0
    rule = {"type": "sql", "sql": "SELECT * FROM data WHERE id > 1 -- all but the first"}
    bad = check(t, rules=[rule])
    (v,) = verdicts(bad)
    assert bad.status is Status.FAILED and v["violations"] == 2 and len(v["sample"]) == 2


def test_expect_compares_with_none_as_null_not_as_equality(t):
    ok(check(t, rules=[{"type": "expect", "expr": "id != None"}]))  # no id is null
    bad = check(t, rules=[{"type": "expect", "expr": "note != None"}])
    (v,) = verdicts(bad)
    assert bad.status is Status.FAILED and v["violations"] == 1  # only the null note
    assert v["sample"] == [{"id": 2, "note": None}]
    ok(check(t, rules=[{"type": "expect", "expr": "note == None or id > 0"}]))


def test_a_failed_row_count_message_shows_the_rows_against_the_bound(t):
    res = check(t, rules=[{"type": "row_count", "min": 5}])
    (e,) = res.errors
    assert "1:row_count (3 rows, min 5)" in e.message and "0 violations" not in e.message
    assert verdicts(res)[0]["violations"] == 1


def test_row_count_columns_and_freshness(t):
    assert check(t, rules=[{"type": "row_count", "min": 4}]).status is Status.FAILED
    assert check(t, rules=[{"type": "row_count", "max": 2}]).status is Status.FAILED
    ok(check(t, rules=[{"type": "row_count", "min": 3, "max": 3}]))
    ok(check(t, rules=[{"type": "columns", "expect": {"id": "integer", "note": "string"}}]))
    bad = check(t, rules=[{"type": "columns", "expect": {"id": "string"}}])
    assert bad.status is Status.FAILED
    now = dt.datetime.now(dt.UTC)
    for name, when in (("fresh", now), ("stale", now - dt.timedelta(days=90))):
        rows = pa.table({"ts": pa.array([when], pa.timestamp("us", "UTC"))})
        ok(write(t, f"sales.{name}", rows))
    rule = {"type": "freshness", "column": "ts", "max_age": "30d"}
    ok(check(t, "sales.fresh", rules=[rule]))
    stale = check(t, "sales.stale", rules=[rule])
    assert stale.status is Status.FAILED and verdicts(stale)[0]["violations"] == 1


def test_samples_are_capped_at_sample_rows():
    rule = {"type": "range", "column": "id", "max": -1}
    small, none = DatasetConfig(sample_rows=2), DatasetConfig(sample_rows=0)
    with inline_session("u", modules=(debox_dataset.MODULE,), dataset=small) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        ok(write(s, "sales.big", pa.table({"id": list(range(10))})))
        res = check(s, "sales.big", rules=[rule])
        (v,) = verdicts(res)
        assert v["violations"] == 10 and len(v["sample"]) == 2  # counted in full, capped shown
    with inline_session("v", modules=(debox_dataset.MODULE,), dataset=none) as s:
        ok(s.dispatch("storage.create", scope="work/sales", kind="lake"))
        ok(write(s, "sales.big", pa.table({"id": list(range(10))})))
        (v,) = verdicts(check(s, "sales.big", rules=[rule]))
        assert v["violations"] == 10 and v["sample"] == []


@pytest.mark.parametrize(
    "query",
    [
        "SELECT * FROM data WHERE false); CREATE OR REPLACE VIEW data AS "
        "SELECT 666 AS id; SELECT * FROM (SELECT 1 WHERE false",
        "CREATE TABLE x AS SELECT 1",
    ],
)
def test_sql_rule_refuses_non_select(t, query):
    res = check(t, rules=[{"type": "sql", "sql": query}])
    assert error(res).code == "INVALID_RULES"
    ok(check(t, rules=[{"type": "row_count", "min": 3}]))  # the table is as it was
    assert ok(s_profile(t, "sales.people")).report["columns"][0]["count"] == 3


def test_sql_rule_sees_the_table_as_data_and_no_other_table(t):
    ok(write(t, "sales.other", people()))
    res = check(t, rules=[{"type": "sql", "sql": 'SELECT * FROM "sales"."other"'}])
    e = error(res)
    assert e.code == "INVALID_RULES" and "1:sql" in e.message  # the rule is named


def test_bad_rule_shapes(t):
    relationship = {"type": "relationship", "column": "id", "to": ["x"], "to_column": "id"}
    for rules, code in (
        ([{"type": "nope"}], "INVALID_RULES"),
        ([{"type": "not_null"}], "INVALID_RULES"),
        ([relationship], "INVALID_RULES"),
        ([{"type": "expect", "expr": "nope > 1"}], "EXPRESSION_INVALID"),
        ([], "INVALID_RULES"),  # an empty list is a rule set with no rules, not "no rules given"
    ):
        assert error(check(t, rules=rules)).code == code, rules
    # a column the table does not have is the rule's error, with a close name
    e = error(check(t, rules=[{"type": "not_null", "column": "nte"}]))
    assert e.code == "INVALID_RULES" and "note" in (e.hint + e.message)


def test_check_classification_of_the_report(t):
    res = ok(check(t, rules=[{"type": "row_count", "min": 1}]))
    assert res.classification == "internal"


def test_check_classification_is_strictest_of_table_and_targets(t):
    ok(s_create_lake(t, "hr", "restricted"))
    ok(write(t, "hr.staff", pa.table({"id": [1, 2]}), allow_classification="restricted"))
    rel = {"type": "relationship", "column": "id", "to": "hr.staff", "to_column": "id"}
    res = ok(check(t, rules=[rel]))
    assert res.classification == "restricted"
    plain = ok(check(t, rules=[{"type": "row_count", "min": 1}]))
    assert plain.classification == "internal"  # a sql rule sees only `data`: no widening
    sql = ok(check(t, rules=[{"type": "sql", "sql": "SELECT * FROM data WHERE false"}]))
    assert sql.classification == "internal"
    # the other way round: a restricted table checked against an internal target
    inverse = {"type": "relationship", "column": "id", "to": "sales.people", "to_column": "id"}
    assert ok(check(t, "hr.staff", rules=[inverse])).classification == "restricted"


def s_create_lake(s, alias, level):
    res = s.dispatch("storage.create", scope=f"work/{alias}", kind="lake", classification=level)
    return res


# -- check: relationships ------------------------------------------------------------------


def test_relationship_checks_target(t):
    ok(write(t, "sales.customers", pa.table({"id": [1, 2]})))
    rel = {"type": "relationship", "column": "id", "to": "sales.customers", "to_column": "id"}
    ok(check(t, rules=[rel]))
    ok(write(t, "sales.people", pa.table({"id": [3], "note": ["q"]})))
    res = check(t, rules=[rel])
    assert res.status is Status.FAILED and verdicts(res)[0]["violations"] == 1


def test_relationship_target_missing_suggests_name(t, plan_only):
    ok(write(t, "sales.customers", pa.table({"id": [1]})))
    plan_only()
    rel = {"type": "relationship", "column": "id", "to": "sales.custmers", "to_column": "id"}
    e = error(check(t, rules=[rel]))
    assert e.code == "TABLE_NOT_FOUND" and "sales.customers" in e.hint


def test_relationship_target_with_version_refused(t, plan_only):
    ok(write(t, "sales.customers", pa.table({"id": [1]})))
    plan_only()
    rel = {"type": "relationship", "column": "id", "to": "sales.customers@0", "to_column": "id"}
    e = error(check(t, rules=[rel]))
    assert e.code == "INVALID_RULES" and "sales.customers@0" in e.message
    assert "current version" in e.hint


# -- check: the rules, from where --------------------------------------------------------


def test_check_without_rules_refused(t, plan_only):
    plan_only()
    e = error(check(t))
    assert (e.code, e.category) == ("RULES_REQUIRED", ErrorCategory.INVALID_INPUT)
    assert "--rules-file" in e.hint and "--rules " in e.hint


def test_check_rules_and_file_refused(t, plan_only):
    plan_only()
    both = check(t, rules=[{"type": "row_count", "min": 1}], rules_scope="work/x", rules_file="a")
    assert error(both).code == "INVALID_PARAMS"


def test_check_half_file_pair_refused(t, plan_only):
    plan_only()
    scope_only = error(check(t, rules_scope="work/rules"))
    assert scope_only.code == "INVALID_PARAMS" and "rules_file" in scope_only.hint
    file_only = error(check(t, rules_file="a.toml"))
    assert file_only.code == "INVALID_PARAMS" and "rules_scope" in file_only.hint


def test_bad_inline_rule_refused_before_runtime(t, plan_only):
    plan_only()
    e = error(check(t, rules=[{"type": "not_null"}]))
    assert e.code == "INVALID_RULES" and "column" in e.message


def test_check_rules_file_read_in_main_and_answered(t, rules_scope, monkeypatch):
    from debox_dataset import manage

    put_rules(t, rules_scope, "people.toml", NOTE_TOML)
    reads: list[str] = []
    real = manage._rules_text

    def counting(path, shown):
        reads.append(shown)
        return real(path, shown)

    monkeypatch.setattr(manage, "_rules_text", counting)
    res = check(t, rules_scope=rules_scope, rules_file="people.toml")
    assert res.status is Status.FAILED and verdicts(res)[0]["violations"] == 1
    # main read the file once, while planning; the runtime was answered from the ticket
    assert reads == ["work/rules:people.toml"]
    put_rules(t, rules_scope, "other.toml", RULES_TOML)
    ok(check(t, rules_scope=rules_scope, rules_file="other.toml"))  # one read per call
    assert len(reads) == 2
    gone = check(t, rules_scope=rules_scope, rules_file="gone.toml")
    assert error(gone).code == "RULES_UNREADABLE"


# -- check: the outcome --------------------------------------------------------------------


def test_failed_check_returns_verdicts_with_failed_status(t):
    ok(write(t, "sales.p2", pa.table({"id": [1], "note": [SENTINEL]})))
    rules = [
        {"type": "not_null", "column": "id", "name": "ids"},
        {"type": "accepted_values", "column": "note", "values": ["ok"], "name": "notes"},
    ]
    res = check(t, "sales.p2", rules=rules)
    assert res.status is Status.FAILED and not res.ok
    assert res.report["table"] == "sales.p2" and res.report["version"] == 0
    assert [v["passed"] for v in verdicts(res)] == [True, False]
    assert verdicts(res)[1]["sample"] == [{"id": 1, "note": SENTINEL}]  # in the report
    (e,) = res.errors
    assert (e.code, e.category) == ("RULE_FAILED", ErrorCategory.CONFLICT)
    assert "notes (1 violations)" in e.message and "ids" not in e.message
    assert SENTINEL not in e.message and SENTINEL not in (e.hint or "")
    assert "verdicts" in e.hint and "sample" in e.hint
    assert (res.metrics["rules"], res.metrics["failed"], res.metrics["warned"]) == (2, 1, 0)


def test_warn_rule_is_warning_not_failure(t):
    rules = [{"type": "not_null", "column": "note", "level": "warn"}]
    res = check(t, rules=rules)
    assert res.status is Status.SUCCESS and res.errors == ()
    (w,) = res.warnings
    assert w.code == "RULE_WARNING" and "1:not_null (1 violations)" in w.message
    assert verdicts(res)[0]["passed"] is False
    assert (res.metrics["failed"], res.metrics["warned"]) == (0, 1)


def test_failed_check_is_not_a_stored_secret(t):
    ok(write(t, "sales.p2", pa.table({"id": [1], "note": [SENTINEL]})))
    rule = {"type": "accepted_values", "column": "note", "values": ["ok"]}
    check(t, "sales.p2", rules=[rule])
    runs = t.dispatch("runs.list", operation="dataset.check")
    assert SENTINEL not in runs.to_json()


# -- the facade and completion -------------------------------------------------------------


def test_facade_profile_and_check_are_rows_with_the_result(t):
    import inspect

    from debox.api.errors import OperationError
    from debox.api.rows import Rows

    prof = t.dataset.profile(table="sales.people")
    assert isinstance(prof, Rows) and len(prof) == 2
    assert prof.result.report["table"] == "sales.people" and prof.result.report["version"] == 0
    assert list(inspect.signature(t.dataset.check).parameters) == [
        "table",
        "rules",
        "rules_scope",
        "rules_file",
    ]
    assert "OperationError" in t.dataset.check.__doc__
    passed = t.dataset.check(table="sales.people", rules=[{"type": "row_count", "min": 1}])
    assert isinstance(passed, Rows) and passed[0]["passed"] is True
    assert passed.result.report["table"] == "sales.people"
    with pytest.raises(OperationError) as e:
        t.dataset.check(table="sales.people", rules=[{"type": "unique", "columns": ["id"]}])
    failed = e.value.result
    assert failed.report["verdicts"][0]["violations"] == 1 and failed.status is Status.FAILED
    assert not hasattr(t.dataset, "read_rules")  # hidden: no method


def test_tables_and_scopes_complete(t):
    from debox.cli.complete import candidates
    from debox.session import operations

    def complete(*words: str) -> list[str]:
        return candidates(["--tenant", "t", *words], operations())

    assert complete("dataset", "profile", "sa") == ["sales.people"]
    assert complete("dataset", "check", "sa") == ["sales.people"]
    ok(t.dispatch("storage.create", scope="work/rules"))
    assert "work/rules" in complete("dataset", "check", "sales.people", "--rules-scope", "")
    assert "read-rules" not in complete("dataset", "")


# -- the CLI -------------------------------------------------------------------------------


@pytest.fixture
def cli(t, cli):
    """The shared `cli` fixture, after `t` has written sales.people."""
    return cli


def test_cli_check_prints_verdicts_and_exits_1(cli):
    rules = '[{"type": "unique", "columns": ["id"]}, {"type": "row_count", "min": 1}]'
    code, out, err = cli("dataset", "check", "sales.people", "--rules", rules)
    assert code == 1  # a failed rule: the CLI's generic failure code
    assert "duplicates" in out or "violations" in out  # the verdict table is on stdout
    assert "unique" in out and "row_count" in out
    assert "RULE_FAILED" in err and "hint:" in err and "RULE_FAILED" not in out
    code, out, err = cli("dataset", "check", "sales.people", "--rules", rules, "--json")
    assert code == 1 and err == ""
    data = json.loads(out)
    assert data["status"] == "failed" and data["report"]["verdicts"][0]["violations"] == 1
    assert data["errors"][0]["code"] == "RULE_FAILED"


def test_cli_check_passing_exits_0_and_a_rules_file_works(cli, t, rules_scope):
    put_rules(t, rules_scope, "people.toml", RULES_TOML)
    code, out, err = cli(
        "dataset", "check", "sales.people", "--rules-scope", rules_scope, "--rules-file",
        "people.toml",
    )  # fmt: skip
    assert code == 0, err
    assert "not_null" in out and "row_count" in out


def test_cli_check_without_rules_says_how(cli):
    code, out, err = cli("dataset", "check", "sales.people")
    assert code == 2 and out == "" and "RULES_REQUIRED" in err and "--rules-file" in err


def test_cli_profile_prints_the_columns(cli):
    code, out, err = cli("dataset", "profile", "sales.people")
    assert code == 0, err
    assert "column_name" in out and "null_percentage" in out


def test_failed_check_keeps_restricted_classification(t):
    ok(s_create_lake(t, "hr", "restricted"))
    ok(write(t, "hr.staff", pa.table({"id": [1, 1]}), allow_classification="restricted"))
    res = check(t, "hr.staff", rules=[{"type": "unique", "columns": ["id"]}])
    assert res.status is Status.FAILED and res.classification == "restricted"
    assert verdicts(res)[0]["violations"] == 1


def test_sql_rule_cannot_read_a_lake_table_that_is_not_a_target(t):
    ok(write(t, "sales.other", people()))
    rule = {"type": "sql", "sql": "SELECT * FROM sales.other"}
    assert error(check(t, rules=[rule])).code == "INVALID_RULES"


def test_a_facade_hides_as_rows_from_dir(t):
    assert "as_rows" not in dir(t.storage) and "create" in dir(t.storage)
