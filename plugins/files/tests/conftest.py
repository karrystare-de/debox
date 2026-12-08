"""The files plugin's fixture: an inline session with one folder scope, `raw`."""

from __future__ import annotations

import pytest
from plugins.files.tests.files_helpers import ok

import debox_files
from debox.testing import inline_session


@pytest.fixture
def s():
    with inline_session(modules=(debox_files.MODULE,)) as session:
        ok(session.dispatch("storage.create", scope="raw"))
        yield session
