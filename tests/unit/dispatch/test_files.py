"""FileSource, FileTarget, format options, safe names and the planner's file helpers."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from debox.contracts import Status
from debox.core.config import Classification, ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params, describe
from debox.core.tenant import TenantContext, debox_home
from debox.dispatch import (
    Dispatcher,
    Handler,
    HandlerContext,
    ModuleSpec,
    NullRunStore,
    Outcome,
    Request,
)
from debox.dispatch.files import (
    CsvOptions,
    ExcelOptions,
    FileSource,
    FileTarget,
    JsonOptions,
    ParquetOptions,
    XmlOptions,
    arrow_type,
    check_folder,
    download_report,
    fill_dir_template,
    fill_name_template,
    format_of,
    planned_dir,
    planned_name,
    planned_path,
    safe_name,
    staged_name,
)
from debox.dispatch.planner import Plan, Planner, call_of
from debox.dispatch.wire import fields_from_json, fields_to_json

NOW = datetime(2026, 12, 7, 9, 5, 3)
SEEN: list[tuple[str, str | None, dict]] = []  # (operation, caller, params)


def code_of(exc: pytest.ExceptionInfo[DeboxError]) -> str:
    return exc.value.code


# -- FileSource ---------------------------------------------------------------------------


def test_file_source_needs_scope_name_or_outside():
    FileSource(scope="raw", name="a.csv").check()
    FileSource(outside="C:/data/a.csv").check()
    for bad in (
        FileSource(),
        FileSource(scope="raw"),
        FileSource(name="a.csv"),
        FileSource(scope="raw", name="a.csv", outside="/x/a.csv"),
        FileSource(scope="raw", name="2026/a.csv"),  # the folder belongs in dir
    ):
        with pytest.raises(DeboxError) as e:
            bad.check()
        assert e.value.code == "INVALID_PARAMS" and e.value.hint


def test_options_block_for_other_format_refused():
    FileSource(scope="s", name="a.csv", csv={"delimiter": ";"}).check()
    FileSource(scope="s", name="a.xlsx", excel=ExcelOptions(sheet="Q1")).check()
    with pytest.raises(DeboxError) as e:
        FileSource(scope="s", name="a.csv", excel={"sheet": "Q1"}).check()
    assert e.value.code == "INVALID_PARAMS" and "excel" in e.value.message and e.value.hint
    with pytest.raises(DeboxError) as e:  # a typo in a block is reported too
        FileSource(scope="s", name="a.csv", csv={"delimeter": ";"}).check()
    assert e.value.code == "INVALID_CONFIG" and "delimiter" in (e.value.hint or "")
    with pytest.raises(DeboxError) as e:  # nothing says which format the block is for
        FileSource(scope="s", name="data", csv={"header": False}).check()
    assert e.value.code == "INVALID_PARAMS" and "format" in e.value.hint
    with pytest.raises(DeboxError) as e:
        FileSource(scope="s", name="a.parquet", csv={"header": False}).check()
    assert "no options" in e.value.hint


def test_format_from_extension():
    assert FileSource(scope="s", name="a.CSV").source_format() == "csv"
    assert FileSource(scope="s", name="orders_*.xlsx").source_format() == "xlsx"
    assert FileSource(outside=r"C:\in\a.jsonl").source_format() == "jsonl"
    assert FileSource(scope="s", name="a.txt", format="csv").source_format() == "csv"
    with pytest.raises(DeboxError) as e:
        FileSource(scope="s", name="a.txt").source_format()
    assert e.value.code == "FORMAT_REQUIRED" and "format='csv'" in e.value.hint
    assert e.value.category is ErrorCategory.INVALID_INPUT


def test_options_defaults_and_blocks():
    assert CsvOptions() == CsvOptions(
        delimiter=",", quote='"', header=True, encoding="utf-8", skip_rows=0, null_values=("",)
    )
    assert ExcelOptions().header_row == 1 and JsonOptions().records is None
    assert XmlOptions(records="//row").records == "//row"
    assert ParquetOptions().compression == "zstd"
    src = FileSource(scope="s", name="a.csv", csv={"delimiter": ";"})
    assert src.options() == CsvOptions(delimiter=";")
    assert FileSource(scope="s", name="a.parquet").options() is None
    with pytest.raises(DeboxError) as e:
        CsvOptions(delimiter=";;")
    assert e.value.code == "INVALID_CONFIG"
    with pytest.raises(DeboxError):
        XmlOptions(records=1)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("string", "string"),
        ("int64", "int64"),
        ("double", "double"),
        ("bool", "bool"),
        ("date32", "date32[day]"),
        ("decimal128(10, 2)", "decimal128(10, 2)"),
        ("decimal128(38,4)", "decimal128(38, 4)"),
        ("timestamp[us]", "timestamp[us]"),
        ("timestamp[ms, tz=UTC]", "timestamp[ms, tz=UTC]"),
        ("timestamp[us, tz=Europe/Paris]", "timestamp[us, tz=Europe/Paris]"),
        ("time64[us]", "time64[us]"),
    ],
)
def test_arrow_type_reads_type_names(text, expected):
    assert str(arrow_type(text)) == expected


@pytest.mark.parametrize(
    ("text", "near"),
    [
        ("int46", "int64"),
        ("strng", "string"),
        ("decimal128(39, 2)", "decimal128(38, 2)"),
        ("decimal128(5, 9)", "decimal128(38, 2)"),
        ("timestamp[us, tz=Mars/Base]", "timestamp[us, tz=UTC]"),
        ("", "string"),
    ],
)
def test_arrow_type_refuses_unknown_names_with_close_ones(text, near):
    with pytest.raises(DeboxError) as e:
        arrow_type(text)
    assert e.value.code == "INVALID_PARAMS" and near in e.value.hint


def test_options_the_readers_need():
    """The option blocks carry what a reader needs to be fixable: column types, JSON's
    flattening and sample, Excel's skipped rows (C6)."""
    csv = CsvOptions(types={"amount": "decimal128(10, 2)", "code": "string"})
    assert csv.types == {"amount": "decimal128(10, 2)", "code": "string"}
    assert CsvOptions().types == {} and CsvOptions(encoding="cp1252").encoding == "cp1252"
    with pytest.raises(DeboxError) as e:
        CsvOptions(types={"amount": "int46"})
    assert e.value.code == "INVALID_PARAMS" and "amount" in e.value.message
    assert "int64" in e.value.hint
    with pytest.raises(DeboxError) as e:  # a codec Python does not know
        CsvOptions(encoding="utf-9")
    assert e.value.code == "INVALID_CONFIG" and "cp1252" in e.value.hint
    json_ = JsonOptions()
    assert (json_.records, json_.flatten, json_.types, json_.sample_rows) == (
        None,
        "dotted",
        {},
        10_000,
    )
    assert JsonOptions(flatten="struct", types={"id": "string"}).flatten == "struct"
    for bad in ({"sample_rows": 0}, {"flatten": "flat"}, {"records": ""}, {"types": {"a": "x"}}):
        with pytest.raises(DeboxError) as e:
            JsonOptions.from_dict(bad)
        assert e.value.code in ("INVALID_CONFIG", "INVALID_PARAMS") and e.value.hint
    assert ExcelOptions(skip_rows=2).skip_rows == 2 and ExcelOptions().skip_rows == 0
    with pytest.raises(DeboxError) as e:
        ExcelOptions(skip_rows=-1)
    assert e.value.code == "INVALID_CONFIG"


def test_excel_sheet_is_a_name_or_a_position_from_zero():
    assert ExcelOptions(sheet=1).sheet == 1 and ExcelOptions(sheet="Q1").sheet == "Q1"
    assert ExcelOptions.from_dict({"sheet": 0}).sheet == 0  # JSON on the CLI
    for bad in ({"sheet": -1}, {"sheet": ""}, {"sheet": True}):
        with pytest.raises(DeboxError) as e:
            ExcelOptions.from_dict(bad)
        assert e.value.code == "INVALID_CONFIG" and e.value.hint, bad


@pytest.mark.parametrize(
    ("text", "bounds"),
    [
        ("B2:F100", (2, 2, 6, 100)),
        ("b2:f100", (2, 2, 6, 100)),
        ("$A$1:$C$9", (1, 1, 3, 9)),
        ("F100:B2", (2, 2, 6, 100)),  # the same cells, whichever corner comes first
        ("A1:XFD1048576", (1, 1, 16_384, 1_048_576)),
    ],
)
def test_excel_range_gives_its_bounds(text, bounds):
    assert ExcelOptions(range=text).bounds() == bounds
    assert ExcelOptions().bounds() is None


@pytest.mark.parametrize("text", ["B2", "A:C", "B0:C3", "A1:XFE2", "A1:B1048577", "x", ""])
def test_excel_range_that_names_no_cells_is_refused(text):
    with pytest.raises(DeboxError) as e:
        ExcelOptions(range=text)
    assert e.value.code == "INVALID_CONFIG" and "B2:F100" in e.value.hint


def test_excel_range_and_header_row_are_not_both_given():
    """A range's first row is its header: a header_row beside it would be ignored."""
    with pytest.raises(DeboxError) as e:
        ExcelOptions(range="A3:F9", header_row=3)
    assert e.value.code == "INVALID_CONFIG" and "first row" in e.value.hint


@pytest.mark.parametrize(
    ("records", "steps"),
    [
        ("orders/order", ((False, "orders"), (False, "order"))),
        ("/orders/order", ((False, "orders"), (False, "order"))),
        ("//order", ((True, "order"),)),
        ("//orders/order", ((True, "orders"), (False, "order"))),
        ("orders//order", ((False, "orders"), (True, "order"))),
        ("o:orders/o:order", ((False, "orders"), (False, "order"))),  # namespaces left out
        (" Bestellungen/Größe ", ((False, "Bestellungen"), (False, "Größe"))),
        ("a.b/c-d/_e", ((False, "a.b"), (False, "c-d"), (False, "_e"))),
    ],
)
def test_xml_records_is_a_path_of_element_names(records, steps):
    assert XmlOptions(records=records).steps() == steps


@pytest.mark.parametrize(
    ("records", "why"),
    [
        ("orders/order[1]", "predicate"),
        ("orders/order[@id='7']", "predicate"),
        ("orders/@id", "attribute"),
        ("orders/*", "wildcard"),
        ("orders/../order", "relative"),
        ("orders/text()", "function"),
        ("child::order", "axis"),
        ("orders/order | x", "not an element name"),
        ("orders/", "ends with /"),
        ("orders///order", "ends with /"),
        ("//", "ends with /"),
        ("", "ends with /"),
    ],
)
def test_xml_records_refuses_what_is_not_a_path_of_names(records, why):
    with pytest.raises(DeboxError) as e:
        XmlOptions(records=records)
    assert (e.value.code, e.value.category) == (
        "XML_RECORDS_UNSUPPORTED",
        ErrorCategory.UNSUPPORTED,
    )
    assert why in e.value.message and "orders/order" in (e.value.hint or "")
    with pytest.raises(DeboxError) as e:  # refused while a call is checked, before it runs
        FileSource(scope="s", name="a.xml", xml={"records": records}).check()
    assert e.value.code == "XML_RECORDS_UNSUPPORTED"


def test_xml_types_name_arrow_types():
    assert XmlOptions(records="a/b").types == {}
    assert XmlOptions(records="a/b", types={"id": "int64"}).types == {"id": "int64"}
    with pytest.raises(DeboxError) as e:
        XmlOptions(records="a/b", types={"id": "int46"})
    assert e.value.code == "INVALID_PARAMS" and "int64" in e.value.hint


def test_xlsm_workbooks_are_excel():
    assert format_of("book.xlsm") == "xlsx" and format_of("BOOK.XLSM") == "xlsx"
    assert FileSource(scope="s", name="b.xlsm", excel={"sheet": 0}).options() == ExcelOptions(
        sheet=0
    )


def test_json_options_apply_to_json_lines_without_records():
    lines = FileSource(scope="s", name="a.jsonl", json={"flatten": "none", "sample_rows": 5})
    lines.check()
    assert lines.options() == JsonOptions(flatten="none", sample_rows=5)
    assert FileSource(scope="s", name="a.ndjson").options() == JsonOptions()
    with pytest.raises(DeboxError) as e:
        FileSource(scope="s", name="a.jsonl", json={"records": "data.items"}).check()
    assert e.value.code == "INVALID_PARAMS" and "drop records" in e.value.hint
    FileSource(scope="s", name="a.json", json={"records": "data.items"}).check()


def test_file_source_completes_dir_and_name_as_scope_paths():
    fields = {f.name: f for f in describe(FileSource)}
    assert fields["dir"].complete == "scope_path" and fields["name"].complete == "scope_path"


# -- templates and names ------------------------------------------------------------------


def test_dir_template_filled_at_plan_time():
    got = fill_dir_template("orders/{date}/{time}/{run_id}", run_id="R1", now=NOW)
    assert got == "orders/2026-12-07/090503/R1"
    assert fill_dir_template("plain", run_id="R1", now=NOW) == "plain"
    name = fill_name_template("{stem}_{date}{ext}", source_name="orders.csv", run_id="R1", now=NOW)
    assert name == "orders_2026-12-07.csv"
    assert fill_name_template("{name}", source_name="a.tar.gz", run_id="R", now=NOW) == "a.tar.gz"


def test_name_template_unknown_placeholder_refused():
    with pytest.raises(DeboxError) as e:
        fill_name_template("{stem}_{when}.csv", source_name="a.csv", run_id="R", now=NOW)
    assert e.value.code == "INVALID_PARAMS" and "{when}" in e.value.message
    for valid in ("{date}", "{time}", "{run_id}", "{name}", "{stem}", "{ext}"):
        assert valid in e.value.hint
    with pytest.raises(DeboxError) as e:  # {name} is not known for a folder
        fill_dir_template("{name}", run_id="R", now=NOW)
    assert e.value.code == "INVALID_PARAMS" and "{date}" in e.value.hint
    assert "{name}" not in e.value.hint


def test_a_name_with_no_source_has_only_the_folder_placeholders():
    """files.write names a file it makes from a value: there is no source name to take."""
    got = fill_name_template("orders_{date}_{run_id}.csv", source_name=None, run_id="R", now=NOW)
    assert got == "orders_2026-12-07_R.csv"
    with pytest.raises(DeboxError) as e:
        fill_name_template("{stem}.csv", source_name=None, run_id="R", now=NOW)
    assert e.value.code == "INVALID_PARAMS" and "{stem}" in e.value.message
    assert "{run_id}" in e.value.hint and "{name}" not in e.value.hint


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("../../etc/passwd", "passwd"),
        ("a:b.csv", "a_b.csv"),
        ("C:\\temp\\x.csv", "x.csv"),
        ('a<b>c"d|e?f*g.txt', "a_b_c_d_e_f_g.txt"),
        ("bell\x07.txt", "bell_.txt"),
        ("report.csv. ", "report.csv"),
        ("ok name.csv", "ok name.csv"),
        ("CON.txt", "INVALID_NAME"),
        ("nul", "INVALID_NAME"),
        ("Com1.tar.gz", "INVALID_NAME"),
        ("dir/lpt9.csv", "INVALID_NAME"),
        ("com0.csv", "INVALID_NAME"),
        ("LPT0", "INVALID_NAME"),
        ("com¹.txt", "INVALID_NAME"),
        ("LPT³", "INVALID_NAME"),
        ("conin$", "INVALID_NAME"),
        ("CONOUT$.log", "INVALID_NAME"),
        ("clock$.csv", "INVALID_NAME"),
        ("com10.csv", "com10.csv"),
        ("", "INVALID_NAME"),
        ("..", "INVALID_NAME"),
        ("a/", "INVALID_NAME"),
        ("x" * 300, "INVALID_NAME"),
    ],
)
def test_safe_name_cases(raw, expected):
    if expected == "INVALID_NAME":
        with pytest.raises(DeboxError) as e:
            safe_name(raw)
        assert e.value.code == "INVALID_NAME" and e.value.hint
    else:
        assert safe_name(raw) == expected
    assert safe_name("x" * 255) == "x" * 255


# -- the planner's helpers ----------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class ScopeP(Params):
    scope: str


@dataclass(frozen=True, kw_only=True)
class WriteP(Params):
    scope: str
    path: str
    if_exists: str = "fail"
    allow_classification: str | None = None
    classification: str | None = None
    from_file: str | None = None


@dataclass(frozen=True, kw_only=True)
class CopyP(Params):
    scope: str
    source: str
    path: str | None = None


class Show(Handler):
    """Show a scope."""

    name = "storage.show"
    module = "storage"
    params_cls = ScopeP
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        SEEN.append((self.name, request.caller, {"scope": request.params.scope}))
        if request.params.scope == "gone":
            raise DeboxError(
                ErrorCategory.NOT_FOUND,
                "SCOPE_NOT_FOUND",
                "no scope 'gone'",
                "Run: debox storage list",
            )
        if request.params.scope == "bytes":
            return Outcome(report={"data": b"s3cret-bytes"})
        if request.params.scope == "object":
            return Outcome(report={"when": datetime(2026, 1, 1)})
        return Outcome(
            report={"classification": "internal", "folder": Path("/files/raw")}  # a Path, as real
        )


class Write(Handler):
    """Write a file."""

    name = "storage.write_file"
    module = "storage"
    params_cls = WriteP
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome()


class CopyIn(Handler):
    """Copy a file in."""

    name = "storage.copy_in"
    module = "storage"
    params_cls = CopyP
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        p = request.params
        SEEN.append((self.name, request.caller, {"scope": p.scope, "source": p.source}))
        return Outcome(report={"path": p.path or Path(p.source).name})


@dataclass(frozen=True, kw_only=True)
class TableP(Params):
    table: str
    mode: str = "append"
    keys: tuple[str, ...] = ()
    allow_classification: str | None = None
    classification: str | None = field(default=None, metadata={"internal": True})
    level_from: str | None = field(default=None, metadata={"internal": True})


class DatasetWrite(Handler):
    """Write a lake table."""

    name = "dataset.write"
    module = "dataset"
    params_cls = TableP
    safety_tier = "S1"
    runs_in = "runtime"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome()


class Dl(Handler):
    """A download, for planning."""

    name = "fake.dl"
    module = "fake"
    safety_tier = "S1"
    runs_in = "runtime"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome()


DATASET = ModuleSpec("dataset", ModuleConfig, (DatasetWrite,))
STORAGE = ModuleSpec("storage", ModuleConfig, (Show, Write, CopyIn))
FAKE = ModuleSpec("fake", ModuleConfig, (Dl,))
EXEC = ModuleSpec("exec", ModuleConfig, (), executor=lambda ctx: None)


@pytest.fixture(autouse=True)
def _reset():
    SEEN.clear()


def planner(*specs: ModuleSpec, root: Path = Path("/nowhere/tenants/acme"), **kw) -> Planner:
    t = TenantContext("acme", root, "dev", False)
    d = Dispatcher(t, {}, NullRunStore())
    for spec in (STORAGE, FAKE, EXEC, *specs):
        d.register(spec)
    ctx = HandlerContext(d.tenant, ModuleConfig(), "fake", d)
    return Planner(ctx, run_id="R1", temp_scope=kw.pop("temp_scope", None), **kw)


@pytest.fixture
def plan_clock(monkeypatch):
    """Main's clock when a plan starts: every plan made in the test is planned at NOW."""
    from debox.dispatch import planner as planner_module

    monkeypatch.setattr(planner_module, "_local_now", lambda: NOW)


def folder_grants(plan: Plan):
    return [(g.path_under, g.call.params) for g in plan.deferred]


def test_download_targets_grant_folder_and_classification(plan_clock):
    p = planner()
    target = FileTarget(to_scope="raw", to_dir="orders/{date}/{run_id}", if_exists="overwrite")
    to_dir = p.download_targets(target, classification="internal")
    assert to_dir == "orders/2026-12-07/R1"
    plan = p.finish()
    assert ("storage.show", "fake", {"scope": "raw"}) in SEEN
    (show,) = [a for a in plan.answers if a.call.operation == "storage.show"]
    assert show.report["classification"] == "internal"
    assert show.report["folder"] == str(Path("/files/raw"))  # a Path is stored as text
    json.dumps(dict(show.report))
    ((under, params),) = folder_grants(plan)
    assert under == to_dir
    assert params["scope"] == "raw" and params["if_exists"] == "overwrite"
    # the grant matches what a runtime later writes inside the folder
    from debox.dispatch.grants import Grants

    grants = Grants(
        operation="fake.dl", run_id="R1", temp="", deferred=plan.deferred, named=frozenset()
    )
    later = {**params, "path": f"{to_dir}/a.csv"}
    assert grants.match("fake", "storage.write_file", later) == "deferred"
    with pytest.raises(DeboxError):
        grants.match("fake", "storage.write_file", {**later, "if_exists": "fail"})


def test_download_targets_dry_run_defers_nothing():
    for kw, target in (
        ({}, FileTarget(to_scope="raw", dry_run=True)),
        ({"dry_run": True}, FileTarget(to_scope="raw")),
        ({"explain": True}, FileTarget(to_scope="raw")),
    ):
        p = planner(**kw)
        assert p.download_targets(target, classification="internal") == ""
        assert p.finish().deferred == ()
    # explain names the folder write it leaves out; a call that is a dry run itself has none
    p = planner(explain=True)
    p.download_targets(FileTarget(to_scope="raw"), classification="internal")
    ((grant, under),) = [(g.call, g.path_under) for g in p.finish().would_defer]
    assert (grant.operation, grant.params["scope"], under) == ("storage.write_file", "raw", "")
    p = planner(explain=True)
    p.download_targets(FileTarget(to_scope="raw", dry_run=True), classification="internal")
    assert p.finish().would_defer == ()
    # the scope is still checked
    with pytest.raises(DeboxError) as e:
        planner(dry_run=True).download_targets(
            FileTarget(to_scope="gone", dry_run=True), classification="internal"
        )
    assert e.value.code == "SCOPE_NOT_FOUND"


def test_download_targets_missing_scope_hints_storage_create():
    with pytest.raises(DeboxError) as e:
        planner().download_targets(FileTarget(to_scope="gone"), classification="internal")
    assert e.value.code == "SCOPE_NOT_FOUND"
    assert "debox storage create gone" in e.value.hint
    assert e.value.category is ErrorCategory.NOT_FOUND


@pytest.mark.parametrize("bad", ["..", "a/../b", "/abs", "a\\b", "C:/x", "C:\\x", "../x"])
def test_download_targets_refuses_a_folder_no_grant_can_match(bad):
    p = planner()
    with pytest.raises(DeboxError) as e:
        p.download_targets(FileTarget(to_scope="raw", to_dir=bad), classification="internal")
    assert e.value.code == "INVALID_PARAMS" and e.value.hint
    assert p.finish().deferred == ()


def test_download_targets_unknown_placeholder_refused():
    with pytest.raises(DeboxError) as e:
        planner().download_targets(
            FileTarget(to_scope="raw", to_dir="x/{stem}"), classification="internal"
        )
    assert e.value.code == "INVALID_PARAMS"


def test_stage_skipped_on_explain_and_dry_run():
    for kw in ({"explain": True}, {"dry_run": True}):
        p = planner(temp_scope="tmp1", **kw)
        assert p.stage("C:/data/in.csv") == "in.csv"
        assert SEEN == []
        assert p.finish().staged == ()


def test_stage_copies_into_temp_scope_as_the_executor(tmp_path, monkeypatch):
    (tmp_path / "in.csv").write_bytes(b"x")
    monkeypatch.chdir(tmp_path)
    p = planner(temp_scope="tmp1")
    assert p.stage("in.csv") == "in.csv"
    # copy_in gets the absolute path: never taken for its SCOPE:PATH form
    source = str(tmp_path / "in.csv")
    assert [("storage.copy_in", "exec", {"scope": "tmp1", "source": source})] == SEEN
    assert p.finish().staged == ("in.csv",)


def test_stage_of_a_missing_file_says_how_to_read_a_scope_s_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for path, scope_form in (("raw:a.csv", True), (str(tmp_path / "gone.csv"), False)):
        with pytest.raises(DeboxError) as e:
            planner(temp_scope="tmp1").stage(path)
        assert (e.value.code, e.value.category) == ("FILE_NOT_FOUND", ErrorCategory.NOT_FOUND)
        assert ("debox files fetch-all SCOPE PATH" in e.value.hint) is scope_form
    assert SEEN == []


def test_staged_name_is_the_name_copy_in_gives():
    assert staged_name("C:/data/in.csv") == "in.csv"
    assert staged_name("/data/in.csv") == "in.csv"
    assert staged_name("data/sub/../in.csv") == "in.csv"
    assert staged_name("data/in.csv/.") == "in.csv"  # as made absolute, not as typed
    p = planner(temp_scope="tmp1", explain=True)
    assert p.stage("data/in.csv/.") == "in.csv"


def test_stage_refuses_debox_state_other_tenants_and_folders_even_on_explain(tmp_path):
    """What copy_in would refuse is refused while planning, before anything is copied, and
    explain refuses it too (it checks where the path is, never whether it exists)."""
    home = debox_home()
    own = home / "tenants" / "acme"
    for made in (
        home / "tenants" / "other" / "files" / "a.csv",
        own / "files" / "raw" / "a.csv",
        own / "catalogs" / "storage.sqlite",
    ):
        made.parent.mkdir(parents=True, exist_ok=True)
        made.write_bytes(b"x")
    (tmp_path / "drop").mkdir()
    cases = [
        (home / "tenants" / "other" / "files" / "a.csv", "OTHER_TENANT_PATH"),
        (home / "tenants" / "other" / "files" / "missing.csv", "OTHER_TENANT_PATH"),
        (own / "files" / "raw" / "a.csv", "INVALID_PARAMS"),
        (own / "catalogs" / "storage.sqlite", "DEBOX_STATE_PATH"),
        (home / "notes.csv", "DEBOX_STATE_PATH"),
        (tmp_path / "drop", "OUTSIDE_NOT_A_FILE"),
    ]
    for kw in ({}, {"explain": True}, {"dry_run": True}):
        for path, code in cases:
            p = planner(root=own, temp_scope="tmp1", **kw)
            with pytest.raises(DeboxError) as e:
                p.stage(str(path))
            assert e.value.code == code, (path, kw)
            assert e.value.hint
    assert SEEN == []  # nothing was copied
    # a file outside DEBOX_HOME, missing or not, passes on explain
    assert planner(root=own, temp_scope="tmp1", explain=True).stage(str(tmp_path / "a.csv"))


def test_format_of_and_options_for_a_format():
    assert format_of("orders_*.CSV") == "csv" and format_of("a.ndjson") == "jsonl"
    assert format_of("orders_*") is None and format_of("a.txt") is None
    src = FileSource(scope="s", name="orders_*")
    assert src.options("csv") == CsvOptions() and src.options("parquet") is None
    assert FileSource(scope="s", name="a.csv").options() == CsvOptions()


def test_stage_without_temp_scope_refused_with_hint():
    with pytest.raises(DeboxError) as e:
        planner().stage("/data/in.csv")
    assert e.value.code == "STAGE_WITHOUT_TEMP" and e.value.hint
    assert SEEN == []


def test_stage_without_an_executor_refused():
    t = TenantContext("acme", Path("/nowhere/tenants/acme"), "dev", False)
    d = Dispatcher(t, {}, NullRunStore())
    for spec in (STORAGE, FAKE):
        d.register(spec)
    p = Planner(HandlerContext(d.tenant, ModuleConfig(), "fake", d), run_id="R", temp_scope="t")
    with pytest.raises(DeboxError) as e:
        p.stage("/data/in.csv")
    assert e.value.code == "NO_EXECUTOR"


@dataclass(frozen=True, kw_only=True)
class FetchP(Params):
    to: str | None = None
    mode: str = "append"
    keys: tuple[str, ...] = ()
    allow_classification: str | None = None


def test_fetch_targets_plans_dataset_write_when_registered():
    p = planner(DATASET)
    p.fetch_targets(FetchP(to="sales.orders", mode="merge", keys=("id",)))
    (child,) = p.finish().children
    assert child.operation == "dataset.write"
    assert child.params == {
        "table": "sales.orders",
        "mode": "merge",
        "keys": ["id"],
        "allow_classification": None,
        "classification": None,  # the rows' level: none named, so internal
        "level_from": None,
    }
    p = planner(DATASET)
    target = FetchP(to="sales.orders", allow_classification="secret")
    p.fetch_targets(target, classification="confidential", level_from="lake crm")
    (child,) = p.finish().children
    assert (child.params["allow_classification"], child.params["classification"]) == (
        "secret",
        "confidential",
    )
    assert child.params["level_from"] == "lake crm"
    p = planner(DATASET)
    p.fetch_targets(FetchP())  # no `to`: nothing planned
    assert p.finish().children == ()


def test_fetch_targets_needs_dataset_without_the_plugin():
    with pytest.raises(DeboxError) as e:
        planner().fetch_targets(FetchP(to="sales.orders"))
    assert e.value.code == "NEEDS_DATASET" and e.value.category is ErrorCategory.UNSUPPORTED
    assert "fetch_all" in e.value.hint


def test_ask_stores_answers_as_json():
    p = planner()
    report = p.ask("storage.show", scope="raw")
    assert report["folder"] == str(Path("/files/raw"))
    (answer,) = p.finish().answers
    json.dumps(dict(answer.report))


# -- download_report ----------------------------------------------------------------------


def effect(rel: str, *, scope="raw", action="written", **extra) -> dict:
    return {
        "path": f"/files/{scope}/{rel}",
        "scope": scope,
        "rel_path": rel,
        "size": 5,
        "sha256": "ab" * 32,
        "action": action,
        **extra,
    }


def test_download_report_one_row_per_file_in_order():
    outcome = Outcome(
        Status.SUCCESS,
        report={
            "effects": [
                effect("orders/2026-12-07/a.csv", source="a.csv"),
                effect("b.csv", action="overwritten"),
                effect("c.csv", action="skipped"),
                {"unrelated": True},  # an effect that is not a file
            ]
        },
    )
    rows = download_report(outcome)
    assert rows == [
        {
            "source": "a.csv",
            "to_scope": "raw",
            "to_dir": "orders/2026-12-07",
            "to_name": "a.csv",
            "size": 5,
            "sha256": "ab" * 32,
            "action": "written",
        },
        {
            "source": None,
            "to_scope": "raw",
            "to_dir": "",
            "to_name": "b.csv",
            "size": 5,
            "sha256": "ab" * 32,
            "action": "overwritten",
        },
        {**rows[1], "to_name": "c.csv", "action": "skipped"},
    ]
    assert download_report(Outcome(report={})) == []


def test_download_report_reads_real_storage_write_reports():
    import hashlib

    from debox.testing import inline_session

    with inline_session("t") as s:
        s.dispatch("storage.create", scope="raw").raise_for_error()
        first = s.dispatch("storage.write_file", b"abc", scope="raw", path="in/a.csv")
        again = s.dispatch(
            "storage.write_file", b"abcd", scope="raw", path="in/a.csv", if_exists="overwrite"
        )
    rows = download_report(Outcome(report={"effects": [first.report, again.report]}))
    assert [(r["to_scope"], r["to_dir"], r["to_name"], r["action"]) for r in rows] == [
        ("raw", "in", "a.csv", "written"),
        ("raw", "in", "a.csv", "overwritten"),
    ]
    assert rows[0]["sha256"] == hashlib.sha256(b"abc").hexdigest() and rows[1]["size"] == 4


# -- fix round 1 ----------------------------------------------------------------------------


@pytest.mark.parametrize(("scope", "kind"), [("bytes", "bytes"), ("object", "datetime")])
def test_ask_refuses_a_report_json_cannot_carry(scope, kind):
    with pytest.raises(DeboxError) as e:
        planner().ask("storage.show", scope=scope)
    assert e.value.code == "NOT_JSON" and kind in e.value.message and e.value.hint
    assert "storage.show" in e.value.message
    assert "s3cret" not in e.value.message and "2026" not in e.value.message


def test_to_json_refuses_unknown_types_and_keeps_json_ones():
    from debox.dispatch.wire import to_json

    assert to_json({"a": (1, 2.5, None, True, "x"), "p": Path("a"), "s": {2, 1}}) == {
        "a": [1, 2.5, None, True, "x"],
        "p": "a",
        "s": [1, 2],
    }
    with pytest.raises(DeboxError) as e:
        to_json({"x": [object()]})
    assert e.value.code == "NOT_JSON" and "object" in e.value.message


def test_download_report_malformed_effect_is_a_hinted_error():
    bad = {"rel_path": "a.csv", "scope": "raw"}  # no size, hash or action
    with pytest.raises(DeboxError) as e:
        download_report(Outcome(report={"effects": [bad]}))
    assert e.value.code == "BAD_EFFECT_REPORT" and e.value.hint
    assert e.value.category is ErrorCategory.INTERNAL
    assert "size" in e.value.message


def test_file_source_refuses_empty_names_and_dir_with_outside():
    for bad in (
        FileSource(outside=""),
        FileSource(scope="", name="a.csv"),
        FileSource(scope="raw", name=""),
        FileSource(outside="/x/a.csv", dir="sub"),
    ):
        with pytest.raises(DeboxError) as e:
            bad.check()
        assert e.value.code == "INVALID_PARAMS" and e.value.hint


def test_safe_name_s_hint_lists_every_reserved_name():
    with pytest.raises(DeboxError) as e:
        safe_name("conout$.txt")
    for name in ("com0-9", "lpt0-9", "com¹-³", "lpt¹-³", "conin$", "conout$", "clock$"):
        assert name in e.value.hint


@pytest.mark.parametrize("folder", ["./out", "out/./", "out/con", "out/x.", "a/" + "x" * 256])
def test_check_folder_s_hint_is_about_the_folder(folder):
    """A folder name check_folder refuses gets a folder's hint naming its own param, never
    safe_name's about `to_name`."""
    with pytest.raises(DeboxError) as e:
        check_folder(folder, "to_dir")
    assert e.value.code == "INVALID_NAME" and "folder" in e.value.message
    assert "to_name" not in e.value.hint and "to_dir='orders/2026'" in e.value.hint


def test_safe_name_limit_counts_utf8_bytes():
    assert safe_name("é" * 127) == "é" * 127  # 254 bytes
    with pytest.raises(DeboxError) as e:
        safe_name("é" * 128)  # 256 bytes, 128 characters
    assert e.value.code == "INVALID_NAME" and "bytes" in e.value.message
    assert safe_name("é") == "é"  # no normalization


@pytest.mark.parametrize("bad", ["con/x", "orders/nul.d", "a<b", "a/b?", "a./b", "x/ "])
def test_download_targets_checks_each_folder_name(bad):
    p = planner()
    with pytest.raises(DeboxError) as e:
        p.download_targets(FileTarget(to_scope="raw", to_dir=bad), classification="internal")
    assert e.value.code == "INVALID_NAME" and e.value.hint
    assert p.finish().deferred == ()


def test_download_targets_takes_no_clock_of_its_own():
    # the runtime fills from planned_at, so any other time gives a folder no grant matches
    with pytest.raises(TypeError):
        planner().download_targets(FileTarget(to_scope="raw"), classification="internal", now=NOW)  # type: ignore[call-arg]


def test_download_targets_checks_to_name_placeholders_in_main():
    p = planner()
    with pytest.raises(DeboxError) as e:
        p.download_targets(
            FileTarget(to_scope="raw", to_name="{stm}.csv"), classification="internal"
        )
    assert e.value.code == "INVALID_PARAMS" and "{stm}" in e.value.message
    p = planner()
    p.download_targets(
        FileTarget(to_scope="raw", to_name="{stem}_{date}{ext}"), classification="internal"
    )
    assert len(p.finish().deferred) == 1


def test_download_targets_fills_with_the_plan_clock(plan_clock):
    p = planner()
    assert p.download_targets(
        FileTarget(to_scope="raw", to_dir="o/{date}"), classification="internal"
    ) == ("o/2026-12-07")


# -- final fix wave -------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class GetParams(FileTarget):
    names: tuple[str, ...] = ("a.csv",)
    level: Classification = "restricted"  # the source's level
    allow_classification: Classification | None = None
    plain: bool = False  # write without the level: not the call that was planned
    runtime_clock: bool = False  # fill to_dir with the runtime's own clock: not as planned
    staged: bool = False  # hand main the file to move (staged=) instead of to copy (from_file=)


class Get(Handler):
    """Download files of one level into a scope, through download_targets."""

    name = "dlx.download"
    module = "dlx"
    params_cls = GetParams
    safety_tier = "S1"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.download_targets(params, classification=params.level)

    def on_handle(self, request: Request) -> Outcome:
        p = request.params
        level = {} if p.plain else {"classification": p.level}
        folder = (
            fill_dir_template(p.to_dir, run_id=request.run_id, now=datetime.now().astimezone())
            if p.runtime_clock
            else planned_dir(p, request)
        )
        written = []
        for name in p.names:
            staged = self.context.tenant.temp / planned_name(p, request, name)
            staged.write_bytes(name.encode())
            res = self.context.dispatch(
                "storage.write_file",
                check=False,
                scope=p.to_scope,
                path=(
                    f"{folder}/{planned_name(p, request, name)}"
                    if p.runtime_clock
                    else planned_path(p, request, name)
                ),
                **({"staged": str(staged)} if p.staged else {"from_file": str(staged)}),
                if_exists=p.if_exists,
                allow_classification=p.allow_classification,
                **level,
            )
            written.append([e.code for e in res.errors] or res.report["deferred"])
        return Outcome(report={"written": written})


DLX = ModuleSpec("dlx", ModuleConfig, (Get,))


@dataclass(frozen=True, kw_only=True)
class ReadParams(FileSource):
    pass


class Read(Handler):
    """Check a FileSource in the runtime and report its option block."""

    name = "fsrc.read"
    module = "fsrc"
    params_cls = ReadParams
    safety_tier = "S0"
    runs_in = "runtime"

    def on_handle(self, request: Request) -> Outcome:
        request.params.check()
        return Outcome(report={"options": fields_to_json(request.params.options())})


FSRC = ModuleSpec("fsrc", ModuleConfig, (Read,))


@pytest.fixture
def s():
    from debox.testing import inline_session

    with inline_session(modules=(DLX, FSRC)) as session:
        session.dispatch("storage.create", scope="pub", classification="internal").raise_for_error()
        yield session


def test_download_of_stricter_data_is_gated_by_storage_in_main(s):
    folder = Path(s.dispatch("storage.path", scope="pub").report["path"]) / "in"
    res = s.dispatch("dlx.download", to_scope="pub", to_dir="in")
    assert res.status is Status.PARTIAL  # the runtime wrote nothing itself: storage refused
    (e,) = res.errors
    assert e.code == "CLASSIFICATION_BLOCKED" and "allow_classification=restricted" in e.hint
    assert not (folder / "a.csv").exists()

    res = s.dispatch("dlx.download", to_scope="pub", to_dir="in", allow_classification="restricted")
    assert res.status is Status.SUCCESS, res.errors
    (effect,) = res.report["effects"]
    assert effect["classification_override"] == {
        "value": "restricted",
        "scope": "internal",
        "allowed": "restricted",
    }
    assert (folder / "a.csv").read_bytes() == b"a.csv"


def test_download_write_must_carry_the_planned_classification(s):
    res = s.dispatch("dlx.download", to_scope="pub", to_dir="in", level="internal")
    assert res.status is Status.SUCCESS, res.errors
    assert res.report["written"] == [True]
    (effect,) = res.report["effects"]
    assert "classification_override" not in effect

    res = s.dispatch("dlx.download", to_scope="pub", to_dir="in", plain=True)
    assert res.report["written"] == [["NOT_GRANTED"]]  # the grant names the level
    assert "effects" not in res.report


def test_a_date_folder_planned_before_midnight_is_granted_after_it(s, monkeypatch):
    from debox.dispatch import planner as planner_module

    # main plans at 23:59:59 on 1 January, five hours behind UTC (already 2 January there)
    planned = datetime(2020, 1, 1, 23, 59, 59, tzinfo=timezone(timedelta(hours=-5)))
    monkeypatch.setattr(planner_module, "_local_now", lambda: planned)
    folder = Path(s.dispatch("storage.path", scope="pub").report["path"])
    target = {"to_scope": "pub", "to_dir": "in/{date}", "to_name": "{stem}_{time}{ext}"}
    res = s.dispatch("dlx.download", level="internal", **target)  # it runs after midnight
    assert res.status is Status.SUCCESS, res.errors
    assert res.report["written"] == [True]
    assert (folder / "in" / "2020-01-01" / "a_235959.csv").read_bytes() == b"a.csv"
    (row,) = res.report["files"]
    assert (row["to_dir"], row["to_name"]) == ("in/2020-01-01", "a_235959.csv")
    # filled with the runtime's own clock, the folder is another one, which nothing granted
    res = s.dispatch("dlx.download", level="internal", runtime_clock=True, **target)
    assert res.report["written"] == [["NOT_GRANTED"]]


def test_download_into_the_scope_root_is_granted(s):
    folder = Path(s.dispatch("storage.path", scope="pub").report["path"])
    res = s.dispatch("dlx.download", to_scope="pub", level="internal")  # the default to_dir ""
    assert res.status is Status.SUCCESS, res.errors
    assert res.report["written"] == [True]  # not NOT_GRANTED for an absolute "/a.csv"
    assert (folder / "a.csv").read_bytes() == b"a.csv"


@pytest.mark.parametrize("hostile", ["../../escape.csv", "/etc/escape.csv", r"..\..\escape.csv"])
def test_a_hostile_source_name_stays_in_temp_and_lands_under_its_safe_name(s, hostile):
    folder = Path(s.dispatch("storage.path", scope="pub").report["path"])
    res = s.dispatch(
        "dlx.download", to_scope="pub", to_dir="in", level="internal", names=(hostile,)
    )
    assert res.status is Status.SUCCESS, res.errors
    assert res.report["written"] == [True]
    assert (folder / "in" / "escape.csv").read_bytes() == hostile.encode()
    home = Path(os.environ["DEBOX_HOME"])  # nothing was staged outside the call's temp folder
    assert [p for p in home.rglob("escape.csv")] == [folder / "in" / "escape.csv"]


def test_planned_path_joins_the_folder_and_the_name_with_one_slash():
    from debox.dispatch.handler import Planned

    at = datetime(2020, 1, 1, 9, 5, 3, tzinfo=UTC)

    def path(to_dir: str, source: str = "a.csv", **more) -> str:
        params = GetParams(to_scope="pub", to_dir=to_dir, **more)
        request = Request("c", "dlx.download", params, planned=Planned("R0", at))
        return planned_path(params, request, source)

    assert path("") == "a.csv"  # no folder: a relative path, never "/a.csv"
    assert path("in/{date}") == "in/2020-01-01/a.csv"
    assert path("in", "../../x.csv") == "in/x.csv"
    assert path("", to_name="{stem}_{run_id}{ext}") == "a_R0.csv"


def test_planned_dir_needs_a_planned_call():
    request = Request("R1", "dlx.download", GetParams(to_scope="pub", to_dir="in/{date}"))
    for fill in (
        lambda: planned_dir(request.params, request),
        lambda: planned_name(request.params, request, "a.csv"),
    ):
        with pytest.raises(DeboxError) as e:
            fill()
        assert e.value.code == "NOT_PLANNED" and "inline_session" in e.value.hint


def test_planned_name_defaults_to_the_source_name_made_safe():
    from debox.dispatch.handler import Planned

    at = datetime(2020, 1, 1, 9, 5, 3, tzinfo=UTC)
    request = Request("child", "dlx.download", GetParams(to_scope="pub"), planned=Planned("R0", at))
    assert planned_name(request.params, request, "dir/a:b.csv") == "a_b.csv"
    named = GetParams(to_scope="pub", to_dir="x/{run_id}", to_name="{run_id}_{name}")
    request = Request("child", "dlx.download", named, planned=Planned("R0", at))
    # a child's own run id differs: the plan's run id is what main filled in
    assert planned_dir(named, request) == "x/R0"
    assert planned_name(named, request, "a.csv") == "R0_a.csv"


def test_download_targets_defers_the_write_with_the_level():
    p = planner()
    p.download_targets(FileTarget(to_scope="raw", to_dir="x"), classification="confidential")
    ((_, params),) = folder_grants(p.finish())
    assert params["classification"] == "confidential"


@pytest.mark.parametrize(
    "options",
    [
        CsvOptions(delimiter=";", null_values=("", "NA")),
        CsvOptions(),
        ExcelOptions(sheet="Q1", range="A1:C9"),
        ExcelOptions(sheet=2, header_row=2),
        JsonOptions(records="data.rows"),
        JsonOptions(flatten="struct", types={"id": "string"}, sample_rows=5),
        CsvOptions(types={"amount": "decimal128(10, 2)"}),
        ExcelOptions(skip_rows=3),
        XmlOptions(records="//row"),
        XmlOptions(records="orders/order", types={"id": "int64"}),
        ParquetOptions(compression="snappy"),
    ],
)
def test_every_option_class_survives_the_wire(options):
    cls = type(options)
    wire = json.loads(json.dumps(fields_to_json(options)))
    assert cls(**fields_from_json(cls, wire)) == options
    assert cls.from_dict(wire) == options  # a JSON list where the field is a tuple


@pytest.mark.parametrize(
    "source",
    [
        FileSource(scope="s", name="a.csv", csv=CsvOptions(delimiter=";", null_values=("", "NA"))),
        FileSource(scope="s", name="a.csv", csv={"null_values": ["", "NA"]}),
        FileSource(scope="s", name="a.xlsx", csv=CsvOptions()),  # a default block is no block
        FileSource(scope="s", name="a.xlsx", excel=ExcelOptions(sheet="Q1")),
        FileSource(scope="s", name="a.json", json=JsonOptions(records="rows")),
        FileSource(scope="s", name="a.xml", xml=XmlOptions(records="//row")),
        FileSource(scope="s", name="a.xml", xml={"records": "//row"}),
    ],
)
def test_file_source_option_blocks_survive_the_ticket(source):
    source.check()
    wire = json.loads(json.dumps(fields_to_json(source)))
    back = FileSource(**fields_from_json(FileSource, wire))
    back.check()
    assert back.options() == source.options()
    # the same call on both sides: a grant planned with it still matches in the runtime
    assert call_of("m", "m.read", back).key() == call_of("m", "m.read", source).key()


def test_file_source_option_blocks_reach_a_runtime_call(s):
    for csv in (
        CsvOptions(delimiter=";", null_values=("", "NA")),
        {"delimiter": ";", "null_values": ["", "NA"]},
    ):
        res = s.dispatch("fsrc.read", scope="raw", name="a.csv", csv=csv)
        assert res.status is Status.SUCCESS, res.errors
        got = res.report["options"]
        assert (got["delimiter"], got["null_values"]) == (";", ["", "NA"])
    res = s.dispatch("fsrc.read", scope="raw", name="a.xlsx", csv=CsvOptions())
    assert res.status is Status.SUCCESS, res.errors
    assert res.report["options"] == fields_to_json(ExcelOptions())


@pytest.mark.parametrize("staged", [False, True])
def test_download_report_actions_from_real_writes_overwrites_and_skips(s, staged):
    folder = Path(s.dispatch("storage.path", scope="pub").report["path"]) / "in"
    ask = {"to_scope": "pub", "to_dir": "in", "level": "internal", "staged": staged}

    def actions(**more):
        res = s.dispatch("dlx.download", names=("a.csv", "b.csv"), **ask, **more)
        return res, [r["action"] for r in res.report.get("files", ())]

    res, got = actions()
    assert res.status is Status.SUCCESS, res.errors
    assert got == ["written", "written"]
    # the default `fail` refuses a file that is there: granted in the runtime, refused by main
    res, got = actions()
    assert res.status is Status.PARTIAL and got == []
    assert {e.code for e in res.errors} == {"FILE_EXISTS"}
    (folder / "b.csv").unlink()
    res, got = actions(if_exists="overwrite")
    assert res.status is Status.SUCCESS, res.errors
    assert got == ["overwritten", "written"]
    (folder / "a.csv").write_bytes(b"changed")
    res, got = actions(if_exists="skip")
    assert res.status is Status.SUCCESS, res.errors
    assert got == ["skipped", "skipped"]
    assert (folder / "a.csv").read_bytes() == b"changed"  # skipped means untouched
    row = res.report["files"][0]
    assert row["size"] == len(b"changed") and len(row["sha256"]) == 64
