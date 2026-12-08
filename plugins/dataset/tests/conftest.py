"""The dataset plugin's fixture: an inline session with one lake, `sales` (work/sales)."""

from __future__ import annotations

import importlib

import pytest
from plugins.dataset.tests.dataset_helpers import ok

import debox_dataset
from debox.testing import inline_session


@pytest.fixture
def s():
    with inline_session(modules=(debox_dataset.MODULE,)) as session:
        ok(session.dispatch("storage.create", scope="work/sales", kind="lake"))
        yield session


@pytest.fixture
def cli(s, monkeypatch, capsys):
    """`debox ...` against the session's tenant, run through an inline executor:
    `cli("dataset", "check", ...)` returns (exit code, stdout, stderr)."""
    monkeypatch.setattr(
        importlib.import_module("debox.cli.main"),
        "session",
        lambda tenant=None, environment=None: inline_session(
            tenant or "t", modules=(debox_dataset.MODULE,)
        ),
    )

    def run(*argv: str):
        from debox.cli import main

        code = main(["--tenant", "t", *argv])
        out, err = capsys.readouterr()
        return code, out, err

    return run
