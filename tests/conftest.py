from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _debox_env(tmp_path, monkeypatch):
    """Every test gets its own DEBOX_HOME and no inherited tenant."""
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "debox_home"))
    monkeypatch.delenv("DEBOX_TENANT", raising=False)
