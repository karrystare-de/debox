"""``debox init``, settings validation and the state inventory."""

import json
import os
import stat

import pytest

from debox.cli import main
from debox.contracts import Status
from debox.handlers import build_dispatcher
from debox.modules.database import AdapterRegistry
from debox.runtime import HandlerError
from debox.state import inventory, settings
from debox.state.inventory import StateItem


def init(home):
    with build_dispatcher({"home": str(home)}, adapters=AdapterRegistry([])) as d:
        return d.dispatch("state.init")


def test_init_creates_the_layout_once_and_never_overwrites(tmp_path):
    home = tmp_path / "home"
    first = init(home)
    assert first.result.status is Status.SUCCESS
    assert {
        ".",
        "config/",
        "datasets/",
        "config/settings.toml",
        "templates/settings.example.toml",
    } <= set(first.report["created"])
    settings.load(home / "config" / "settings.toml")  # the example itself is valid
    if os.name == "posix":
        assert stat.S_IMODE(home.stat().st_mode) == 0o700

    (home / "config" / "settings.toml").write_text("[defaults]\nmax_rows = 5\n")
    second = init(home)
    assert second.report["created"] == []
    assert (home / "config" / "settings.toml").read_text() == "[defaults]\nmax_rows = 5\n"
    assert second.result.warnings == ()


def test_init_reports_a_bad_settings_file_without_touching_it(tmp_path):
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "settings.toml").write_text("[defaults]\nmax_row = 5\n")
    out = init(home)
    assert out.result.status is Status.SUCCESS
    assert [w.code for w in out.result.warnings] == ["BAD_SETTING"]
    assert "unknown setting defaults.max_row" in out.result.warnings[0].message


def test_init_inside_a_worktree_is_refused(tmp_path):
    (tmp_path / ".git").mkdir()
    out = init(tmp_path / "home")
    assert out.result.status is Status.FAILED
    assert out.result.errors[0].code == "PATH_IN_SOURCE_TREE"
    assert not (tmp_path / "home").exists()


def test_cli_init(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "h"))
    assert main(["init", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["tool"] == "state.init"


@pytest.mark.parametrize(
    "text, problem",
    [
        ("[defaults]\nmax_rows = '5'\n", "defaults.max_rows must be int"),
        ("[nope]\n", "unknown setting nope"),
        ("defaults = 1\n", "defaults must be a table"),
        ("[classification]\nby_environment = { qa = 1 }\n", "by_environment.qa must be str"),
        ("[defaults\n", "not valid TOML"),
    ],
)
def test_settings_problems_are_reported(tmp_path, text, problem):
    path = tmp_path / "settings.toml"
    path.write_text(text)
    with pytest.raises(HandlerError) as exc:
        settings.load(path)
    assert exc.value.code == "BAD_SETTING" and problem in exc.value.message


def test_settings_accept_own_environment_names(tmp_path):
    path = tmp_path / "settings.toml"
    path.write_text("[classification]\nby_environment = { qa = 'internal' }\n")
    assert settings.load(path)["classification"]["by_environment"] == {"qa": "internal"}


def test_glob_semantics():
    files = StateItem("templates/**", "primary", "file")
    assert files.matches("templates/a/.hidden")
    assert not files.matches("templates")  # ** needs at least one segment
    versions = StateItem("datasets/*/*", "data", "dir")
    assert versions.matches("datasets/x/x-v1-ab")
    assert versions.matches("datasets/x/x-v1-ab/part-0000.parquet")  # dirs cover contents
    assert not versions.matches("datasets/.staging/x--r1/part.parquet")  # * skips dot names
    assert not versions.matches("datasets/x")
    with pytest.raises(ValueError):
        StateItem("x", "precious", "file")


def test_every_file_under_home_classifies_to_exactly_one_item(tmp_path):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    from debox.contracts import ColumnSchema
    from debox.datasets.publish import DatasetWriter

    home = tmp_path / "home"
    init(home)
    writer = DatasetWriter(home, "customers", "run00001")
    pq.write_table(pa.table({"x": [1]}), writer.staging / "part-0000.parquet")
    writer.publish(row_count=1, columns=(ColumnSchema("x", "int64"),))
    leftover = DatasetWriter(home, "customers", "run00002")  # a crashed run's staging
    (leftover.staging / "part-0000.parquet").write_bytes(b"partial")
    snapshot = home / "artifacts" / "catalog" / "r1"
    snapshot.mkdir(parents=True)
    (snapshot / "snapshot.json").write_text("{}")
    (home / "artifacts" / "catalog" / ".r2.r2.partial").mkdir()

    unclassified = []
    for path in home.rglob("*"):
        if path.is_file() or (path.is_dir() and not any(path.iterdir())):
            relative = path.relative_to(home).as_posix()
            if inventory.classify(relative) is None:  # raises if more than one matches
                unclassified.append(relative)
    assert unclassified == []
    assert inventory.classify("datasets/.staging/customers--run00002/part-0000.parquet").cls == (
        "rebuildable"
    )
