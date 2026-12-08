"""The files plugin's fixture: an inline session with one folder scope, `raw`."""

from __future__ import annotations

import importlib

import pytest
from plugins.files.tests.files_helpers import ok

import debox_files
from debox.testing import inline_session


@pytest.fixture
def s():
    with inline_session(modules=(debox_files.MODULE,)) as session:
        ok(session.dispatch("storage.create", scope="raw"))
        yield session


@pytest.fixture
def cli(s, monkeypatch, capsys):
    """`debox ...` against the session's tenant, run through an inline executor:
    `cli("files", "fetch-all", ...)` returns (exit code, stdout, stderr)."""
    monkeypatch.setattr(
        importlib.import_module("debox.cli.main"),
        "session",
        lambda tenant=None, environment=None: inline_session(
            tenant or "t", modules=(debox_files.MODULE,)
        ),
    )

    def run(*argv: str):
        from debox.cli import main

        code = main(["--tenant", "t", *argv])
        out, err = capsys.readouterr()
        return code, out, err

    return run
