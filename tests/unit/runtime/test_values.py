"""Values between a worker and main: Arrow IPC files in the call's temp folder."""

from __future__ import annotations

import gc

import pyarrow as pa
import pytest

from debox.core.errors import DeboxError
from debox.runtime.values import read_value, write_value


def table(n: int = 3) -> pa.Table:
    return pa.table({"id": list(range(n)), "name": [f"row {i}" for i in range(n)]})


def test_value_round_trip_as_an_ipc_file(tmp_path):
    name = write_value(table(), tmp_path)
    assert (tmp_path / name).is_file() and name.endswith(".arrow")
    assert [p.name for p in tmp_path.iterdir()] == [name]  # nothing half-written left over
    with pa.OSFile(str(tmp_path / name), "rb") as f:
        assert pa.ipc.open_file(f).read_all().equals(table())
    got = read_value(tmp_path / name)
    assert got.equals(table())
    del got
    gc.collect()


def test_a_record_batch_is_written_as_a_table(tmp_path):
    batch = table().to_batches()[0]
    name = write_value(batch, tmp_path)
    assert read_value(tmp_path / name).equals(table())


def test_each_value_gets_its_own_file(tmp_path):
    assert write_value(table(), tmp_path) != write_value(table(), tmp_path)


def test_read_value_is_memory_mapped(tmp_path):
    big = pa.table({"x": pa.array(range(500_000), pa.int64())})  # 4 MB
    name = write_value(big, tmp_path)
    before = pa.total_allocated_bytes()
    got = read_value(tmp_path / name)
    assert got.num_rows == 500_000
    assert pa.total_allocated_bytes() - before < 1_000_000  # read in place, not copied
    del got
    gc.collect()


def test_write_value_refuses_what_is_not_arrow(tmp_path):
    with pytest.raises(DeboxError) as e:
        write_value({"rows": [1, 2]}, tmp_path)
    assert e.value.code == "VALUE_NOT_ARROW"
    assert "dict" in e.value.message and e.value.hint
    assert list(tmp_path.iterdir()) == []


def test_read_value_missing_or_unreadable_is_a_hinted_error(tmp_path):
    with pytest.raises(DeboxError) as e:
        read_value(tmp_path / "gone.arrow")
    assert e.value.code == "VALUE_NOT_FOUND" and e.value.hint
    (tmp_path / "junk.arrow").write_bytes(b"not arrow at all")
    with pytest.raises(DeboxError) as e:
        read_value(tmp_path / "junk.arrow")
    assert e.value.code == "VALUE_UNREADABLE" and e.value.hint


def test_write_value_into_a_missing_folder_is_a_hinted_error(tmp_path):
    with pytest.raises(DeboxError) as e:
        write_value(table(), tmp_path / "gone")
    assert e.value.code == "VALUE_NOT_WRITTEN" and "temp folder" in e.value.hint
    assert not (tmp_path / "gone").exists()
