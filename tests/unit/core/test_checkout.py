"""core.checkout: the source checkout main runs from, and the feature names a runtime takes.
Storage builds runtimes from it and the runtimes module reads its plugin catalog, so both use
this one helper (the runtimes module may not import storage)."""

from __future__ import annotations

from pathlib import Path

import pytest

from debox.core import checkout as core_checkout
from debox.core.checkout import checkout, feature_text, split_feature
from debox.core.errors import DeboxError
from debox.storage import envdef, envs

ROOT = Path(__file__).resolve().parents[3]


def test_checkout_is_the_repository_root():
    assert checkout() == ROOT
    assert (checkout() / "src" / "debox" / "core" / "checkout.py").is_file()


def test_checkout_outside_a_checkout_is_hinted(tmp_path):
    fake = tmp_path / "site-packages" / "debox" / "core" / "checkout.py"
    fake.parent.mkdir(parents=True)
    with pytest.raises(DeboxError) as caught:
        checkout(fake)
    assert caught.value.code == "NOT_A_CHECKOUT"
    assert "checkout" in caught.value.hint and "run.sh" in caught.value.hint
    assert str(tmp_path / "site-packages" / "debox") in caught.value.message


def test_storage_uses_the_core_helper():
    """One helper: storage's names are the core functions, not copies."""
    assert envs.checkout is core_checkout.checkout
    assert envs.split_feature is core_checkout.split_feature
    assert envs.feature_text is core_checkout.feature_text
    assert envdef.split_feature is core_checkout.split_feature


@pytest.mark.parametrize(
    ("text", "plugin", "extras"),
    [
        ("echo", "echo", set()),
        ("db[oracle]", "db", {"oracle"}),
        (" DB[Oracle,postgres] ", "db", {"oracle", "postgres"}),
        ("db[run]", "db", set()),  # run is implied
        ("toolkit[fixedwidth]", "toolkit", {"fixedwidth"}),
    ],
)
def test_split_feature(text, plugin, extras):
    assert split_feature(text) == (plugin, frozenset(extras))


@pytest.mark.parametrize("text", ["", "db[", "db[oracle", "[oracle]", "db oracle", "../db"])
def test_split_feature_refuses_what_is_no_feature(text):
    with pytest.raises(DeboxError) as caught:
        split_feature(text)
    assert caught.value.code == "INVALID_PARAMS"
    assert "db[oracle]" in caught.value.hint


def test_feature_text_sorts_extras():
    assert feature_text("db", {"postgres", "oracle"}) == "db[oracle,postgres]"
    assert feature_text("echo", ()) == "echo"
