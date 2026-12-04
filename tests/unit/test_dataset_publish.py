from concurrent.futures import ThreadPoolExecutor

import pytest

from debox.contracts import ColumnSchema, DatasetManifest, SourceReference
from debox.datasets.publish import DatasetWriter
from debox.runtime import HandlerError

pa = pytest.importorskip("pyarrow")  # the 'data' extra
pq = pytest.importorskip("pyarrow.parquet")

COLUMNS = (ColumnSchema(name="x", type="int64", native_type="NUMBER(10)"),)


def stage(home, dataset="customers", run_id="run00001", rows=3):
    writer = DatasetWriter(home, dataset, run_id)
    pq.write_table(pa.table({"x": list(range(rows))}), writer.staging / "part-0000.parquet")
    return writer


def published_versions(home, dataset="customers"):
    return sorted(p.name for p in (home / "datasets" / dataset).iterdir() if p.name != ".claims")


def test_publish_makes_a_verified_version_and_removes_staging(tmp_path):
    writer = stage(tmp_path)
    staging = writer.staging
    manifest, final = writer.publish(
        row_count=3, columns=COLUMNS, source=SourceReference(query_hash="abc"), tool="db.extract"
    )
    assert final == tmp_path / "datasets" / "customers" / "customers-v1-run00001"
    assert not staging.exists()
    loaded = DatasetManifest.load(final / "manifest.json")
    assert loaded == manifest
    assert loaded.verify(final) == []
    assert (loaded.version, loaded.row_count, loaded.files[0].path) == (1, 3, "part-0000.parquet")


def test_row_count_mismatch_publishes_nothing(tmp_path):
    writer = stage(tmp_path, rows=3)
    with pytest.raises(HandlerError) as exc:
        writer.publish(row_count=4, columns=COLUMNS)
    assert exc.value.code == "ROW_COUNT_MISMATCH"
    assert not (tmp_path / "datasets" / "customers").exists()
    writer.discard()
    assert list((tmp_path / "datasets" / ".staging").iterdir()) == []


def test_concurrent_writers_never_share_a_version(tmp_path):
    writers = [stage(tmp_path, run_id=f"run{i:05d}") for i in range(8)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda w: w.publish(row_count=3, columns=COLUMNS), writers))
    assert sorted(m.version for m, _ in results) == list(range(1, 9))
    assert len(published_versions(tmp_path)) == 8


def test_a_crashed_claim_leaves_a_gap_that_is_never_reused(tmp_path):
    (tmp_path / "datasets" / "customers" / ".claims" / "1").mkdir(parents=True)
    manifest, _ = stage(tmp_path).publish(row_count=3, columns=COLUMNS)
    assert manifest.version == 2


def test_zero_row_and_non_parquet_versions_publish(tmp_path):
    empty = DatasetWriter(tmp_path, "empty", "run00001")
    pq.write_table(pa.table({"x": pa.array([], pa.int64())}), empty.staging / "part-0000.parquet")
    assert empty.publish(row_count=0, columns=COLUMNS)[0].row_count == 0

    ddl = DatasetWriter(tmp_path, "ddl.demo", "run00002")
    (ddl.staging / "ddl" / "TABLE").mkdir(parents=True)
    (ddl.staging / "ddl" / "TABLE" / "T.sql").write_text("CREATE TABLE T (x NUMBER);\n")
    manifest, final = ddl.publish(row_count=1, columns=(), fmt="sql")
    assert [f.path for f in manifest.files] == ["ddl/TABLE/T.sql"]
    assert manifest.verify(final) == []


@pytest.mark.parametrize("name", ["", "Customers", "../x", "a/b", ".hidden", "x" * 101])
def test_invalid_dataset_names_are_refused(tmp_path, name):
    with pytest.raises(HandlerError) as exc:
        DatasetWriter(tmp_path, name, "run00001")
    assert exc.value.code == "BAD_DATASET_NAME"


def test_home_inside_a_git_worktree_is_refused(tmp_path):
    (tmp_path / ".git").mkdir()
    with pytest.raises(HandlerError) as exc:
        DatasetWriter(tmp_path / "home", "customers", "run00001")
    assert exc.value.code == "PATH_IN_SOURCE_TREE"


def test_writer_cannot_publish_twice(tmp_path):
    writer = stage(tmp_path)
    writer.publish(row_count=3, columns=COLUMNS)
    with pytest.raises(RuntimeError):
        writer.publish(row_count=3, columns=COLUMNS)
