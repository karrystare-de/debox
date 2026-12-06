from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import pytest

from debox.core.config import Config, ModuleConfig, check_type
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id


def test_ids_sorted_and_unique():
    ids = [new_id() for _ in range(1000)]
    assert ids == sorted(ids)
    assert len(set(ids)) == 1000
    assert all(len(i) == 26 for i in ids)


@dataclass(frozen=True, kw_only=True)
class Inner(Config):
    port: int = 1


@dataclass(frozen=True, kw_only=True)
class Outer(Config):
    name: str = "x"
    mode: Literal["a", "b"] = "a"
    tags: tuple[str, ...] = ()
    inner: Inner = Inner()
    opt: str | None = None


def test_config_rejects_wrong_type():
    with pytest.raises(DeboxError) as e:
        Outer(name=3)
    assert e.value.category is ErrorCategory.INVALID_INPUT
    assert e.value.code == "INVALID_CONFIG"
    assert "Outer.name: expected str, got int" in e.value.message
    assert "name" in e.value.hint


def test_config_bool_is_not_int():
    with pytest.raises(DeboxError):
        Inner(port=True)
    assert not check_type(True, int)
    assert check_type(True, bool)


def test_nested_config_checked():
    with pytest.raises(DeboxError):
        Outer(inner={"port": 1})
    with pytest.raises(DeboxError):
        Outer(mode="c")
    assert Outer(tags=("a",), opt=None).to_dict()["inner"] == {"port": 1}


def test_replace_revalidates():
    o = Outer()
    assert o.replace(name="y").name == "y"
    with pytest.raises(DeboxError):
        o.replace(name=1)


def test_module_config_defaults():
    assert ModuleConfig().scope is None and ModuleConfig().catalog is None
