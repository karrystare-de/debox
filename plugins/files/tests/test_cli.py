"""`debox files ...`: DIR/NAME split for the reader, and a pattern's format asked for in a
terminal when nothing says it."""

from __future__ import annotations

import builtins
import json
import sys

import pytest
from plugins.files.tests.files_helpers import put


def tty(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)


def test_fetch_all_reads_dir_and_name_from_one_argument(s, cli):
    put(s, "in/orders.csv", "id,code\n1,007\n")
    code, out, err = cli("files", "fetch-all", "raw", "in/orders.csv", "--json")
    assert code == 0, err
    assert json.loads(out)["report"]["inputs"] == [{"path": "in/orders.csv", "bytes": 14}]


def test_a_pattern_s_format_is_asked_for_in_a_terminal(s, cli, monkeypatch):
    put(s, "x/data_1", "id\n1\n")
    put(s, "x/data_2", "id\n2\n")
    tty(monkeypatch)
    asked = []
    monkeypatch.setattr(builtins, "input", lambda p="": asked.append(p) or "csv")
    code, out, err = cli("files", "fetch-all", "raw", "x/data_*")
    assert code == 0, err
    assert len(asked) == 1 and asked[0].startswith("format")
    assert "1) csv" in out


def test_a_pattern_s_format_is_not_asked_for_outside_a_terminal(s, cli, monkeypatch):
    put(s, "x/data_1", "id\n1\n")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(builtins, "input", lambda p="": pytest.fail("prompted"))
    code, out, err = cli("files", "fetch-all", "raw", "x/data_*")
    assert code != 0 and "FORMAT_REQUIRED" in err and "format=" in err
    tty(monkeypatch)
    code, out, _ = cli("--json", "files", "fetch-all", "raw", "x/data_*")
    assert json.loads(out)["errors"][0]["code"] == "FORMAT_REQUIRED"


def test_a_single_file_s_format_is_asked_for_in_a_terminal(s, cli, monkeypatch):
    put(s, "x/export", "id\n1\n")
    tty(monkeypatch)
    asked = []
    monkeypatch.setattr(builtins, "input", lambda p="": asked.append(p) or "csv")
    code, out, err = cli("files", "fetch-all", "raw", "x/export")
    assert code == 0, err
    assert len(asked) == 1 and asked[0].startswith("format")


def test_xml_options_pass_as_json(s, cli):
    """The README's form: --xml '{...}'."""
    put(s, "in/feed.xml", '<feed><day><order id="7"><amount>5.50</amount></order></day></feed>')
    options = {"records": "//order", "types": {"@id": "int64", "amount": "decimal128(10, 2)"}}
    code, out, err = cli(
        "files", "fetch-all", "raw", "in/feed.xml", "--xml", json.dumps(options), "--json"
    )
    assert code == 0, err
    result = json.loads(out)
    assert result["report"]["options"] == options and result["metrics"]["rows"] == 1
