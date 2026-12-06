"""remove_tree: deletes trees with read-only files (git objects on Windows)."""

from __future__ import annotations

import os
import stat

import pytest

from debox.storage import fsutil


@pytest.fixture
def read_only_needs_chmod(monkeypatch):
    """Windows semantics everywhere: a read-only file can't be unlinked."""
    real = os.unlink

    def guarded(path, *a, dir_fd=None, **k):
        exists = os.access(path, os.F_OK, dir_fd=dir_fd)
        if exists and not os.access(path, os.W_OK, dir_fd=dir_fd):
            raise PermissionError(13, "read-only", path)
        return real(path, *a, dir_fd=dir_fd, **k)

    monkeypatch.setattr(os, "unlink", guarded)
    monkeypatch.setattr(os, "remove", guarded)


def _tree(tmp_path):
    root = tmp_path / "repo"
    (root / ".git/objects/ab").mkdir(parents=True)
    obj = root / ".git/objects/ab/cdef"
    obj.write_bytes(b"x")
    obj.chmod(stat.S_IREAD)
    return root


def test_remove_tree_clears_read_only_files(tmp_path, read_only_needs_chmod):
    root = _tree(tmp_path)
    assert fsutil.remove_tree(root)
    assert not root.exists()


def test_remove_tree_missing_is_fine(tmp_path):
    assert fsutil.remove_tree(tmp_path / "nope")


def test_remove_tree_reports_what_it_could_not_remove(tmp_path, monkeypatch):
    root = _tree(tmp_path)

    def always(path, *a, **k):
        raise PermissionError(13, "busy", path)

    monkeypatch.setattr(os, "unlink", always)
    assert fsutil.remove_tree(root) is False
    with pytest.raises(OSError):
        fsutil.remove_tree(root, strict=True)
