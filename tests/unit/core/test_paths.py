"""core.paths.locate: where a path is relative to DEBOX_HOME, by file identity."""

from __future__ import annotations

import errno

import pytest

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.paths import LONG_PATHS_HINT, locate, path_too_long, tenant_area
from debox.core.tenant import case_insensitive, debox_home
from debox.tenants import service


@pytest.fixture
def home():
    h = debox_home()
    service.create(h, "acme")
    service.create(h, "bee")
    (h / "tenants/acme/files/raw").mkdir()
    return h


def test_areas(home, tmp_path):
    t = home / "tenants"
    assert locate(home, "acme", tmp_path / "elsewhere.csv").area == "outside"
    assert locate(home, "acme", tmp_path).area == "above"
    assert locate(home, "acme", home).area == "home"
    assert locate(home, "acme", home / "tenants.sqlite").area == "home"
    assert locate(home, "acme", t).area == "tenants"
    p = locate(home, "acme", t / "bee/files/x.csv")
    assert (p.area, p.tenant, p.rest) == ("tenant", "bee", "files/x.csv")
    assert locate(home, "acme", t / "acme").area == "own"
    assert locate(home, "acme", t / "acme/catalogs/storage.sqlite").area == "catalogs"
    assert locate(home, "acme", t / "acme/temp/trash/x").area == "temp"
    p = locate(home, "acme", t / "acme/files/raw/new.csv")
    assert (p.area, p.rest) == ("files", "raw/new.csv")


def test_tenant_area_is_what_copy_in_and_outside_reads_ask(home, tmp_path):
    t = home / "tenants"
    assert tenant_area(home, "acme", tmp_path / "a.csv", "a.csv") == ("outside", "")
    assert tenant_area(home, "acme", t / "acme/files/raw/a.csv", "x") == ("files", "raw/a.csv")
    for state in (home, tmp_path, t, t / "acme", t / "acme/catalogs", t / "acme/temp/x"):
        assert tenant_area(home, "acme", state, "x")[0] == "state", state
    with pytest.raises(DeboxError) as e:
        tenant_area(home, "acme", t / "bee/files/x.csv", "their/x.csv")
    assert (e.value.code, e.value.category) == ("OTHER_TENANT_PATH", ErrorCategory.PERMISSION)
    assert e.value.message == "their/x.csv is in another tenant's folder"
    assert "'acme'" in e.value.hint


def test_links_followed(home, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(home / "tenants/bee/files")
    assert locate(home, "acme", link / "x.csv").area == "tenant"


def test_case_variants_above_and_below_home(home):
    if not case_insensitive(home.parent):
        pytest.skip("case-sensitive filesystem")
    parent = home.parent
    swapped = parent.parent / parent.name.swapcase() / home.name
    assert locate(home, "acme", swapped / "tenants").area == "tenants"
    assert locate(home, "acme", swapped / "TENANTS/BEE/files").area == "tenant"
    assert locate(home, "acme", swapped / "Tenants/Acme/CATALOGS").area == "catalogs"
    p = locate(home, "acme", swapped / "tenants/acme/FILES/RAW/New.csv")
    assert (p.area, p.rest) == ("files", "raw/New.csv")  # on-disk names; missing tail as given
    assert locate(home, "acme", parent.parent / parent.name.swapcase()).area == "above"


def test_listdir_is_cached_and_skipped_when_names_match(home, monkeypatch):
    import os

    raw = home / "tenants/acme/files/raw"
    for i in range(30):
        (raw / f"f{i}.csv").write_bytes(b"x")
    calls = []
    real = os.listdir
    monkeypatch.setattr(os, "listdir", lambda p=".": calls.append(p) or real(p))
    cache: dict = {}
    for i in range(30):
        assert locate(home, "acme", raw / f"f{i}.csv", cache).area == "files"
    assert len(calls) <= 6  # one per parent folder at most, not one per file
    calls.clear()
    if case_insensitive(home):
        for i in range(30):
            p = locate(home, "acme", home / f"TENANTS/acme/files/RAW/f{i}.csv", cache)
            assert p.rest == f"raw/f{i}.csv"
        assert len(calls) <= 6


def test_case_insensitive_probe_documented():
    from debox.core import paths

    assert "letters" in paths.case_insensitive.__doc__


def _win(code: int) -> OSError:
    """A Windows error `code`, on any system."""
    return type("WinError", (FileNotFoundError,), {"winerror": code})(errno.ENOENT, "not found")


def test_path_too_long_reads_the_os_error():
    deep = "C:/debox/" + "x" * 260
    assert path_too_long(_win(206))  # the filename or extension is too long
    assert path_too_long(OSError(errno.ENAMETOOLONG, "File name too long"))
    assert path_too_long(_win(3), deep)  # not found, past the limit: a deep folder
    assert not path_too_long(_win(3), "C:/debox/short")  # really missing
    assert not path_too_long(_win(3))
    assert not path_too_long(PermissionError(errno.EACCES, "denied"), deep)
    assert "DEBOX_HOME" in LONG_PATHS_HINT and "LongPathsEnabled" in LONG_PATHS_HINT


def test_storage_says_path_too_long_with_the_core_hint():
    from debox.storage import uv

    assert uv.LONG_HINT is LONG_PATHS_HINT


def test_a_lake_folders_known_names_live_in_core():
    """Storage writes `lake.toml` into a lake, file browsers leave their litter, and the
    dataset doctor treats both as known entries of a lake folder; a plugin may not import
    storage, so both come from core, and storage uses the same names."""
    from debox.core.paths import LAKE_TOML, OS_LITTER
    from debox.storage import scopes

    assert LAKE_TOML == "lake.toml"
    assert frozenset({".DS_Store", "Thumbs.db", "desktop.ini"}) == OS_LITTER
    assert scopes.LAKE_TOML is LAKE_TOML and scopes.OS_LITTER is OS_LITTER
