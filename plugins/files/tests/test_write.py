"""files.write: the call's value (an Arrow table or stream) as a Parquet or CSV file in a
scope, made in a temp scope and moved into place by storage.write_file, which checks the
scope, the level and if_exists. The cases storage.write_parquet had moved here with it."""

from __future__ import annotations

import codecs
import decimal
import hashlib
import inspect
import os
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from plugins.files.tests.files_helpers import error, fetch, folder, never_shown, ok

ORDERS = pa.table({"id": [1, 2, 3], "name": ["a", "b", "c"]})


@pytest.fixture
def work(s):
    ok(s.dispatch("storage.create", scope="work"))
    return folder(s, "work")


def write(s, value=None, **params):
    params.setdefault("to_scope", "work")
    return s.dispatch("files.write", value, **params)


def temp_scopes(s) -> list[str]:
    return [r["name"] for r in ok(s.dispatch("storage.list", kind="temp")).report["scopes"]]


def batches_of(pulled: list[int], count: int = 3):
    """A stream of `count` batches that notes each one as it is pulled."""

    def batches():
        for i in range(count):
            pulled.append(i)
            yield pa.record_batch({"id": [i, i + 10]})

    return pa.RecordBatchReader.from_batches(pa.schema({"id": pa.int64()}), batches())


def test_write_parquet_via_storage(s, work):
    res = ok(write(s, ORDERS, to_dir="t", to_name="one.parquet"))
    target = work / "t" / "one.parquet"
    assert pq.read_table(target).equals(ORDERS)
    report = res.report
    assert report["scope"] == "work" and report["path"] == "t/one.parquet"
    assert report["format"] == "parquet" and report["rows"] == 3
    assert report["action"] == "written" and report["classification"] == "internal"
    assert report["bytes"] == target.stat().st_size > 0
    assert report["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
    assert "classification_override" not in report
    # storage checked it, then moved it into place: child runs of this one
    runs = ok(s.dispatch("runs.list", operation="storage.write_file", all=True)).report["runs"]
    assert runs and {r["parent"] for r in runs} == {res.run_id}
    assert temp_scopes(s) == []

    pulled: list[int] = []
    got = ok(write(s, batches_of(pulled), to_name="two.parquet")).report
    assert got["rows"] == 6 and pulled == [0, 1, 2]
    assert pq.read_table(work / "two.parquet").num_rows == 6
    batch = pa.record_batch({"id": [7]})  # a single batch is an Arrow stream too
    assert ok(write(s, batch, to_name="three.parquet")).report["rows"] == 1

    e = error(write(s, b"x", to_name="x.parquet"))
    assert e.code == "INVALID_PARAMS" and "Arrow" in e.message and "s.files.write" in e.hint
    assert not (work / "x.parquet").exists() and temp_scopes(s) == []


def test_a_stream_of_arrays_is_not_a_table(s, work):
    """A ChunkedArray is an Arrow stream too, of arrays, not rows: the same INVALID_PARAMS as
    any other value that isn't a table."""
    e = error(write(s, pa.chunked_array([[1, 2]]), to_name="a.parquet"))
    assert e.code == "INVALID_PARAMS" and "a ChunkedArray" in e.message
    assert "s.files.write" in e.hint
    assert list(work.iterdir()) == [] and temp_scopes(s) == []


def test_write_needs_a_value_from_python(s, work, cli):
    e = error(write(s, to_name="a.parquet"))
    assert e.code == "VALUE_REQUIRED" and "s.files.write(table" in e.hint
    code, out, err = cli("files", "write", "--to-scope", "work", "--to-name", "a.parquet")
    assert code == 2 and "error VALUE_REQUIRED" in err and "s.files.write(table" in err
    assert list(work.iterdir()) == []


def test_the_facade_takes_the_table_first(s, work):
    params = inspect.signature(s.files.write).parameters
    names = list(params)
    assert names[0] == "value" and params["value"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert {"to_scope", "to_dir", "to_name", "format", "csv", "parquet"} <= set(names)
    assert params["to_scope"].kind is inspect.Parameter.KEYWORD_ONLY
    got = s.files.write(ORDERS, to_scope="work", to_name="a.parquet")
    assert got["rows"] == 3 and pq.read_table(work / "a.parquet").equals(ORDERS)
    assert s.files.write(value=ORDERS, to_scope="work", to_name="b.parquet")["rows"] == 3
    assert "fetch_all" in dir(s.files) and "write(value" in repr(s.files)
    assert s.files.fetch_all(scope="work", name="a.parquet").equals(ORDERS)


def test_write_csv_options(s, work):
    table = pa.table({"id": [1, 2], "note": ["x", None]})
    csv = {"delimiter": ";", "header": False, "null_values": ["NA", ""]}
    got = ok(write(s, table, to_name="a.csv", format="csv", csv=csv)).report
    assert got["format"] == "csv" and got["rows"] == 2
    assert (work / "a.csv").read_bytes() == b'1;"x"\n2;NA\n'  # a null is the first null value
    ok(write(s, table, to_name="b.csv", format="csv"))
    assert (work / "b.csv").read_bytes() == b'"id","note"\n1,"x"\n2,\n'

    def refused(csv: dict, *words: str) -> None:
        e = error(write(s, table, to_name="c.csv", format="csv", csv=csv))
        assert e.code == "INVALID_PARAMS", csv
        for word in words:
            assert word in e.message + e.hint, (csv, word)

    refused({"quote": "'"}, "quote")
    refused({"skip_rows": 1}, "skip_rows")
    refused({"encoding": "cp1252"}, "utf-8-sig", "BOM")
    refused({"types": {"id": "string"}}, "types", "cast")
    refused({"delimiter": '"'}, "delimiter")
    refused({"null_values": ['"NA"']}, "null")
    e = error(write(s, table, to_name="c.csv", format="csv", parquet={"compression": "gzip"}))
    assert e.code == "INVALID_PARAMS" and "format='parquet'" in e.hint
    e = error(write(s, table, to_name="c.parquet", csv={"delimiter": ";"}))
    assert e.code == "INVALID_PARAMS" and "format='csv'" in e.hint
    assert not (work / "c.csv").exists() and temp_scopes(s) == []


def test_utf_8_sig_writes_a_bom(s, work):
    table = pa.table({"a": ["é"]})
    ok(write(s, table, to_name="a.csv", format="csv", csv={"encoding": "utf-8-sig"}))
    text = '"a"\n"é"\n'.encode()
    assert (work / "a.csv").read_bytes() == codecs.BOM_UTF8 + text
    ok(write(s, table, to_name="b.csv", format="csv", csv={"encoding": "UTF8"}))  # no BOM
    assert (work / "b.csv").read_bytes() == text


def test_a_csv_round_trip_keeps_leading_zeros_and_exact_decimals(s, work):
    amounts = pa.array([decimal.Decimal("1.50"), decimal.Decimal("20.25")], pa.decimal128(10, 2))
    table = pa.table({"code": ["007", "010"], "amount": amounts})
    ok(write(s, table, to_name="orders.csv", format="csv"))
    back = ok(fetch(s, "orders.csv", scope="work")).value
    assert back.column("code").to_pylist() == ["007", "010"]
    assert back.column("amount").to_pylist() == [decimal.Decimal("1.50"), decimal.Decimal("20.25")]
    assert pa.types.is_decimal(back.schema.field("amount").type)


def test_a_column_the_format_cannot_hold_is_named(s, work):
    table = pa.table({"id": [1], "tags": [["a", "b"]], "where": [{"x": 1}]})
    e = error(write(s, table, to_name="a.csv", format="csv"))
    assert e.code == "TYPE_NOT_WRITABLE"
    assert "`tags`" in e.message and "`where`" in e.message and "`id`" not in e.message
    assert "format='parquet'" in e.hint
    assert ok(write(s, table, to_name="a.parquet")).report["rows"] == 1  # Parquet holds them
    assert not (work / "a.csv").exists() and temp_scopes(s) == []


WRITE_IT_AS_PARQUET = "Write it as Parquet, or cast the column to text first."


def test_bytes_are_refused_for_csv_before_a_row_is_read(s, work):
    pulled: list[int] = []
    blob = pa.array([b"\xff\x00hunter2"], pa.binary())

    def batches():
        pulled.append(1)
        yield pa.record_batch({"id": [1], "blob": blob})

    schema = pa.schema({"id": pa.int64(), "blob": pa.binary()})
    reader = pa.RecordBatchReader.from_batches(schema, batches())
    res = write(s, reader, to_name="a.csv", format="csv")
    e = error(res)
    assert e.code == "VALUE_NOT_WRITABLE" and e.category == "INVALID_INPUT"
    assert "`blob`" in e.message and "`id`" not in e.message and "csv" in e.message
    assert "nothing was written" in e.message and e.hint == WRITE_IT_AS_PARQUET
    assert pulled == [] and temp_scopes(s) == []
    never_shown(s, res, "hunter2")
    for type_ in (pa.large_binary(), pa.binary(2)):  # every column of bytes
        table = pa.table({"b": pa.array([b"ab"], type_)})
        assert error(write(s, table, to_name="b.csv", format="csv")).code == "VALUE_NOT_WRITABLE"
    table = pa.table({"id": [1], "blob": blob})
    assert ok(write(s, table, to_name="a.parquet")).report["rows"] == 1  # Parquet holds bytes
    assert sorted(p.name for p in work.iterdir()) == ["a.parquet"]


def test_a_value_pyarrow_cannot_write_is_named_not_a_bug(s, work):
    """A column whose type the CSV writer takes, but whose values it can't write (an
    interval): VALUE_NOT_WRITABLE naming the column, never pyarrow's text."""
    gap = pa.array([(1, 2, 3)], pa.month_day_nano_interval())
    res = write(s, pa.table({"id": [1], "gap": gap}), to_name="a.csv", format="csv")
    e = error(res)
    assert e.code == "VALUE_NOT_WRITABLE" and e.category == "INVALID_INPUT"
    assert e.message == "a value in `gap` can't be written as csv; nothing was written"
    assert e.hint == WRITE_IT_AS_PARQUET
    assert list(work.iterdir()) == [] and temp_scopes(s) == []


@pytest.mark.parametrize(
    ("fails", "subject"), [("always", "a value in `id`"), ("once", "the value")]
)
def test_a_batch_parquet_refuses_is_named_without_its_text(s, work, monkeypatch, fails, subject):
    """The writer refuses a batch, its text quoting a value: VALUE_NOT_WRITABLE with
    Parquet's fix, naming the first column refused alone, or "the value" when each column
    alone writes (`once`); never the writer's text."""
    calls: list[int] = []
    real = pq.ParquetWriter.write_batch

    def refuse(self, batch, *args, **kw):
        calls.append(1)
        if fails == "always" or len(calls) == 1:
            raise pa.ArrowInvalid("hunter2 is not a valid value")
        return real(self, batch, *args, **kw)

    monkeypatch.setattr(pq.ParquetWriter, "write_batch", refuse)
    res = write(s, ORDERS, to_name="a.parquet")
    e = error(res)
    assert e.code == "VALUE_NOT_WRITABLE" and e.category == "INVALID_INPUT"
    assert e.message == f"{subject} can't be written as parquet; nothing was written"
    assert e.hint == "Cast the column to a type Parquet holds first."
    never_shown(s, res, "hunter2")
    assert list(work.iterdir()) == [] and temp_scopes(s) == []


class _Full:
    """A file on a disk with no space left: every write fails with ENOSPC."""

    def __init__(self, real) -> None:
        self.real = real

    def write(self, data) -> int:
        import errno

        raise OSError(errno.ENOSPC, "No space left on device")

    def __getattr__(self, name):
        return getattr(self.real, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.real.close()


@pytest.mark.parametrize(
    ("name", "params"),
    [("full.parquet", {}), ("full.csv", {"format": "csv", "csv": {"encoding": "utf-8-sig"}})],
    ids=["parquet", "csv-bom"],
)
def test_a_full_disk_is_disk_full(s, work, monkeypatch, name, params):
    real_open = Path.open

    def open_(self, mode="r", *args, **kw):
        file = real_open(self, mode, *args, **kw)
        return _Full(file) if self.name == name and "w" in mode else file

    monkeypatch.setattr(Path, "open", open_)
    e = error(write(s, ORDERS, to_name=name, **params))
    assert e.code == "DISK_FULL" and e.category == "RESOURCE"
    assert e.hint == "Free space on the disk that holds DEBOX_HOME, then write again."
    assert name in e.message and "nothing was written" in e.message
    assert list(work.iterdir()) == [] and temp_scopes(s) == []


def test_parquet_compression(s, work):
    ok(write(s, ORDERS, to_name="a.parquet", parquet={"compression": "SNAPPY"}))
    meta = pq.ParquetFile(work / "a.parquet").metadata
    assert meta.row_group(0).column(0).compression == "SNAPPY"
    ok(write(s, ORDERS, to_name="b.parquet"))  # zstd by default
    assert pq.ParquetFile(work / "b.parquet").metadata.row_group(0).column(0).compression == "ZSTD"
    e = error(write(s, ORDERS, to_name="c.parquet", parquet={"compression": "zsdt"}))
    assert e.code == "INVALID_PARAMS" and "Did you mean `zstd`?" in e.hint
    assert "snappy" in e.hint and not (work / "c.parquet").exists()


def test_a_name_whose_extension_says_another_format_is_refused(s, work):
    e = error(write(s, ORDERS, to_name="orders.csv"))  # format is parquet by default
    assert e.code == "INVALID_PARAMS" and "orders.parquet" in e.hint and "format='csv'" in e.hint
    e = error(write(s, ORDERS, to_name="orders.json", format="csv"))
    assert e.code == "INVALID_PARAMS" and "orders.csv" in e.hint
    ok(write(s, ORDERS, to_name="orders.dat"))  # an extension no format claims: as asked
    assert list(work.iterdir()) == [work / "orders.dat"]


def test_write_needs_a_file_name(s, work):
    e = error(s.dispatch("files.write", ORDERS, to_scope="work"))
    assert e.code == "INVALID_PARAMS" and "to_name" in e.message
    for name in ("", "."):
        e = error(write(s, ORDERS, to_name=name))
        assert e.code == "INVALID_NAME" and "file name" in e.hint
    e = error(write(s, ORDERS, to_name="2026/a.parquet"))
    assert e.code == "INVALID_PARAMS" and "to_dir" in e.hint
    e = error(write(s, ORDERS, to_name="a?.parquet"))
    assert e.code == "INVALID_NAME"
    e = error(write(s, ORDERS, to_name="a.parquet", to_dir="../out"))
    assert e.code == "INVALID_PARAMS"
    assert list(work.iterdir()) == [] and temp_scopes(s) == []


def test_templates_fill_the_run_and_the_date(s, work):
    res = ok(write(s, ORDERS, to_dir="out/{date}", to_name="orders_{run_id}.parquet"))
    path = res.report["path"]
    assert path.startswith("out/2") and path.endswith(f"/orders_{res.run_id}.parquet")
    assert (work / path).is_file()
    e = error(write(s, ORDERS, to_name="{stem}.parquet"))
    assert e.code == "INVALID_PARAMS" and "{stem}" in e.message and "{run_id}" in e.hint


def test_write_classification_blocked_and_override_recorded(s):
    ok(s.dispatch("storage.create", scope="open", classification="public"))
    pulled: list[int] = []
    e = error(write(s, batches_of(pulled), to_scope="open", to_name="a.parquet"))
    assert e.code == "CLASSIFICATION_BLOCKED"  # a user's own value counts as internal
    assert "allow_classification=internal" in e.hint
    assert "debox storage mark open --classification internal" in e.hint
    assert pulled == [] and temp_scopes(s) == []  # refused before a row is read
    e = error(write(s, ORDERS, to_scope="open", to_name="a.parquet", allow_classification="public"))
    assert e.code == "CLASSIFICATION_BLOCKED"
    assert list(folder(s, "open").iterdir()) == []
    got = ok(
        write(s, ORDERS, to_scope="open", to_name="a.parquet", allow_classification="restricted")
    ).report
    assert got["classification_override"] == {
        "value": "internal",
        "scope": "public",
        "allowed": "restricted",
    }
    assert got["classification"] == "internal" and got["action"] == "written"

    # the strictest level up the chain counts; none set anywhere means internal
    ok(s.dispatch("storage.create", scope="vault", classification="restricted"))
    ok(s.dispatch("storage.create", scope="vault/pub", classification="public"))
    ok(s.dispatch("storage.create", scope="plain"))
    for scope in ("vault/pub", "plain"):
        got = ok(write(s, ORDERS, to_scope=scope, to_name="x.parquet")).report
        assert "classification_override" not in got, scope


def test_write_if_exists_skip(s, work):
    first = ok(write(s, ORDERS, to_name="t.parquet")).report
    e = error(write(s, ORDERS, to_name="t.parquet"))
    assert e.code == "FILE_EXISTS" and "--if-exists overwrite" in e.hint
    pulled: list[int] = []
    got = ok(write(s, batches_of(pulled), to_name="t.parquet", if_exists="skip")).report
    assert got["action"] == "skipped" and "rows" not in got  # what is there, not what was not
    assert got["bytes"] == first["bytes"] and got["sha256"] == first["sha256"]
    assert pulled == [] and pq.read_table(work / "t.parquet").equals(ORDERS)
    got = ok(write(s, batches_of(pulled), to_name="t.parquet", if_exists="overwrite")).report
    assert got["action"] == "overwritten" and got["rows"] == 6
    assert pq.read_table(work / "t.parquet").num_rows == 6
    assert temp_scopes(s) == []


def test_write_dry_run_checks_and_writes_nothing(s, work):
    pulled: list[int] = []
    got = ok(write(s, batches_of(pulled), to_name="a.parquet", dry_run=True)).report
    assert got["action"] == "would_write" and got["dry_run"] is True and "rows" not in got
    assert got["path"] == "a.parquet" and pulled == []
    assert list(work.iterdir()) == [] and temp_scopes(s) == []
    ok(write(s, ORDERS, to_name="a.parquet"))
    assert error(write(s, ORDERS, to_name="a.parquet", dry_run=True)).code == "FILE_EXISTS"
    got = ok(write(s, ORDERS, to_name="a.parquet", if_exists="skip", dry_run=True)).report
    assert got["action"] == "would_skip"
    ok(s.dispatch("storage.create", scope="open", classification="public"))
    e = error(write(s, ORDERS, to_scope="open", to_name="a.parquet", dry_run=True))
    assert e.code == "CLASSIFICATION_BLOCKED"
    table = pa.table({"tags": [["a"]]})
    e = error(write(s, table, to_name="b.csv", format="csv", dry_run=True))
    assert e.code == "TYPE_NOT_WRITABLE"
    assert list(folder(s, "open").iterdir()) == [] and temp_scopes(s) == []


def test_a_folder_that_is_a_file_is_refused_in_the_dry_run_too(s, work):
    """`to_dir` names a file: the dry run and the write both say NOT_A_FOLDER."""
    (work / "a.txt").write_bytes(b"x")
    for dry_run in (True, False):
        res = write(s, ORDERS, to_dir="a.txt", to_name="b.parquet", dry_run=dry_run)
        e = error(res)
        assert e.code == "NOT_A_FOLDER" and "a.txt is a file" in e.message
    assert sorted(p.name for p in work.iterdir()) == ["a.txt"] and temp_scopes(s) == []


def test_a_temp_scope_storage_cannot_remove_is_a_warning(s, work, monkeypatch):
    """The file is written; the call's temp scope stays (a file in it held open, on
    Windows): TEMP_NOT_REMOVED with storage's reason and fix, and the session's sweep
    removes it later."""

    def busy(path, **kw):
        exc = PermissionError(13, "The process cannot access the file")
        exc.winerror = 32
        raise exc

    with monkeypatch.context() as m:
        m.setattr("debox.storage.temp.remove_tree", busy)
        res = ok(write(s, ORDERS, to_name="a.parquet"))
    (w,) = res.warnings
    assert w.code == "TEMP_NOT_REMOVED" and "TEMP_BUSY" in w.message and w.hint
    assert pq.read_table(work / "a.parquet").equals(ORDERS)
    assert len(temp_scopes(s)) == 1  # left for the sweep


def test_the_check_reads_apart_from_the_write_in_history(s, work):
    """storage.write_file keeps `action` and `dry_run`: files.write's check and its write
    are told apart in run history (`debox runs list --where dry_run=true`)."""
    res = ok(write(s, ORDERS, to_name="a.parquet"))
    runs = ok(s.dispatch("runs.list", operation="storage.write_file", all=True)).report["runs"]
    assert {r["parent"] for r in runs} == {res.run_id}
    kept = [ok(s.dispatch("runs.show", run_id=r["run_id"])).report["result"] for r in runs]
    assert [k["summary"] for k in kept] == [
        {"action": "written"},
        {"action": "would_write", "dry_run": True},
    ]
    dry = s.dispatch("runs.list", operation="storage.write_file", all=True, where="dry_run=true")
    assert [r["run_id"] for r in ok(dry).report["runs"]] == [runs[1]["run_id"]]


def test_a_lake_or_a_missing_scope_is_refused(s):
    ok(s.dispatch("storage.create", scope="lakes/sales", kind="lake"))
    e = error(write(s, ORDERS, to_scope="lakes/sales", to_name="a.parquet"))
    assert e.code == "LAKE_READ_ONLY"
    assert error(write(s, ORDERS, to_scope="nowhere", to_name="a.parquet")).code == (
        "SCOPE_NOT_FOUND"
    )
    assert temp_scopes(s) == []


def test_value_stream_failure_is_typed_and_cleaned_up(s, work):
    before = temp_scopes(s)

    def batches():
        yield pa.record_batch({"id": [1]})
        raise RuntimeError("source went away: secret=hunter2")

    reader = pa.RecordBatchReader.from_batches(pa.schema({"id": pa.int64()}), batches())
    res = write(s, reader, to_dir="t", to_name="x.parquet")
    e = error(res)
    assert e.code == "VALUE_STREAM_FAILED"
    assert e.category == "INVALID_INPUT" and "RuntimeError" in e.message
    assert "hunter2" not in e.message + e.hint and "data source" in e.hint
    never_shown(s, res, "hunter2")
    assert list(work.iterdir()) == []
    assert temp_scopes(s) == before == []  # the temp scope made for it is gone


def test_a_failed_move_into_place_leaves_no_temp_scope(s, work, monkeypatch):
    """The value is written, then storage cannot move it into place (Windows refuses to
    replace a file another program holds open): the file in the scope stays as it was, and
    the call's temp scope goes."""
    ok(write(s, ORDERS, to_name="a.parquet"))
    before = (work / "a.parquet").read_bytes()
    real = os.replace

    def replace(a, b, *args, **kw):
        if Path(b) == work / "a.parquet":
            exc = PermissionError(13, "The process cannot access the file")
            exc.winerror = 32
            raise exc
        return real(a, b, *args, **kw)

    with monkeypatch.context() as m:
        m.setattr(os, "replace", replace)
        e = error(write(s, pa.table({"id": [9]}), to_name="a.parquet", if_exists="overwrite"))
    assert e.code == "RESOURCE_BUSY"
    assert (work / "a.parquet").read_bytes() == before
    assert sorted(p.name for p in work.iterdir()) == ["a.parquet"] and temp_scopes(s) == []


def test_storage_write_parquet_removed(s, work, cli):
    """storage.write_parquet moved to files.write (it could only write Parquet, from Python):
    the Dispatcher, the CLI and the facade each send a person there, not to the close name
    storage.write_file, which takes bytes."""
    moved = "storage.write_parquet moved: use files.write (s.files.write(table, ...))"
    res = s.dispatch("storage.write_parquet", ORDERS, scope="work", path="a.parquet")
    e = error(res)
    assert e.code == "UNKNOWN_OPERATION" and e.hint == moved
    assert list(work.iterdir()) == []
    code, out, err = cli("storage", "write-parquet", "work", "a.parquet")
    assert code == 2 and f"hint: {moved}" in err
    code, out, err = cli("storage", "write_parquet", "work", "a.parquet")
    assert code == 2 and f"hint: {moved}" in err
    with pytest.raises(AttributeError) as raised:
        s.storage.write_parquet  # noqa: B018
    assert str(raised.value) == moved
    assert "write_parquet" not in dir(s.storage)
    with pytest.raises(AttributeError, match="did you mean 'write_file'"):
        s.storage.write_fil  # noqa: B018 (any other name still gets the close one)


def test_a_long_to_name_is_written(s, work):
    """A to_name up to the 255-byte limit is written (its temp file used to pass it)."""
    name = "a" * 236 + ".csv"
    res = write(s, ORDERS, to_name=name, format="csv")
    if res.errors and res.errors[0].code == "PATH_TOO_LONG":
        pytest.skip("Windows long paths are off here: the whole path is too long")
    ok(res)
    assert [p.name for p in work.iterdir()] == [name]


@pytest.mark.parametrize("name", ["nul.parquet", "aux.parquet", "con"])
def test_a_reserved_to_name_says_the_whole_name_rule(s, work, name):
    """A reserved to_name gets the one wording of Windows' name rule."""
    e = error(write(s, ORDERS, to_name=name))
    assert e.code == "INVALID_NAME" and e.hint.startswith("Rename it: ")
    assert list(work.iterdir()) == []
