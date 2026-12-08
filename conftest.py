from __future__ import annotations

from collections.abc import Iterator

import pytest

from debox.core import catalog


@pytest.fixture(autouse=True, scope="session")
def _no_fsync() -> Iterator[None]:
    """Catalogs in the test process skip fsync: no test needs a commit to survive a power
    cut, and the flushes were most of the suite's time. Child processes keep FULL."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(catalog, "SYNCHRONOUS", "OFF")
        yield


@pytest.fixture(autouse=True)
def _debox_env(tmp_path, monkeypatch):
    """Every test gets its own DEBOX_HOME and no inherited tenant."""
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "debox_home"))
    monkeypatch.delenv("DEBOX_TENANT", raising=False)
