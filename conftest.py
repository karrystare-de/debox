from __future__ import annotations

import argparse
import json
import os
import zlib
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from debox.core import catalog

# How long each test file took, for `--part`. Refresh it with --store-durations (see README).
DURATIONS = "tests/durations.json"


@pytest.fixture(autouse=True, scope="session")
def _no_fsync() -> Iterator[None]:
    """Catalogs in the test process skip fsync: no test needs a commit to survive a power
    cut, and the flushes were most of the suite's time. Child processes keep FULL."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(catalog, "SYNCHRONOUS", "OFF")
        yield


@pytest.fixture(autouse=True)
def _debox_env(tmp_path, monkeypatch):
    """Every test gets its own DEBOX_HOME and no inherited tenant or environment. `keyring`
    gets its fail backend, so a test that forgot to give the vault a store (debox.testing
    does) fails loud instead of reaching this machine's keychain."""
    monkeypatch.setenv("DEBOX_HOME", str(tmp_path / "debox_home"))
    monkeypatch.delenv("DEBOX_TENANT", raising=False)
    monkeypatch.delenv("DEBOX_ENVIRONMENT", raising=False)
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")


# The CI split: `--part I/N` runs only the whole test files of part I, so N runners share one
# run (.github/workflows/ci.yml). A file's part depends on its path alone (and the committed
# DURATIONS), never on what else a run collects, so every part, and every xdist worker in it,
# puts each file in the same one part.

_SPLIT = pytest.StashKey[tuple[int, int, dict[str, int]]]()


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("debox", "splitting the run over CI runners")
    group.addoption(
        "--part",
        type=_part,
        metavar="I/N",
        help="run only part I of N: whole test files dealt over N parts by their stored times "
        f"({DURATIONS}), for example --part 2/3",
    )
    group.addoption(
        "--store-durations",
        action="store_true",
        help=f"record how long each test file took in {DURATIONS}",
    )


def _part(value: str) -> tuple[int, int]:
    index, _, count = value.partition("/")
    if index.isdigit() and count.isdigit() and 1 <= int(index) <= int(count):
        return int(index), int(count)
    raise argparse.ArgumentTypeError(
        f"expected I/N with 1 <= I <= N, for example 2/3, not {value!r}"
    )


def read_durations(root: Path) -> dict[str, float]:
    path = root / DURATIONS
    if not path.is_file():
        return {}
    return {str(f): float(s) for f, s in json.loads(path.read_text(encoding="utf-8")).items()}


def deal(seconds: Mapping[str, float], count: int) -> dict[str, int]:
    """The part, 1 to `count`, of each file with a stored time, so the parts take about as
    long: the longest file first, each to the part with the least time so far."""
    parts: dict[str, int] = {}
    totals = [0.0] * count
    for f in sorted(seconds, key=lambda f: (-seconds[f], f)):
        lightest = totals.index(min(totals))
        parts[f] = lightest + 1
        totals[lightest] += seconds[f]
    return parts


def part_of(file: str, dealt: Mapping[str, int], count: int) -> int:
    """A file's part: dealt by its stored time or, for a file without one (a new file), picked
    by a hash of its path, which every part computes the same."""
    return dealt.get(file) or zlib.crc32(file.encode()) % count + 1


def _theirs(config: pytest.Config, file: str) -> bool:
    if _SPLIT not in config.stash:
        return False
    index, count, dealt = config.stash[_SPLIT]
    return part_of(file, dealt, count) != index


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Skips another part's test files before they are imported: a part then pays only for
    collecting its own."""
    if collection_path.suffix != ".py" or collection_path.name in {"__init__.py", "conftest.py"}:
        return None
    try:
        file = collection_path.relative_to(config.rootpath).as_posix()
    except ValueError:
        return None
    return True if _theirs(config, file) else None  # None: no opinion, collect as usual


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Drops another part's tests that got collected anyway: a file named on the command line
    is collected without asking pytest_ignore_collect."""
    mine: list[pytest.Item] = []
    others: list[pytest.Item] = []
    for item in items:
        (others if _theirs(config, item.nodeid.split("::", 1)[0]) else mine).append(item)
    if others:
        config.hook.pytest_deselected(items=others)
        items[:] = mine


def pytest_configure(config: pytest.Config) -> None:
    if (part := config.getoption("part")) is not None:
        index, count = part
        root = config.rootpath  # a deleted file's stored time must not weigh on its old part
        stored = {f: s for f, s in read_durations(root).items() if (root / f).is_file()}
        config.stash[_SPLIT] = (index, count, deal(stored, count))
    # Under xdist only the controller records: it receives every worker's reports.
    if config.getoption("store_durations") and not hasattr(config, "workerinput"):
        config.pluginmanager.register(_DurationRecorder(config.rootpath), "debox-durations")


class _DurationRecorder:
    """Sums each file's setup, call and teardown times and merges them into DURATIONS: a file
    that ran gets its new time, one that did not keeps its old one, a deleted file is dropped."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.seconds: dict[str, float] = {}

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        f = report.nodeid.split("::", 1)[0]
        self.seconds[f] = self.seconds.get(f, 0.0) + report.duration

    def pytest_sessionfinish(self) -> None:
        stored = {f: s for f, s in read_durations(self.root).items() if (self.root / f).is_file()}
        stored |= {f: round(s, 2) for f, s in self.seconds.items()}
        path = self.root / DURATIONS
        path.parent.mkdir(parents=True, exist_ok=True)
        stage = path.with_name(f"{path.name}.tmp")
        text = json.dumps(dict(sorted(stored.items())), indent=1) + "\n"
        stage.write_text(text, encoding="utf-8", newline="\n")  # LF on Windows too
        os.replace(stage, path)
