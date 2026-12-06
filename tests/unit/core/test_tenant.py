from __future__ import annotations

import pytest

from debox.core.errors import DeboxError
from debox.core.tenant import debox_home, path_in_other_tenant, resolve_tenant
from debox.tenants import service


def test_debox_home_env_and_default(monkeypatch, tmp_path):
    assert debox_home() == tmp_path / "debox_home"
    monkeypatch.delenv("DEBOX_HOME")
    assert debox_home().name == ".debox"


def test_single_tenant_default():
    home = debox_home()
    service.create(home, "acme")
    ctx = resolve_tenant(home, None)
    assert ctx.name == "acme" and not ctx.archived and ctx.environment is None
    assert ctx.catalog_path("vault") == home / "tenants/acme/catalogs/vault.sqlite"
    assert ctx.files_root == home / "tenants/acme/files"
    assert ctx.temp == home / "tenants/acme/temp"


def test_no_tenant_hint_says_create():
    with pytest.raises(DeboxError) as e:
        resolve_tenant(debox_home(), None)
    assert e.value.code == "TENANT_REQUIRED" and "debox tenant create NAME" in e.value.hint


def test_two_tenants_require_choice_hint_lists_names():
    home = debox_home()
    service.create(home, "acme")
    service.create(home, "home")
    with pytest.raises(DeboxError) as e:
        resolve_tenant(home, None)
    assert e.value.code == "TENANT_REQUIRED" and "acme" in e.value.hint and "home" in e.value.hint


def test_env_tenant_used_and_requested_wins_when_equal(monkeypatch):
    home = debox_home()
    service.create(home, "acme")
    service.create(home, "home")
    monkeypatch.setenv("DEBOX_TENANT", "home")
    assert resolve_tenant(home, None).name == "home"
    assert resolve_tenant(home, "home").name == "home"


def test_locked_process_refuses_other(monkeypatch):
    home = debox_home()
    service.create(home, "acme")
    service.create(home, "home")
    monkeypatch.setenv("DEBOX_TENANT", "acme")
    with pytest.raises(DeboxError) as e:
        resolve_tenant(home, "home")
    assert e.value.code == "TENANT_LOCKED" and "unset DEBOX_TENANT" in e.value.hint


def test_unknown_tenant_did_you_mean():
    home = debox_home()
    service.create(home, "acme")
    with pytest.raises(DeboxError) as e:
        resolve_tenant(home, "acm")
    assert e.value.code == "TENANT_NOT_FOUND" and "acme" in e.value.hint


def test_archived_flag_in_context():
    home = debox_home()
    service.create(home, "acme")
    service.archive(home, "acme")
    assert resolve_tenant(home, "acme").archived is True
    service.unarchive(home, "acme")
    assert resolve_tenant(home, "acme").archived is False


def test_path_in_other_tenant(tmp_path):
    home = debox_home()
    service.create(home, "acme")
    service.create(home, "home")
    ctx = resolve_tenant(home, "acme")
    assert path_in_other_tenant(home, ctx, home / "tenants/home/files/x.csv")
    assert not path_in_other_tenant(home, ctx, home / "tenants/acme/files/x.csv")
    assert not path_in_other_tenant(home, ctx, tmp_path / "elsewhere.csv")
    link = tmp_path / "link"
    link.symlink_to(home / "tenants/home/files")
    assert path_in_other_tenant(home, ctx, link / "x.csv")
