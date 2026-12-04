import json
import shutil
from datetime import UTC, datetime

import pytest

from debox.contracts import ColumnSchema, ContractError, DatasetManifest, ManifestFile


@pytest.fixture
def version_dir(fixtures_dir, tmp_path):
    target = tmp_path / "dataset_v3"
    shutil.copytree(fixtures_dir / "contracts" / "dataset_v3", target)
    return target


@pytest.fixture
def manifest_data(version_dir):
    return json.loads((version_dir / "manifest.json").read_text())


def test_fixture_loads_and_verifies(version_dir):
    manifest = DatasetManifest.load(version_dir / "manifest.json")
    assert manifest.dataset == "source_customers"
    assert manifest.version == 3
    assert manifest.row_count == 2
    assert manifest.columns[0].native_type == "NUMBER(10,0)"
    assert manifest.verify(version_dir) == []


def test_round_trip(manifest_data):
    assert DatasetManifest.from_dict(manifest_data).to_dict() == manifest_data


def test_verify_detects_tampering(version_dir):
    manifest = DatasetManifest.load(version_dir / "manifest.json")
    data_file = version_dir / "part-0000.csv"
    original = data_file.read_bytes()
    data_file.write_bytes(original.replace(b"alpha", b"ALPHA"))
    assert manifest.verify(version_dir) == ["part-0000.csv: checksum mismatch"]
    data_file.write_bytes(original + b"3,gamma\n")
    assert "size" in manifest.verify(version_dir)[0]
    data_file.unlink()
    assert manifest.verify(version_dir) == ["part-0000.csv: missing"]


def test_write_then_load(tmp_path):
    (tmp_path / "data.csv").write_text("a\n1\n")
    manifest = DatasetManifest(
        dataset="d",
        dataset_id="ds-1",
        version=1,
        version_id="dsv-1",
        run_id="r1",
        format="csv",
        files=(ManifestFile.from_path(tmp_path, "data.csv"),),
        row_count=1,
        columns=(ColumnSchema("a", "int64"),),
        extracted_at=datetime(2026, 12, 5, tzinfo=UTC),
    )
    path = manifest.write(tmp_path)
    assert DatasetManifest.load(path) == manifest
    assert manifest.verify(tmp_path) == []


def test_size_bytes_must_match_files(manifest_data):
    manifest_data["size_bytes"] += 1
    with pytest.raises(ContractError, match="size_bytes"):
        DatasetManifest.from_dict(manifest_data)


def test_connection_must_be_profile_not_url(manifest_data):
    manifest_data["source"]["connection"] = "oracle://user:secret@db:1521/ORCL"
    with pytest.raises(ContractError, match="profile name"):
        DatasetManifest.from_dict(manifest_data)


@pytest.mark.parametrize("path", ["/abs.csv", "../x.csv", "a\\b.csv", ""])
def test_file_paths_must_be_relative(manifest_data, path):
    manifest_data["files"][0]["path"] = path
    with pytest.raises(ContractError):
        DatasetManifest.from_dict(manifest_data)


def test_duplicate_file_paths_rejected(manifest_data):
    manifest_data["files"].append(dict(manifest_data["files"][0]))
    manifest_data.pop("size_bytes")
    with pytest.raises(ContractError, match="duplicate"):
        DatasetManifest.from_dict(manifest_data)


def test_readers_tolerate_additive_fields(manifest_data):
    manifest_data["lineage"] = {"notebook": "x.ipynb"}
    manifest_data["columns"][0]["comment"] = "added later"
    assert DatasetManifest.from_dict(manifest_data).version == 3
