"""storage.copy_in: from another scope or an outside path, through the write gate (Task 10)."""

from __future__ import annotations

import sys

import pytest
from storage_helpers import d_fixture, err, files, lake_table, make_d_fixture, ok  # noqa: F401 (pytest fixtures)

from debox.core.tenant import debox_home
from debox.storage.configs import StorageConfig
from debox.tenants import service

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="symlinks")


def test_outside_file_into_project(d, tmp_path):
    src = tmp_path / "data.csv"
    src.write_bytes(b"a,b\n1,2\n")
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(src), path="inputs/data.csv"))
    assert rep["files"] == 1 and rep["bytes"] == 8 and rep["classification"] == "internal"
    assert (files() / "proj/inputs/data.csv").read_bytes() == b"a,b\n1,2\n"
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(src)))  # default: its name
    assert (files() / "proj/data.csv").exists()
    err(d.dispatch("storage.copy_in", scope="proj", source=str(src)), "FILE_EXISTS")


def test_scope_folder_recursively_with_its_level(d):
    ok(d.dispatch("storage.create", scope="raw", classification="confidential"))
    ok(d.dispatch("storage.write_file", b"1", scope="raw", path="2026/a.csv"))
    ok(d.dispatch("storage.write_file", b"22", scope="raw", path="2026/sub/b.csv"))
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    args = {"scope": "proj", "source": "raw:2026", "path": "inputs/2026"}
    err(d.dispatch("storage.copy_in", **args), "CLASSIFICATION_BLOCKED")
    assert not (files() / "proj/inputs").exists()
    rep = ok(d.dispatch("storage.copy_in", **args, allow_classification="confidential"))
    assert rep["files"] == 2 and rep["bytes"] == 3
    assert rep["classification_override"]["value"] == "confidential"
    assert (files() / "proj/inputs/2026/sub/b.csv").read_bytes() == b"22"


def test_child_scope_level_counts(d):
    ok(d.dispatch("storage.create", scope="raw"))
    ok(d.dispatch("storage.create", scope="raw/hr", classification="restricted"))
    ok(d.dispatch("storage.write_file", b"1", scope="raw/hr", path="pay.csv"))
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    err(d.dispatch("storage.copy_in", scope="proj", source="raw:"), "CLASSIFICATION_BLOCKED")


def test_missing_source(d):
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    err(d.dispatch("storage.copy_in", scope="proj", source="proj:nope.csv"), "FILE_NOT_FOUND")
    err(d.dispatch("storage.copy_in", scope="proj", source="/no/such/file"), "FILE_NOT_FOUND")


def test_other_tenant_source_refused(d):
    service.create(debox_home(), "other")
    theirs = debox_home() / "tenants/other/files/secret.txt"
    theirs.write_bytes(b"theirs")
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    err(d.dispatch("storage.copy_in", scope="proj", source=str(theirs)), "OTHER_TENANT_PATH")
    err(d.dispatch("storage.copy_in", scope="proj", source=str(theirs.parent)), "OTHER_TENANT_PATH")
    assert not (files() / "proj/secret.txt").exists()


def test_into_lake_or_module_scope_refused(d, tmp_path):
    src = tmp_path / "a.csv"
    src.write_bytes(b"x")
    lake_table(d)
    err(d.dispatch("storage.copy_in", scope="sales", source=str(src)), "LAKE_READ_ONLY")


def test_reads_from_a_lake(d):
    lake_table(d)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source="sales:orders"))
    assert rep["files"] == 1 and (files() / "proj/orders/part-0.parquet").exists()


def test_size_guard(make_d, tmp_path):
    d = make_d(storage=StorageConfig(max_unpack_bytes=10))
    src = tmp_path / "big"
    src.mkdir()
    (src / "a").write_bytes(b"x" * 6)
    (src / "b").write_bytes(b"x" * 6)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    e = err(d.dispatch("storage.copy_in", scope="proj", source=str(src)), "COPY_TOO_LARGE")
    assert "max_unpack_bytes" in e.hint
    assert not (files() / "proj/big").exists()


@POSIX
def test_links_out_of_the_source_not_followed(d, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_bytes(b"a")
    (src / "inner.txt").symlink_to(src / "a.txt")
    (src / "leak.txt").symlink_to(outside)
    (src / "dir").symlink_to(tmp_path)
    ok(d.dispatch("storage.create", scope="proj", kind="project"))
    rep = ok(d.dispatch("storage.copy_in", scope="proj", source=str(src)))
    assert sorted(p.name for p in (files() / "proj/src").iterdir()) == ["a.txt", "inner.txt"]
    assert rep["skipped_links"] == 2


def test_tier_and_completion():
    from debox.core.params import describe
    from debox.session import operations

    ops = {o.name: o for o in operations()}
    assert ops["storage.copy_in"].safety_tier == "S1"
    assert ops["storage.search"].safety_tier == "S0"
    fields = {f.name: f for f in describe(ops["storage.copy_in"].params_cls)}
    assert fields["scope"].complete == "scope"
