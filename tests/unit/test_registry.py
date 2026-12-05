"""Lookup registry (``registry.*``) through the Dispatcher."""

from __future__ import annotations

import json
import sqlite3

import pytest

import debox
from debox.cli import main
from debox.contracts import Status
from debox.modules.database import AdapterRegistry
from debox.state import inventory

CURRENCY = {"704": "VND", "840": "USD"}


@pytest.fixture
def run(tmp_path):
    settings = {"home": str(tmp_path / "home")}

    def run(operation, **params):
        return debox.run(operation, params, settings=settings, adapters=AdapterRegistry([]))

    run.home = tmp_path / "home"
    return run


def code(out):
    return out.result.errors[0].code


def test_set_then_get_the_docs_example(run):
    out = run("registry.set", namespace="mappings", key="currency", value=CURRENCY)
    assert out.result.status is Status.SUCCESS
    assert out.report["changed"] is True
    got = run("registry.get", namespace="mappings", key="currency").report
    assert got["value"] == CURRENCY


def test_history_records_changes_but_not_no_ops(run):
    run("registry.set", namespace="m", key="k", value=1)
    again = run("registry.set", namespace="m", key="k", value=1)
    assert again.report["changed"] is False
    run("registry.set", namespace="m", key="k", value=2, tags=["t"], description="two")
    run("registry.set", namespace="m", key="k", value=3)  # keeps tags and description
    assert run("registry.get", namespace="m", key="k").report["tags"] == ["t"]
    run("registry.delete", namespace="m", key="k")
    history = run("registry.history", namespace="m", key="k").report["history"]
    assert [(h["op"], h["value"]) for h in history] == [
        ("delete", None),
        ("set", 3),
        ("set", 2),
        ("set", 1),
    ]
    assert code(run("registry.get", namespace="m", key="k")) == "LOOKUP_NOT_FOUND"
    assert code(run("registry.delete", namespace="m", key="k")) == "LOOKUP_NOT_FOUND"


def test_search_follows_changes_and_reads_input_literally(run):
    run(
        "registry.set",
        namespace="errors",
        key="ORA-01031",
        value="insufficient privileges",
        description="grant missing",
    )
    run("registry.set", namespace="mappings", key="currency", value=CURRENCY, tags=["fx"])

    def keys(text, **extra):
        return [e["key"] for e in run("registry.search", text=text, **extra).report["entries"]]

    assert keys("ORA-01031") == ["ORA-01031"]  # not read as FTS syntax
    assert keys("VND") == ["currency"]  # values are searchable
    assert keys("fx") == ["currency"]
    assert keys("privileges", namespace="mappings") == []
    run("registry.set", namespace="mappings", key="currency", value={"978": "EUR"})
    assert keys("VND") == []
    run("registry.delete", namespace="errors", key="ORA-01031")
    assert keys("grant") == []
    assert code(run("registry.search", text="   ")) == "INVALID_PARAMS"


def test_list_namespaces_entries_and_tags(run):
    run("registry.set", namespace="a", key="x", value=1, tags=["t"])
    run("registry.set", namespace="a", key="y", value=2)
    run("registry.set", namespace="b", key="x", value=1)
    spaces = run("registry.list").report["namespaces"]
    assert [(n["namespace"], n["keys"]) for n in spaces] == [("a", 2), ("b", 1)]
    assert [e["key"] for e in run("registry.list", namespace="a").report["entries"]] == ["x", "y"]
    assert [e["namespace"] for e in run("registry.list", tag="t").report["entries"]] == ["a"]


def test_diff_compares_two_namespaces(run):
    for ns, values in {"dev": {"a": 1, "b": 2, "c": 3}, "prod": {"b": 2, "c": 30, "d": 4}}.items():
        for k, v in values.items():
            run("registry.set", namespace=ns, key=k, value=v)
    diff = run("registry.diff", left="dev", right="prod").report
    assert (diff["only_left"], diff["only_right"]) == (["a"], ["d"])
    assert diff["different"] == [{"key": "c", "left": 3, "right": 30}]


@pytest.mark.parametrize(
    "params, expected",
    [
        ({"namespace": "Bad NS", "key": "k", "value": 1}, "BAD_NAMESPACE"),
        ({"namespace": "m", "key": "", "value": 1}, "BAD_KEY"),
        ({"namespace": "m", "key": "a\nb", "value": 1}, "BAD_KEY"),
        ({"namespace": "m", "key": "k", "value": float("nan")}, "INVALID_VALUE"),
        ({"namespace": "m", "key": "k", "value": {"db": {"password": "x"}}}, "SECRET_IN_SETTINGS"),
        ({"namespace": "m", "key": "k", "value": 1, "colour": "red"}, "UNKNOWN_PARAMS"),
        ({"namespace": "m", "key": "k"}, "MISSING_PARAMS"),
    ],
)
def test_bad_input_is_refused(run, params, expected):
    assert code(run("registry.set", **params)) == expected


def test_export_and_import_preview_by_default(run, tmp_path):
    run("registry.set", namespace="mappings", key="currency", value=CURRENCY, tags=["fx"])
    run("registry.set", namespace="mappings", key="branch", value={"001": 10})
    path = tmp_path / "lookups.json"
    assert run("registry.export", path=str(path)).result.status is Status.SUCCESS
    assert code(run("registry.export", path=str(path))) == "FILE_EXISTS"

    document = json.loads(path.read_text())
    document["lookups"][0]["value"] = {"001": 11}  # branch changes
    document["lookups"].append({"namespace": "mappings", "key": "new", "value": True})
    path.write_text(json.dumps(document))

    preview = run("registry.import", path=str(path))
    assert preview.result.metrics == {"added": 1, "changed": 1, "unchanged": 1}
    assert preview.report["applied"] is False
    assert run("registry.get", namespace="mappings", key="branch").report["value"] == {"001": 10}

    applied = run("registry.import", path=str(path), apply=True)
    assert applied.report["applied"] is True
    assert run("registry.get", namespace="mappings", key="branch").report["value"] == {"001": 11}
    assert run("registry.get", namespace="mappings", key="new").report["value"] is True
    history = run("registry.history", namespace="mappings", key="currency").report["history"]
    assert len(history) == 1  # unchanged entries are not rewritten


def test_a_bad_import_writes_nothing(run, tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(
        json.dumps(
            {
                "format": "debox.registry.lookups",
                "schema_version": 1,
                "lookups": [
                    {"namespace": "m", "key": "ok", "value": 1},
                    {"namespace": "m", "key": "bad", "value": {"secret_key": "x"}},
                ],
            }
        )
    )
    assert code(run("registry.import", path=str(path), apply=True)) == "SECRET_IN_SETTINGS"
    assert run("registry.list").report["namespaces"] == []
    path.write_text(json.dumps({"format": "debox.registry.lookups", "schema_version": 2}))
    assert code(run("registry.import", path=str(path))) == "BAD_IMPORT"


def test_history_and_fts_roll_back_with_a_failed_write(run):
    run("registry.set", namespace="m", key="k", value=1)
    con = sqlite3.connect(run.home / "state" / "registry.sqlite")
    con.execute(
        "CREATE TRIGGER boom BEFORE INSERT ON lookup_history BEGIN SELECT RAISE(ABORT, 'x'); END"
    )
    con.commit()
    con.close()
    out = run("registry.set", namespace="m", key="k", value=2)
    assert out.result.status is Status.FAILED
    assert run("registry.get", namespace="m", key="k").report["value"] == 1
    assert [e["key"] for e in run("registry.search", text="m").report["entries"]] == ["k"]


def test_registry_file_is_classified_state():
    assert inventory.classify("state/registry.sqlite").cls == inventory.PRIMARY
    assert inventory.classify("state/registry.sqlite-wal").cls == inventory.REBUILDABLE


def test_cli_set_text_and_json_values(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "home"))
    assert main(["registry", "set", "m", "code", "007"]) == 0
    assert main(["registry", "set", "m", "fx", '{"704": "VND"}', "--json-value"]) == 0
    capsys.readouterr()
    assert main(["registry", "get", "m", "code"]) == 0
    assert json.loads(capsys.readouterr().out)["value"] == "007"  # text keeps leading zeros
    assert main(["registry", "get", "m", "fx"]) == 0
    assert json.loads(capsys.readouterr().out)["value"] == {"704": "VND"}
    with pytest.raises(SystemExit):
        main(["registry", "set", "m", "bad", "{oops", "--json-value"])
