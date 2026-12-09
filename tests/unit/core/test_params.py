from __future__ import annotations

import typing
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

import pytest

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import FieldInfo, Params, describe, parse, sanitize


@dataclass(frozen=True, kw_only=True)
class P(Params):
    table: str = field(metadata={"help": "Table name", "complete": "table", "positional": True})
    limit: int = 10
    ratio: float = 1.0
    dry: bool = False
    mode: Literal["a", "b"] = "a"
    opts: Mapping[str, int] = field(default_factory=dict)
    tags: list[str] | None = None
    token: str = field(default="", metadata={"secret": True})
    binds: tuple = ()
    ids: tuple[int, ...] = ()
    classification: str | None = field(default=None, metadata={"internal": True})


def err(raw, **kw) -> DeboxError:
    with pytest.raises(DeboxError) as e:
        parse(P, raw, **kw)
    assert e.value.code == "INVALID_PARAMS"
    assert e.value.category is ErrorCategory.INVALID_INPUT
    return e.value


def test_unknown_key_hint():
    e = err({"tabel": 1})
    assert "unknown" in e.message and "tabel" in e.message
    assert "did you mean `table`" in (e.hint or "").lower()


def test_missing_required():
    e = err({})
    assert "table" in e.message and "required" in e.message
    assert "table" in e.hint


def test_all_problems_reported_without_echoing_values():
    e = err({"limit": "s3cret", "bogus": 1, "mode": "c"})
    assert all(s in e.message for s in ("limit", "bogus", "table", "mode"))
    assert "s3cret" not in e.message + e.hint


def test_cli_coercion():
    p = parse(
        P,
        {"table": "t", "limit": "5", "ratio": "2.5", "dry": "yes", "tags": "none", "mode": "b"},
        from_cli=True,
    )
    assert (p.limit, p.ratio, p.dry, p.tags, p.mode) == (5, 2.5, True, None, "b")
    assert parse(P, {"table": "t", "dry": "0"}, from_cli=True).dry is False
    err({"table": "t", "dry": "maybe"}, from_cli=True)
    err({"table": "t", "limit": "5"})  # no coercion outside the CLI


def test_json_mapping_from_cli():
    p = parse(P, {"table": "t", "opts": '{"a": 1}', "tags": '["x", "y"]'}, from_cli=True)
    assert p.opts == {"a": 1} and p.tags == ["x", "y"]
    err({"table": "t", "opts": "{bad"}, from_cli=True)


def test_literal_choices_in_describe():
    info = {f.name: f for f in describe(P)}
    assert info["mode"].choices == ("a", "b")
    assert info["table"] == FieldInfo(
        name="table",
        type=str,
        required=True,
        default=None,
        help="Table name",
        choices=None,
        secret=False,
        complete="table",
        positional=True,
    )
    assert info["limit"].required is False and info["limit"].default == 10
    assert info["opts"].default == {}
    assert info["token"].secret is True
    assert "classification" not in info
    assert list(info)[0] == "table"


def test_an_optional_literal_has_its_choices_in_describe():
    """`Literal[...] | None` (an optional choice, e.g. vault import's on_conflict) lists its
    choices as a bare Literal does; a union with another type has none to list."""

    @dataclass(frozen=True, kw_only=True)
    class Optional(Params):
        when: Literal["skip", "rename"] | None = None
        level: typing.Optional[Literal["low", "high"]] = None  # noqa: UP045 (the old spelling)
        mixed: Literal["x"] | int | None = None

    info = {f.name: f for f in describe(Optional)}
    assert info["when"].choices == ("skip", "rename")
    assert info["level"].choices == ("low", "high")
    assert info["mixed"].choices is None


def test_sanitize_drops_secret_and_binds():
    out = sanitize(parse(P, {"table": "t", "token": "pw", "binds": (1, 2)}))
    assert out["token"] == "<redacted>" and out["binds"] == "<redacted>"
    assert out["table"] == "t" and "pw" not in str(out)


@dataclass(frozen=True, kw_only=True)
class Batch(Params):
    names: tuple[str, ...] | list[str] = field(metadata={"help": "Paths.", "unrecorded": True})
    scope: str = "work"


def test_sanitize_counts_an_unrecorded_field():
    """A batch's names (storage.write_files: one per file) are kept as how many, never the
    names: 10,000 paths would make one run's row large and say little."""
    out = sanitize(parse(Batch, {"names": ["a.csv", "d/b.csv"]}))
    assert out == {"names": "<2 not recorded>", "scope": "work"}
    assert "a.csv" not in str(out)


@dataclass(frozen=True, kw_only=True)
class MaybeBatch(Params):
    names: tuple[str, ...] | None = field(
        default=None, metadata={"help": "Paths.", "unrecorded": True}
    )


def test_sanitize_keeps_an_unrecorded_field_that_is_none():
    """An optional batch left out is recorded as None, not counted (None has no length)."""
    assert sanitize(parse(MaybeBatch, {})) == {"names": None}
    assert sanitize(parse(MaybeBatch, {"names": ["a"]})) == {"names": "<1 not recorded>"}


def test_sanitize_redacts_secret_looking_keys_of_a_mapping():
    """Run history keeps no value under a key that looks like a secret, even one an operation
    refuses (the vault's SECRET_IN_SETTINGS): the call is recorded before it fails."""
    raw = {"settings": {"host": "db1", "Password": "pw1", "secret_key": "pw2", "pwd": "pw3"}}
    out = sanitize(parse(Pairs, raw))
    assert out["settings"] == {
        "host": "db1",
        "Password": "<redacted>",
        "secret_key": "<redacted>",
        "pwd": "<redacted>",
    }
    assert sanitize(parse(Pairs, {})) == {"settings": {}, "anything": None}


@pytest.mark.parametrize(
    "key",
    ["passphrase", "Token", "access_token", "api_key", "APIKEY", "private_key", "credentials"],
)
def test_sanitize_redacts_every_secret_name(key):
    out = sanitize(parse(Pairs, {"anything": {"deep": [{key: "pw9", "token_url": "u"}]}}))
    assert out["anything"] == {"deep": [{key: "<redacted>", "token_url": "u"}]}


@pytest.mark.parametrize("key", ["token_url", "keyspace", "tokens", "monkey", "api", "credit"])
def test_sanitize_keeps_names_that_only_look_like_a_secret(key):
    assert sanitize(parse(Pairs, {"settings": {key: "v"}}))["settings"] == {key: "v"}


def test_sanitize_redacts_secret_keys_in_nested_mappings_and_lists():
    raw = {
        "anything": {
            "settings": {"host": "db1", "password": "pw1"},
            "logins": [{"user": "a", "pwd": "pw2"}, ({"Secret": "pw3"},), "plain"],
        }
    }
    out = sanitize(parse(Pairs, raw))
    assert out["anything"] == {
        "settings": {"host": "db1", "password": "<redacted>"},
        "logins": [{"user": "a", "pwd": "<redacted>"}, ({"Secret": "<redacted>"},), "plain"],
    }
    assert all(v not in str(out) for v in ("pw1", "pw2", "pw3"))
    pair = NamedPair("a", {"pwd": "pw4"})  # a NamedTuple too: walked, never rebuilt as one
    assert sanitize(parse(Pairs, {"anything": {"p": pair}}))["anything"] == {
        "p": ("a", {"pwd": "<redacted>"})
    }


class NamedPair(typing.NamedTuple):
    name: str
    extra: dict


def test_internal_field_refused_at_top_level_allowed_for_child():
    e = err({"table": "t", "classification": "public"})
    assert "classification" in e.message
    assert parse(P, {"table": "t", "classification": "public"}, caller="x").classification == (
        "public"
    )


def test_literal_named_in_error():
    e = err({"table": "t", "mode": "c"})
    assert "expected one of a|b" in e.message


def test_cli_list_fields_take_several_values():
    """A repeated flag or several positional words reach a list field as a list of words."""
    p = parse(P, {"table": "t", "tags": ["x", "y"], "ids": ["1", "2"]}, from_cli=True)
    assert p.tags == ["x", "y"] and p.ids == (1, 2)  # each word as the item type, in its type
    assert parse(P, {"table": "t", "binds": ["a"]}, from_cli=True).binds == ("a",)
    # one value: a plain word is one item; a JSON list or `none` still works as before
    assert parse(P, {"table": "t", "tags": ["x"]}, from_cli=True).tags == ["x"]
    assert parse(P, {"table": "t", "tags": "x"}, from_cli=True).tags == ["x"]  # a prompt
    assert parse(P, {"table": "t", "tags": ['["x", "y"]']}, from_cli=True).tags == ["x", "y"]
    assert parse(P, {"table": "t", "ids": "[3, 4]"}, from_cli=True).ids == (3, 4)
    assert parse(P, {"table": "t", "tags": ["none"]}, from_cli=True).tags is None
    e = err({"table": "t", "ids": ["1", "x"]}, from_cli=True)
    assert "`ids`" in e.message and "once per value" in e.hint and "JSON" not in e.hint
    err({"table": "t", "ids": ["1", "2"]})  # words become numbers only from the CLI


def test_cli_hints():
    e = err({"table": "t", "opts": "x"}, from_cli=True)
    assert "--opts '{" in e.hint  # a mapping is still given as JSON
    e = err({"table": "t", "dry": "maybe"}, from_cli=True)
    assert "true/false/yes/no/1/0" in e.hint
    e = err({"table": "t", "ratio": "nan"}, from_cli=True)
    assert "finite" in e.hint
    err({"table": "t", "ratio": "inf"}, from_cli=True)


def test_optional_str_keeps_none_word():
    @dataclass(frozen=True, kw_only=True)
    class Q(Params):
        s: str | None = None
        n: int | None = 1

    assert parse(Q, {"s": "none", "n": "null"}, from_cli=True) == Q(s="none", n=None)


@dataclass(frozen=True, kw_only=True)
class Pairs(Params):
    settings: Mapping[str, str | int | float | bool] = field(default_factory=dict)
    anything: Mapping[str, Any] | None = None


def test_cli_mapping_takes_key_value_words():
    """A mapping with text keys takes KEY=VALUE words (a repeated flag), as cmd.exe and
    PowerShell 5.1 can't pass JSON: each VALUE is read as JSON when it is JSON, else as
    text. One JSON object still works."""
    words = ["host=db1", "port=1521", "ssl=true", 'code="01"', "path=a=b", "empty="]
    got = parse(Pairs, {"settings": words}, from_cli=True).settings
    assert got == {
        "host": "db1", "port": 1521, "ssl": True, "code": "01", "path": "a=b", "empty": ""
    }  # fmt: skip
    assert parse(Pairs, {"settings": ['{"host": "db2"}']}, from_cli=True).settings == {
        "host": "db2"
    }
    assert parse(Pairs, {"settings": "port=1"}, from_cli=True).settings == {"port": 1}  # a prompt
    assert parse(Pairs, {"anything": ["keys=[1, 2]"]}, from_cli=True).anything == {"keys": [1, 2]}
    assert parse(Pairs, {"anything": ["none"]}, from_cli=True).anything is None
    assert parse(Pairs, {"settings": ["x=NaN"]}, from_cli=True).settings == {"x": "NaN"}
    assert parse(Pairs, {"settings": [" host =db3"]}, from_cli=True).settings == {"host": "db3"}


def test_cli_mapping_keeps_the_text_of_a_value_json_would_change():
    """A VALUE is read as JSON only when it reads back the same: `3.10` (a version), `1e3`,
    `01`, `-0` and `True` stay text, so nothing is changed without a word."""
    words = ["python=3.10", "v=1e3", "zero=01", "neg=-0", "flag=True", "big=1e400", "f=2.5"]
    words += ["ok=true", "n=1521", "neg1=-1"]
    got = parse(Pairs, {"settings": words}, from_cli=True).settings
    assert got == {
        "python": "3.10", "v": "1e3", "zero": "01", "neg": "-0", "flag": "True",
        "big": "1e400", "f": 2.5, "ok": True, "n": 1521, "neg1": -1,
    }  # fmt: skip
    anything = ["xs=[3.10, 1]", "ys=[1,2]", 'obj={"v": 1.50}', 'o2={"v":1.5}', "nil=null"]
    assert parse(Pairs, {"anything": anything}, from_cli=True).anything == {
        "xs": "[3.10, 1]",
        "ys": [1, 2],
        "obj": '{"v": 1.50}',
        "o2": {"v": 1.5},
        "nil": None,
    }


def test_cli_mapping_keeps_json_nested_too_deep_to_read_as_text():
    """JSON nested past Python's recursion limit raises RecursionError, no ValueError: it is
    kept as the text, as any value JSON can't read, never a crash."""
    deep = "[" * 100_000 + "]" * 100_000
    got = parse(Pairs, {"anything": [f"deep={deep}", "n=1"]}, from_cli=True).anything
    assert got == {"deep": deep, "n": 1}
    with pytest.raises(DeboxError) as e:  # one word: read as the whole mapping, then refused
        parse(Pairs, {"anything": deep}, from_cli=True)
    assert e.value.code == "INVALID_PARAMS"


@pytest.mark.parametrize("words", [["host"], ["=s3cret"], ["host=s3cret", "port"], ["ok=[1]"]])
def test_cli_mapping_refuses_other_words_with_both_forms_in_the_hint(words):
    with pytest.raises(DeboxError) as e:
        parse(Pairs, {"settings": words}, from_cli=True)
    assert e.value.code == "INVALID_PARAMS" and "`settings`" in e.value.message
    assert "--settings KEY=VALUE" in e.value.hint and "--settings '{" in e.value.hint
    assert "s3cret" not in e.value.message + e.value.hint  # values are never echoed


def test_a_wrong_type_for_a_list_field_shows_the_list_form():
    @dataclass(frozen=True, kw_only=True)
    class Q(Params):
        keys: typing.Sequence[str]
        ids: tuple[int, ...] = ()
        names: frozenset[str] = frozenset()

    with pytest.raises(DeboxError) as e:
        parse(Q, {"keys": "id"})
    assert 'Set `keys` to a list or tuple of str, e.g. `keys=["id"]`' in e.value.hint
    with pytest.raises(DeboxError) as e:
        parse(Q, {"keys": ["id"], "ids": "7"})
    assert "Set `ids` to a list or tuple of int, e.g. `ids=[1]`" in e.value.hint
    with pytest.raises(DeboxError) as e:  # a list is no set: the hint does not offer one
        parse(Q, {"keys": ["id"], "names": ["id"]})
    assert e.value.hint.startswith("Set `names` to a frozenset of str.")


@dataclass(frozen=True, kw_only=True)
class Tuples(Params):
    columns: tuple[str, ...] | None = None
    ids: tuple[int, ...] = ()
    pair: tuple[str, int] | None = None


def test_a_list_is_taken_for_a_tuple_field():
    """A Python caller passes a list where the field is a tuple (a notebook's
    `columns=["id"]`). It was refused with a hint to pass the list it was given; it is
    taken as the tuple, so the params stay hashable."""
    got = parse(Tuples, {"columns": ["id"], "ids": [1, 2], "pair": ["a", 1]})
    assert (got.columns, got.ids, got.pair) == (("id",), (1, 2), ("a", 1))
    assert hash(got) == hash(Tuples(columns=("id",), ids=(1, 2), pair=("a", 1)))
    assert parse(Tuples, {"ids": []}).ids == ()


@pytest.mark.parametrize(
    ("raw", "message", "hint"),
    [
        (
            {"ids": ["s3cret"]},
            "`ids`: expected tuple[int, ...], got list of str",
            "Set `ids` to a list or tuple of int, e.g. `ids=[1]`.",
        ),
        (
            {"columns": [1, "s3cret"]},
            "`columns`: expected tuple[str, ...] | None, got list of int, str",
            'Set `columns` to a list or tuple of str, e.g. `columns=["id"]`.',
        ),
        (
            {"pair": ["s3cret"]},
            "`pair`: expected tuple[str, int] | None, got list of str",
            'Set `pair` to a list or tuple of 2 values (str, int), e.g. `pair=["id", 1]`.',
        ),
        (
            {"ids": "s3cret"},
            "`ids`: expected tuple[int, ...], got str",
            "Set `ids` to a list or tuple of int, e.g. `ids=[1]`.",
        ),
    ],
)
def test_a_wrong_value_for_a_tuple_field_is_refused_naming_its_shape(raw, message, hint):
    """A list is right for a tuple field, so its refusal names what the items must be: never
    "expected tuple, got list" with a hint to pass a list. No value is echoed."""
    with pytest.raises(DeboxError) as e:
        parse(Tuples, raw)
    assert e.value.code == "INVALID_PARAMS"
    assert message in e.value.message
    assert e.value.hint.startswith(hint)
    assert "s3cret" not in e.value.message + e.value.hint


def test_a_list_field_of_mappings_or_other_things_does_not_show_a_string_example():
    @dataclass(frozen=True, kw_only=True)
    class Q(Params):
        rules: list[dict[str, typing.Any]]
        tags: list[typing.Any] = ()

    with pytest.raises(DeboxError) as e:
        parse(Q, {"rules": "id"})
    assert 'Set `rules` to a list of dict[str, Any], e.g. `rules=[{"key": "value"}]`' in (
        e.value.hint
    )
    assert '["id"]' not in e.value.hint
    with pytest.raises(DeboxError) as e:
        parse(Q, {"rules": [{"a": 1}], "tags": "x"})
    assert e.value.hint.startswith("Set `tags` to a list of values.")
