"""Archives: the one ratio rule a zip's part or member is held to (a workbook's too)."""

from __future__ import annotations

from debox_files import archives


def test_one_ratio_rule_for_archives_and_workbooks():
    """A member over 1 MiB that unpacks to more than 100 times its packed size is a bomb,
    in an archive and in a workbook alike; a smaller one never is."""
    from debox_files.types.excel import package

    assert (archives.RATIO, archives.SMALL) == (100, 2**20)
    assert not archives.expands_too_much(archives.SMALL, 0)  # small: never a bomb
    assert archives.expands_too_much(archives.SMALL + 1, 0)
    assert not archives.expands_too_much(100 * 2**20, 2**20)  # exactly 100 times
    assert archives.expands_too_much(100 * 2**20 + 1, 2**20)
    assert package.expands_too_much is archives.expands_too_much
