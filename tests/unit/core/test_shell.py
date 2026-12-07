from __future__ import annotations

import shlex

import pytest

from debox.core.shell import quoted, word

MARKER = "requests==2.32.3; python_version >= '3.12'"


@pytest.mark.parametrize(
    "value",
    [
        "requests==2.32.3",
        "requests>=2.31",
        "requests!=2.0",
        MARKER,
        'requests; python_version >= "3.12"',
        "a 'b' \"c\"",
        "cost$HOME",
        "50%",
        "back\\slash",
        "",
    ],
)
def test_a_quoted_value_parses_back_as_one_word(value):
    said = f"debox runtimes install dev --package {quoted(value)}"
    assert shlex.split(said) == ["debox", "runtimes", "install", "dev", "--package", value]


@pytest.mark.parametrize("value", ["requests==2.32.3", "requests>=2.31", "requests!=2.0", MARKER])
def test_double_quotes_when_nothing_in_the_value_expands(value):
    # bash, zsh, cmd.exe and PowerShell all take a double-quoted word with no " $ ` \ % or !
    assert quoted(value) == f'"{value}"'


@pytest.mark.parametrize("value", ['requests; python_version >= "3.12"', "cost$HOME", "50%"])
def test_single_quotes_when_double_quotes_would_expand_it(value):
    assert quoted(value) == f"'{value}'"


@pytest.mark.parametrize("feature", ["db", "dataset", "db[oracle]", "db[oracle,postgres]"])
def test_a_word_is_quoted_only_when_a_shell_needs_it(feature):
    assert shlex.split(f"debox runtimes install dev {word(feature)}")[-1] == feature
    assert (word(feature) == feature) == ("[" not in feature)
