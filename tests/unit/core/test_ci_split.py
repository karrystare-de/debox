"""The CI split: `pytest --part I/N` runs only the whole test files dealt to part I of N by their
stored times (`tests/durations.json`), so CI can spread one run over N runners. The parts must
cover the suite exactly once."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

ROOT = Path(__file__).parents[3]
NEW = "tests/unit/brand_new/test_brand_new.py"

_spec = importlib.util.spec_from_file_location("root_conftest", ROOT / "conftest.py")
root_conftest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(root_conftest)
deal = root_conftest.deal


def _repo_test_files() -> list[str]:
    return sorted(
        path.relative_to(ROOT).as_posix()
        for top in ("tests", "plugins")
        for path in (ROOT / top).rglob("test_*.py")
    )


def _stored() -> dict[str, float]:
    return root_conftest.read_durations(ROOT)


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_every_test_file_of_the_repo_is_in_exactly_one_part(count):
    files = _repo_test_files()
    parts = deal(files, _stored(), count)
    assert len(parts) == count
    assert all(parts)
    assert sorted(f for part in parts for f in part) == files  # all of them, none twice


def test_a_new_test_file_lands_in_exactly_one_part():
    parts = deal([*_repo_test_files(), NEW], _stored(), 3)
    assert [NEW in part for part in parts].count(True) == 1


def test_a_file_without_a_stored_time_counts_as_the_mean():
    # mean 3: a (4) opens part 1, new (3) part 2, b (2) joins the lighter part 2
    assert deal(["a", "b", "new"], {"a": 4.0, "b": 2.0}, 2) == [["a"], ["b", "new"]]


def test_longest_files_go_first_to_the_lightest_part():
    seconds = {name: float(t) for name, t in zip("abcdefg", [7, 6, 5, 4, 3, 2, 1], strict=True)}
    parts = deal(list(seconds), seconds, 2)
    assert [sum(seconds[f] for f in part) for part in parts] == [14.0, 14.0]


def test_the_deal_does_not_depend_on_the_order_files_come_in():
    files = _repo_test_files()
    assert deal(files[::-1], _stored(), 3) == deal(files, _stored(), 3)


def test_the_stored_times_split_the_repo_evenly():
    seconds = _stored()
    files = [f for f in _repo_test_files() if f in seconds]
    totals = [sum(seconds[f] for f in part) for part in deal(files, seconds, 3)]
    assert max(totals) - min(totals) <= max(seconds.values())


# The hook itself, run on a small suite with the repository's own conftest.py.


TWO_TESTS = "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n"


def _suite(pytester: pytest.Pytester, files: int = 6) -> None:
    pytester.makeconftest((ROOT / "conftest.py").read_text(encoding="utf-8"))
    pytester.makepyfile(**{f"test_f{i}": TWO_TESTS for i in range(files)})


def _collected(pytester: pytest.Pytester, *args: str) -> list[str]:
    result = pytester.runpytest("--collect-only", "-q", *args)
    assert result.ret == pytest.ExitCode.OK
    return [line for line in result.outlines if "::" in line]


def test_the_parts_cover_the_collection_exactly_once(pytester):
    _suite(pytester)
    everything = _collected(pytester)
    parts = [_collected(pytester, "--part", f"{i}/3") for i in (1, 2, 3)]
    assert all(parts)
    assert sorted(test for part in parts for test in part) == sorted(everything)


def test_a_part_keeps_whole_files(pytester):
    _suite(pytester)
    part = _collected(pytester, "--part", "2/3")
    files = {test.split("::")[0] for test in part}
    assert sorted(part) == sorted(f"{f}::{t}" for f in files for t in ("test_a", "test_b"))


def test_one_part_of_one_is_the_whole_run(pytester):
    _suite(pytester)
    assert _collected(pytester, "--part", "1/1") == _collected(pytester)


@pytest.mark.parametrize("value", ["0/3", "4/3", "2", "a/b", "1/0", "-1/2"])
def test_a_bad_part_says_how_to_write_one(pytester, value):
    _suite(pytester, files=1)
    result = pytester.runpytest(f"--part={value}")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*--part*I/N*for example 2/3*"])


def test_store_durations_records_the_files_that_ran(pytester):
    _suite(pytester, files=2)
    durations = pytester.path / "tests" / "durations.json"
    durations.parent.mkdir()
    durations.write_text(json.dumps({"test_f0.py": 99.0, "gone/test_old.py": 5.0}))
    result = pytester.runpytest("--store-durations", "test_f1.py")
    assert result.ret == pytest.ExitCode.OK
    stored = json.loads(durations.read_text(encoding="utf-8"))
    # a file that ran is measured, one that did not keeps its time, a deleted one is dropped
    assert sorted(stored) == ["test_f0.py", "test_f1.py"]
    assert stored["test_f0.py"] == 99.0
    assert stored["test_f1.py"] >= 0.0
    assert list(durations.parent.iterdir()) == [durations]  # no staged copy left behind
