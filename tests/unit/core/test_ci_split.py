"""The CI split: `pytest --part I/N` runs only the whole test files of part I of N, dealt by
their stored times (`tests/durations.json`), so CI can spread one run over N runners. The
parts must cover the suite exactly once."""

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
deal, part_of = root_conftest.deal, root_conftest.part_of


def _repo_test_files() -> list[str]:
    return sorted(
        path.relative_to(ROOT).as_posix()
        for top in ("tests", "plugins")
        for path in (ROOT / top).rglob("test_*.py")
    )


def _stored() -> dict[str, float]:
    return root_conftest.read_durations(ROOT)


def _totals(seconds: dict[str, float], count: int) -> list[float]:
    totals = [0.0] * count
    for f, part in deal(seconds, count).items():
        totals[part - 1] += seconds[f]
    return totals


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_every_test_file_of_the_repo_gets_one_part_and_every_part_gets_files(count):
    dealt = deal(_stored(), count)
    parts = [part_of(f, dealt, count) for f in _repo_test_files()]
    assert set(parts) == set(range(1, count + 1))


def test_a_new_test_file_lands_in_the_same_one_part_whatever_else_is_stored():
    stored = _stored()
    dealt, fewer = deal(stored, 3), deal(dict(list(stored.items())[1:]), 3)
    assert NEW not in stored
    assert part_of(NEW, dealt, 3) == part_of(NEW, fewer, 3) in {1, 2, 3}


def test_longest_files_go_first_to_the_lightest_part():
    seconds = {name: float(t) for name, t in zip("abcdefg", [7, 6, 5, 4, 3, 2, 1], strict=True)}
    assert deal(seconds, 2) == {"a": 1, "b": 2, "c": 2, "d": 1, "e": 1, "f": 2, "g": 2}
    assert _totals(seconds, 2) == [14.0, 14.0]


def test_the_deal_does_not_depend_on_the_order_times_are_stored_in():
    stored = _stored()
    assert deal(dict(reversed(stored.items())), 3) == deal(stored, 3)


def test_the_stored_times_split_the_repo_evenly():
    stored = _stored()
    totals = _totals(stored, 3)
    assert max(totals) - min(totals) <= max(stored.values())


# The hooks themselves, on a small suite with the repository's own conftest.py.

TWO_TESTS = "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n"
FILES = [f"test_f{i}.py" for i in range(6)]


def _suite(pytester: pytest.Pytester, files: int = 6) -> None:
    """Six two-test files; four have a stored time and two are new."""
    pytester.makeconftest((ROOT / "conftest.py").read_text(encoding="utf-8"))
    pytester.makepyfile(**{f"test_f{i}": TWO_TESTS for i in range(files)})
    times = {f: float(10 - i) for i, f in enumerate(FILES[:4])}
    (pytester.path / "tests").mkdir()
    (pytester.path / "tests" / "durations.json").write_text(json.dumps(times), encoding="utf-8")


def _collected(pytester: pytest.Pytester, *args: str) -> list[str]:
    result = pytester.runpytest("--collect-only", "-q", *args)
    assert result.ret == pytest.ExitCode.OK, result.stdout.str()
    return [line for line in result.outlines if "::" in line]


@pytest.mark.parametrize("named", [False, True], ids=["walked", "named on the command line"])
def test_the_parts_cover_the_collection_exactly_once(pytester, named):
    _suite(pytester)
    files = FILES if named else []
    everything = _collected(pytester, *files)
    parts = [_collected(pytester, "--part", f"{i}/3", *files) for i in (1, 2, 3)]
    assert all(parts)
    assert len(everything) == 12
    assert sorted(test for part in parts for test in part) == sorted(everything)


def test_a_part_keeps_whole_files(pytester):
    _suite(pytester)
    part = _collected(pytester, "--part", "2/3")
    files = {test.split("::")[0] for test in part}
    assert sorted(part) == sorted(f"{f}::{t}" for f in files for t in ("test_a", "test_b"))


def test_a_part_does_not_import_another_parts_files(pytester):
    _suite(pytester)
    pytester.makepyfile(test_boom="raise RuntimeError('imported')\n")
    boom = part_of("test_boom.py", {}, 3)
    for index in {1, 2, 3} - {boom}:
        assert len(_collected(pytester, "--part", f"{index}/3")) > 0  # no collection error
    result = pytester.runpytest("--collect-only", "-q", "--part", f"{boom}/3")
    assert result.ret == pytest.ExitCode.INTERRUPTED  # its own part does import it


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
    durations.write_text(json.dumps({"test_f0.py": 99.0, "gone/test_old.py": 5.0}))
    result = pytester.runpytest("--store-durations", "test_f1.py")
    assert result.ret == pytest.ExitCode.OK
    stored = json.loads(durations.read_text(encoding="utf-8"))
    # a file that ran is measured, one that did not keeps its time, a deleted one is dropped
    assert sorted(stored) == ["test_f0.py", "test_f1.py"]
    assert stored["test_f0.py"] == 99.0
    assert stored["test_f1.py"] >= 0.0
    assert list(durations.parent.iterdir()) == [durations]  # no staged copy left behind
    assert b"\r" not in durations.read_bytes()  # the same bytes whichever system refreshed it
