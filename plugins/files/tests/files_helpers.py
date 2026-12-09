"""What the files plugin's tests share: files put straight into a scope's folder, checks on a
result, and the check that no cell value reached a message, a hint or run history."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from debox.contracts import Status


def ok(res):
    assert res.status is Status.SUCCESS, res.errors
    return res


def error(res):
    assert res.status is Status.FAILED, res.report
    (e,) = res.errors
    assert e.hint, e.code
    return e


def folder(s, scope: str = "raw") -> Path:
    return Path(ok(s.dispatch("storage.path", scope=scope)).report["path"])


def put(s, relative: str, content: str | bytes, scope: str = "raw") -> Path:
    """A file at `relative` (a/b.csv) in the scope's folder, as a person would drop it there;
    text is written as UTF-8 bytes, line ends as given."""
    path = folder(s, scope).joinpath(*relative.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
    return path


def put_parquet(s, relative: str, table: pa.Table, scope: str = "raw") -> Path:
    path = put(s, relative, b"", scope)
    pq.write_table(table, path)
    return path


def fetch(s, name: str, *, scope: str = "raw", verb: str = "fetch_all", **params):
    """files.<verb> of `name` (DIR/NAME is split, as the CLI does)."""
    folder_, _, file = name.rpartition("/")
    return s.dispatch(f"files.{verb}", scope=scope, dir=folder_, name=file, **params)


def explain(s, operation: str = "files.fetch_all", **params):
    return s.dispatch("runtimes.explain", operation=operation, params=params)


def never_shown(s, res, *values: str) -> None:
    """None of `values` (cells of the file) is in the result, its messages and hints, or in
    any run history kept."""
    shown = res.to_json()
    history = s.dispatch("runs.list", all=True, limit=200).to_json()
    for value in values:
        assert value not in shown, value
        assert value not in history, value


def three_tar(content: bytes) -> bytes:
    """A plain tar of a.csv, b.csv and c.csv, each holding `content` (at most 512 bytes): each
    member a header block and a data block, then the end's zero blocks from byte 3,072."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as t:
        for name in ("a.csv", "b.csv", "c.csv"):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            t.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def bad_checksum(data: bytes) -> bytes:
    broken = bytearray(data)
    broken[1024 + 148] ^= 0x01  # b.csv's header checksum
    return bytes(broken)


# a `three_tar` broken in each way tarfile lists the first members of without a word
BROKEN_TARS = [
    pytest.param(bad_checksum, id="bad-checksum-on-the-second-header"),
    pytest.param(lambda d: d[: 1024 + 100], id="cut-in-a-header"),
    pytest.param(lambda d: d[:1024], id="cut-on-a-block-boundary"),
    pytest.param(lambda d: d[:1024] + b"\x01" * 2048, id="junk-after-the-first-member"),
    pytest.param(lambda d: d[:3072], id="no-end-marker"),
    pytest.param(lambda d: d[:3072] + b"\0" * 512 + b"\x01", id="junk-after-the-end"),
]


CLOSE_IT = "Close the program that has it open (Excel holds a file it shows), then read it again."
READ_IT = "Make the file readable to you, then read it again."


def cannot_open(monkeypatch, name: str, winerror: int | None) -> None:
    """Opening the file `name` fails: with `winerror` 32 as Windows says of a file another
    program holds open, or with errno 13 alone as a file the user may not read. The readers
    open through Path.open (and read_bytes), pack through os.open, and Parquet through
    pyarrow."""
    import errno
    import os
    import pathlib

    import pyarrow.parquet as pq

    def refuse():
        exc = PermissionError(errno.EACCES, "Permission denied")
        if winerror is not None:
            exc.winerror = winerror
        raise exc

    real_open, real_os_open, real_parquet = pathlib.Path.open, os.open, pq.ParquetFile

    def open_(self, *args, **kw):
        if self.name == name:
            refuse()
        return real_open(self, *args, **kw)

    def os_open(path, *args, **kw):
        if pathlib.Path(path).name == name:
            refuse()
        return real_os_open(path, *args, **kw)

    def parquet(source, *args, **kw):
        if pathlib.Path(source).name == name:
            refuse()
        return real_parquet(source, *args, **kw)

    monkeypatch.setattr(pathlib.Path, "open", open_)
    monkeypatch.setattr(os, "open", os_open)
    monkeypatch.setattr(pq, "ParquetFile", parquet)
