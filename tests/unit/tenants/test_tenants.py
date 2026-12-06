from __future__ import annotations

import stat

import pytest

from debox.core.errors import DeboxError
from debox.core.tenant import debox_home
from debox.tenants import service


def mode(p):
    return stat.S_IMODE(p.stat().st_mode)


def test_create_makes_layout_and_modes():
    home = debox_home()
    row = service.create(home, "acme", "Acme Corp")
    assert row["name"] == "acme" and row["display_name"] == "Acme Corp"
    assert row["status"] == "active" and row["created_at"]
    root = home / "tenants/acme"
    for p in (home, home / "tenants", root, root / "catalogs", root / "files", root / "temp"):
        assert p.is_dir() and mode(p) == 0o700, p
    assert mode(home / "tenants.sqlite") == 0o600


def test_create_existing_refused_and_half_made_finished():
    home = debox_home()
    service.create(home, "acme")
    with pytest.raises(DeboxError) as e:
        service.create(home, "acme")
    assert e.value.code == "TENANT_EXISTS" and e.value.hint
    (home / "tenants/half/files").mkdir(parents=True)
    service.create(home, "half")
    assert (home / "tenants/half/temp").is_dir()


@pytest.mark.parametrize("bad", ["Acme", "a b", "-x", "", "x" * 101, "../x"])
def test_bad_name_refused(bad):
    with pytest.raises(DeboxError) as e:
        service.create(debox_home(), bad)
    assert e.value.code == "INVALID_NAME" and "^[a-z0-9]" in e.value.hint


def test_bad_name_suggests_slug():
    with pytest.raises(DeboxError) as e:
        service.create(debox_home(), "My Corp")
    assert "my-corp" in e.value.hint


def test_list_show_archive():
    home = debox_home()
    service.create(home, "b")
    service.create(home, "a")
    assert [t["name"] for t in service.list_tenants(home)] == ["a", "b"]
    assert all(t["status"] == "active" and t["created_at"] for t in service.list_tenants(home))
    assert service.archive(home, "a")["status"] == "archived"
    assert service.show(home, "a")["archived_at"]
    assert service.unarchive(home, "a")["archived_at"] is None
    with pytest.raises(DeboxError) as e:
        service.show(home, "zz")
    assert e.value.code == "TENANT_NOT_FOUND"
