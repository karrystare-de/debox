"""core.paths.locate: where a path is relative to DEBOX_HOME, by file identity."""

from __future__ import annotations

import pytest
from debox.core.paths import locate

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
