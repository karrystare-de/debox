"""The processor catalog (Task 14): plugins and kits from the checkout, their features, and
how a feature or kit named for a runtime is checked against them."""

from __future__ import annotations

import pytest
from tests.unit.runtimes.runtimes_helpers import (  # noqa: F401 (pytest fixtures)
    add_kit,
    add_plugin,
    checkout_fixture,
    d_fixture,
    err,
    make_checkout,
    make_d_fixture,
    ok,
    storage_fixture,
)

from debox.core.checkout import checkout as real_checkout
from debox.core.errors import DeboxError
from debox.runtimes import common as runtimes_common
from debox.runtimes.plugins import ProcessorInfo, plugin_catalog, wanted


def features(d, **params) -> dict[str, dict]:
    return {r["feature"]: r for r in ok(d.dispatch("runtimes.plugins", **params))["features"]}


def test_plugins_lists_features_and_kits(d, storage):
    got = features(d)
    assert list(got) == [
        "dataset",
        "db",
        "db[oracle]",
        "db[postgres]",
        "toolkit",
        "toolkit[activemq]",
        "toolkit[csvdoctor]",
        "toolkit[fixedwidth]",
    ]  # plugins by name, then kits by name; echo is only for tests
    assert got["db[oracle]"] == {
        "feature": "db[oracle]",
        "kind": "plugin",
        "title": "Db",
        "help": "Oracle databases (oracledb)",  # [tool.debox.features]
        "tags": "sql",
    }
    assert got["db"]["help"] == "installs pyarrow"  # no help given: what it installs
    assert got["dataset"]["help"] == "installs deltalake"
    assert got["toolkit"]["help"] == "The toolkit's catalog."  # the `run` key is the base's
    assert got["toolkit[activemq]"] == {
        "feature": "toolkit[activemq]",
        "kind": "kit",
        "title": "Activemq kit",
        "help": "installs stomp-py",
        "tags": "messaging",
    }
    assert got["toolkit[csvdoctor]"]["help"] == "installs nothing beyond debox"
    assert "echo" in features(d, internal=True)
    assert set(features(d, kind="kit")) == {
        "toolkit[activemq]",
        "toolkit[csvdoctor]",
        "toolkit[fixedwidth]",
    }
    assert "toolkit[fixedwidth]" not in features(d, kind="plugin")
    assert storage.calls == []  # read from the checkout alone
    err(d.dispatch("runtimes.plugins", kind="tool"), "INVALID_PARAMS")


def test_catalog_of_the_real_checkout():
    ck = real_checkout()
    found = plugin_catalog(ck)
    plugins = {p.name: p for p in found if p.kind == "plugin"}
    kits = {k.name: k for k in found if k.kind == "kit"}
    assert "echo" not in plugins  # internal
    assert plugins["dataset"].features == {  # its `run` extra, the base feature
        "dataset": "installs deltalake and duckdb: read and write lake tables, and query them "
        "with SQL"
    }
    assert found.broken == {}  # the real checkout has no broken pyproject.toml
    every = {p.name: p for p in plugin_catalog(ck, internal=True).processors}
    assert every["echo"] == ProcessorInfo(
        name="echo",
        kind="plugin",
        title="Echo",
        summary="Test fixture that proves runtime routing.",
        # echo[echo]: the `echo` platform's extra, which a profile on it plans
        features={
            "echo": "installs nothing beyond debox",
            "echo[echo]": "installs nothing beyond debox",
        },
        tags=("test",),
    )
    folders = {
        p.name
        for where in ("tools", "utils")
        for p in (ck / "toolkit" / where).iterdir()
        if (p / "pyproject.toml").is_file()
    }
    assert set(kits) == folders and "activemq" in kits
    assert all(list(k.features) == [f"toolkit[{k.name}]"] for k in kits.values())
    assert kits["activemq"].title == "ActiveMQ connection check"
    assert kits["activemq"].features["toolkit[activemq]"] == "installs stomp-py"
    assert "messaging" in kits["activemq"].tags


def test_folders_that_are_no_processor_are_skipped(tmp_path):
    ck = make_checkout(tmp_path)
    for hidden in ("plugins/.cache", "plugins/_draft", "toolkit/utils/__pycache__"):
        (ck / hidden).mkdir()
        (ck / hidden / "pyproject.toml").write_text("not [ toml", encoding="utf-8")
    (ck / "plugins" / "notes").mkdir()  # no pyproject.toml
    names = [p.name for p in plugin_catalog(ck)]
    assert names == ["dataset", "db", "toolkit", "activemq", "csvdoctor", "fixedwidth"]
    assert plugin_catalog(tmp_path / "empty").processors == ()


@pytest.mark.parametrize(
    ("where", "text", "why", "ask"),
    [
        ("plugins/broken", "not [ toml", "can't be read", {"features": ["broken"]}),
        (
            "plugins/plain",
            '[project]\nname = "debox-plain"\n',
            "no [tool.debox]",
            {"features": ["plain"]},
        ),
        (
            "toolkit/tools/nokit",
            '[project]\nname = "kit-nokit"\n',
            "no [tool.kit]",
            {"kit": ["nokit"]},
        ),
    ],
)
def test_a_broken_processor_is_skipped_with_a_warning(d, storage, checkout, where, text, why, ask):
    """One broken pyproject.toml blocks nothing but itself: it is left out with a hinted
    warning, and only installing that one fails."""
    (checkout / where).mkdir(parents=True)
    (checkout / where / "pyproject.toml").write_text(text, encoding="utf-8")
    res = d.dispatch("runtimes.plugins")
    assert "db[oracle]" in [r["feature"] for r in ok(res)["features"]]  # the rest is listed
    (w,) = res.warnings
    assert w.code == "BAD_PROCESSOR" and why in w.message and where.split("/")[-1] in w.message
    assert "plugins/README.md" in w.hint
    res = d.dispatch("runtimes.create", name="dev", features=["db"])
    assert ok(res)["features"] == ["db"] and [w.code for w in res.warnings] == ["BAD_PROCESSOR"]
    calls = len(storage.calls)
    e = err(d.dispatch("runtimes.install", name="dev", **ask), "BAD_PROCESSOR")
    assert why in e.message and len(storage.calls) == calls


def test_kits_need_the_toolkit_plugin(d, storage, tmp_path, monkeypatch):
    bare = make_checkout(tmp_path / "bare", toolkit=False)
    monkeypatch.setattr(runtimes_common, "checkout", lambda start=None: bare)
    assert "toolkit[fixedwidth]" in features(d, kind="kit")  # listed all the same
    ok(d.dispatch("runtimes.create", name="dev"))
    calls = len(storage.calls)
    e = err(d.dispatch("runtimes.install", name="dev", kit=["fixedwidth"]), "KIT_NOT_READY")
    assert "uv run --project toolkit kit show fixedwidth" in e.hint
    err(
        d.dispatch("runtimes.install", name="dev", features=["toolkit[csvdoctor]"]), "KIT_NOT_READY"
    )
    err(d.dispatch("runtimes.create", name="erp", features=["toolkit"]), "KIT_NOT_READY")
    assert len(storage.calls) == calls  # nothing sent to storage


def test_wanted_normalizes_checks_and_drops_repeats(tmp_path):
    ck = make_checkout(tmp_path)
    add_plugin(ck, "files", extras={"run": [], "sftp": ["paramiko>=3,<5"]})
    add_kit(ck, "utils", "sqlfmt", ["sqlglot>=25"])
    cat = plugin_catalog(ck)
    got = wanted(cat, ["Files[SFTP]", "db[run]", "db", " dataset "], ["SqlFmt", "sqlfmt"])
    assert got == ["files[sftp]", "db", "dataset", "toolkit[sqlfmt]"]
    for bad_kit in ("a b", "x[y]", ""):
        with pytest.raises(DeboxError) as caught:
            wanted(cat, [], [bad_kit])
        assert caught.value.code == "INVALID_PARAMS"
    with pytest.raises(DeboxError) as caught:
        wanted(cat, ["files[ftp]"], [])
    assert caught.value.code == "FEATURE_UNKNOWN" and "files[sftp]" in caught.value.hint
    with pytest.raises(DeboxError) as caught:
        wanted(cat, ["echo"], [])  # internal plugins only when the catalog has them
    assert caught.value.code == "FEATURE_UNKNOWN"
    assert wanted(plugin_catalog(ck, internal=True), ["echo"], []) == ["echo"]


def test_a_broken_toolkit_plugin_is_why_kits_fail(tmp_path):
    ck = make_checkout(tmp_path)
    (ck / "plugins" / "toolkit" / "pyproject.toml").write_text("not [ toml", encoding="utf-8")
    cat = plugin_catalog(ck)
    assert [w.code for w in cat.warnings()] == ["BAD_PROCESSOR"]
    assert wanted(cat, ["db"], []) == ["db"]  # the rest still installs
    for feats, kits in ((["toolkit[fixedwidth]"], []), ([], ["fixedwidth"])):
        with pytest.raises(DeboxError) as caught:
            wanted(cat, feats, kits)
        assert caught.value.code == "BAD_PROCESSOR"  # not KIT_NOT_READY: it is there, broken
        assert "toolkit" in caught.value.message and "plugins/README.md" in caught.value.hint
