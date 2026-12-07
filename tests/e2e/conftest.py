from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _debox_env():
    """End-to-end tests share one DEBOX_HOME per test module (one runtime, built once): each
    module's own fixture sets it. This replaces the root conftest's per-test home."""
