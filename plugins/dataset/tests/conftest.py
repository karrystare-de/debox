"""The dataset plugin's fixture: an inline session with one lake, `sales` (work/sales)."""

from __future__ import annotations

import pytest
from plugins.dataset.tests.dataset_helpers import ok

import debox_dataset
from debox.testing import inline_session


@pytest.fixture
def s():
    with inline_session(modules=(debox_dataset.MODULE,)) as session:
        ok(session.dispatch("storage.create", scope="work/sales", kind="lake"))
        yield session
