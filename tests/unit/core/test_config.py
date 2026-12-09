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


def test_literal_hint_lists_choices_and_suggests():
    with pytest.raises(DeboxError) as e:
        Outer(mode="aa")
    assert "one of: a, b" in e.value.hint
    assert "Did you mean `a`?" in e.value.hint
    assert "aa" not in e.value.hint and "aa" not in e.value.message


def test_from_dict_and_replace_refuse_unknown_keys():
    assert Outer.from_dict({"name": "z"}).name == "z"
    with pytest.raises(DeboxError) as e:
        Outer.from_dict({"nmae": "z"})
    assert e.value.code == "INVALID_CONFIG"
    assert "Did you mean `name`?" in e.value.hint
    with pytest.raises(DeboxError) as e:
        Outer().replace(nmae="z")
    assert "Did you mean `name`?" in e.value.hint


def test_error_repr_str_pickle_copy():
    import copy
    import pickle

    err = DeboxError(ErrorCategory.NOT_FOUND, "NOPE", "gone", hint="try x")
    assert str(err) == "NOPE: gone"
    assert "NOT_FOUND" in repr(err) and "NOPE" in repr(err)
    for clone in (pickle.loads(pickle.dumps(err)), copy.copy(err)):
        assert (clone.category, clone.code, clone.message, clone.hint) == (
            err.category,
            "NOPE",
            "gone",
            "try x",
        )


def test_bare_mapping_sequence_unconstrained():
    from collections.abc import Mapping, Sequence

    assert check_type({"a": 1}, Mapping) and check_type([1], Sequence)
    assert not check_type("s", Sequence)


def test_unresolved_annotations_typed_error():
    @dataclass(frozen=True, kw_only=True)
    class Bad(Config):
        x: Missing = 1  # noqa: F821

    with pytest.raises(DeboxError) as e:
        Bad()
    assert e.value.code == "CONFIG_TYPES_UNRESOLVED"
    assert e.value.category is ErrorCategory.INTERNAL


def test_from_dict_takes_a_json_list_for_a_tuple_field():
    assert Outer.from_dict({"tags": ["a", "b"]}).tags == ("a", "b")
    with pytest.raises(DeboxError) as e:  # only where the field is a tuple
        Outer.from_dict({"name": ["a"]})
    assert e.value.code == "INVALID_CONFIG" and "Outer.name" in e.value.message
    with pytest.raises(DeboxError) as e:  # the items are still checked
        Outer.from_dict({"tags": ["a", 1]})
    assert e.value.code == "INVALID_CONFIG"


def test_a_list_is_taken_for_a_tuple_field_however_the_config_is_built():
    """Built in Python (`CsvOptions(null_values=["", "NA"])`) or replaced, as from JSON: a
    list where the field is a tuple is taken as the tuple, so the config stays hashable."""
    assert Outer(tags=["a", "b"]).tags == ("a", "b")
    assert Outer().replace(tags=["c"]).tags == ("c",)
    assert hash(Outer(tags=["a"])) == hash(Outer(tags=("a",)))


def test_a_list_of_wrong_items_for_a_tuple_field_is_refused_naming_its_shape():
    with pytest.raises(DeboxError) as e:
        Outer(tags=["a", 1])
    assert e.value.code == "INVALID_CONFIG"
    assert "Outer.tags: expected tuple[str, ...], got list of int, str" in e.value.message
    assert e.value.hint == 'Set `tags` to a list or tuple of str, e.g. `tags=["id"]`.'


@dataclass(frozen=True, kw_only=True)
class Needs(Config):
    service: str
    port: int = 1521


def test_from_dict_names_a_missing_required_field():
    """A connector config may have fields without a default: a mapping without them is
    INVALID_CONFIG naming each, not a bare TypeError."""
    assert Needs.from_dict({"service": "ERP"}).port == 1521
    with pytest.raises(DeboxError) as e:
        Needs.from_dict({"port": 1})
    assert e.value.code == "INVALID_CONFIG" and "`service`" in e.value.message
    assert "service" in e.value.hint and "str" in e.value.hint
