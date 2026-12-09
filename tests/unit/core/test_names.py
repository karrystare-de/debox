"""core.names: the rule a scope segment (and so a runtime's name) follows.
Storage checks scope names with it and the runtimes module checks a runtime's name with it
before it asks storage for anything, so both use this one rule (runtimes may not import
storage)."""

from __future__ import annotations

import pytest

from debox.core import names
from debox.storage import scopes


@pytest.mark.parametrize("ok", ["dev", "erp-2", "a.b_c", "0", "x" * 100])
def test_a_segment_matches_the_rule(ok):
    assert names.SEGMENT.fullmatch(ok)
    assert not names.is_reserved(ok)


@pytest.mark.parametrize("bad", ["", "Dev", "-x", ".x", "a b", "a/b", "x" * 101])
def test_a_segment_that_breaks_the_rule(bad):
    assert not names.SEGMENT.fullmatch(bad)


NEW_DEVICES = ["com0", "lpt0", "com¹", "com²", "com³", "lpt¹", "lpt²", "lpt³"]
MORE_DEVICES = ["conin$", "conout$", "clock$"]


@pytest.mark.parametrize(
    "reserved",
    ["con", "CON", "nul.txt", "com1", "lpt9.log", "con .txt", *NEW_DEVICES, *MORE_DEVICES]
    + ["COM0.csv", "Lpt³.tar.gz", "CONIN$", "conout$.txt", "Clock$"],
)
def test_windows_reserved_names(reserved):
    assert names.is_reserved(reserved)


@pytest.mark.parametrize("fine", ["com10", "lpt", "com", "com¹0", "console", "clock", "nul_"])
def test_names_near_a_reserved_one_are_fine(fine):
    assert not names.is_reserved(fine)


def test_one_list_of_windows_device_names():
    """Every device name Windows refuses, in one list core and dispatch both use."""
    from debox.dispatch import files

    assert set(NEW_DEVICES + MORE_DEVICES) <= names.WINDOWS_RESERVED
    assert not hasattr(files, "_RESERVED")


@pytest.mark.parametrize(
    ("text", "fixed"),
    [
        ("Dev", "dev"),
        ("a b", "a-b"),
        ("  My ERP ", "my-erp"),
        ("_x", "x"),
        ("con", "con-1"),
        ("con.txt", "con-1.txt"),  # not con.txt-1: Windows reads that as con too
    ],
)
def test_slug_suggests_a_segment(text, fixed):
    assert names.slug(text) == fixed
    assert names.SEGMENT.fullmatch(fixed) and not names.is_reserved(fixed)


def test_slug_of_nothing_usable_is_empty():
    assert names.slug("///") == ""


def test_the_rule_text_is_the_pattern():
    assert names.SEGMENT.pattern == names.SEGMENT_RULE


def test_storage_uses_the_core_rule():
    """One rule: storage's names are the core objects, not copies."""
    assert scopes.SEGMENT is names.SEGMENT
    assert scopes.SEGMENT_RULE is names.SEGMENT_RULE
    assert scopes.is_reserved is names.is_reserved
    assert scopes.slug is names.slug
