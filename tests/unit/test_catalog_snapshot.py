"""Catalog snapshot contract and the atomic snapshot writer."""

import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from debox.contracts import CatalogSnapshot, ContractError, Coverage, Target
from debox.contracts.catalog import COLLECTED, DATASETS, DENIED, UNSUPPORTED
from debox.modules.database.catalog import CatalogCollection, OutputExistsError, SnapshotWriter

WHEN = datetime(2026, 12, 5, 1, 0, tzinfo=UTC)


def collection():
    return CatalogCollection(
        scope={"schemas": ["APP"]},
        system={"platform": "test", "server_version": "1"},
        rows={
            "schemas": [{"schema": "APP"}],
            "objects": [
                {"schema": "APP", "name": "T", "object_type": "table", "created": WHEN},
                {"schema": "APP", "name": "Ünïcode", "object_type": "view", "size": Decimal("1.5")},
            ],
        },
        coverage=[Coverage("objects", COLLECTED, ("CAT",)), Coverage("schemas", DENIED, ("U",))],
        collection_errors=[{"dataset": "schemas", "source": "U", "message": "no"}],
    )


def write(tmp_path, coll=None, name="snap"):
    return SnapshotWriter(tmp_path / name).write(
        coll or collection(),
        run_id="run1",
        tool="db.catalog",
        tool_version="0.1.0",
        target=Target(platform="test", schema="APP"),
        collected_at=WHEN,
    )


def test_writes_every_dataset_and_a_verifiable_index(tmp_path):
    snapshot = write(tmp_path)
    directory = tmp_path / "snap"
    assert sorted(p.name for p in directory.iterdir()) == sorted(
        [f"{n}.jsonl" for n in DATASETS] + ["snapshot.json"]
    )
    loaded = CatalogSnapshot.load(directory)
    assert loaded == snapshot
    assert loaded.verify(directory) == []
    assert loaded.dataset("objects").rows == 2
    assert loaded.dataset("columns").rows == 0
    rows = loaded.read_rows(directory, "objects")
    assert rows[0]["created"] == "2026-12-05T01:00:00Z"
    assert rows[1]["name"] == "Ünïcode" and rows[1]["size"] == "1.5"
    # Coverage follows dataset order; datasets nobody collected are unsupported.
    assert [c.dataset for c in loaded.coverage] == list(DATASETS)
    assert loaded.coverage_of("columns").status == UNSUPPORTED
    assert loaded.coverage_of("schemas").status == DENIED
    assert not any(p.name.startswith(".") for p in tmp_path.iterdir())


def test_verify_detects_tampering(tmp_path):
    write(tmp_path)
    directory = tmp_path / "snap"
    (directory / "objects.jsonl").write_text("{}\n", encoding="utf-8")
    (directory / "indexes.jsonl").unlink()
    problems = CatalogSnapshot.load(directory).verify(directory)
    assert any("objects.jsonl" in p for p in problems)
    assert "indexes.jsonl: missing" in problems


def test_reader_rejects_other_versions_and_ignores_unknown_fields(tmp_path):
    write(tmp_path)
    data = json.loads((tmp_path / "snap" / "snapshot.json").read_text(encoding="utf-8"))
    data["future_field"] = 1
    assert CatalogSnapshot.from_dict(data).snapshot_id == "run1"
    data["schema_version"] = 2
    with pytest.raises(ContractError):
        CatalogSnapshot.from_dict(data)


def test_unknown_coverage_status_is_rejected():
    with pytest.raises(ContractError):
        Coverage("objects", "mostly")


def test_existing_non_empty_output_is_refused(tmp_path):
    (tmp_path / "snap").mkdir()
    (tmp_path / "snap" / "keep.txt").write_text("x")
    with pytest.raises(OutputExistsError):
        write(tmp_path)
    assert (tmp_path / "snap" / "keep.txt").exists()


def test_existing_empty_output_is_used(tmp_path):
    (tmp_path / "snap").mkdir()
    write(tmp_path)
    assert (tmp_path / "snap" / "snapshot.json").exists()


def test_discard_removes_a_staging_directory(tmp_path):
    writer = SnapshotWriter(tmp_path / "snap")
    writer.staging = tmp_path / ".snap.run1.partial"
    writer.staging.mkdir()
    (writer.staging / "objects.jsonl").write_text("{}\n")
    writer.discard()
    assert list(tmp_path.iterdir()) == []
