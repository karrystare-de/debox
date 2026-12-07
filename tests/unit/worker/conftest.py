from __future__ import annotations

import pytest
from tests.unit.worker.worker_helpers import Worker


@pytest.fixture
def worker(tmp_path):
    w = Worker(tmp_path)
    yield w
    w.close()
