from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture(autouse=True)
def isolated_debox_home(tmp_path_factory, monkeypatch):
    """Every test gets its own DEBOX_HOME, so nothing (run history included) touches ~/.debox."""
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path_factory.mktemp("debox-home")))
