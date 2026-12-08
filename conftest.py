from __future__ import annotations

import argparse
import json
import os
import statistics
from collections.abc import Iterable, Iterator, Mapping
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


# The CI split: `--part I/N` keeps the tests of the whole files dealt to part I, so N runners
# share one run (.github/workflows/ci.yml). Every part, and every xdist worker in it, collects
# the same files and deals them the same way, so each file runs in exactly one part.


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


def deal(files: Iterable[str], seconds: Mapping[str, float], count: int) -> list[list[str]]:
    """Whole test files dealt over `count` parts that take about as long: the longest file
    first, each to the part with the least time so far. A file without a stored time counts as
    the mean of the stored ones, so a new file lands in one part like any other."""
    default = statistics.fmean(seconds.values()) if seconds else 1.0
    weight = {f: seconds.get(f, default) for f in set(files)}
    parts: list[list[str]] = [[] for _ in range(count)]
    totals = [0.0] * count
    for f in sorted(weight, key=lambda f: (-weight[f], f)):
        lightest = totals.index(min(totals))
        parts[lightest].append(f)
        totals[lightest] += weight[f]
    return [sorted(part) for part in parts]


def _file(item: pytest.Item) -> str:
    return item.nodeid.split("::", 1)[0]


@pytest.hookimpl(trylast=True)  # after -m and -k, so only the tests that will run are dealt
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    part = config.getoption("part")
    if part is None:
        return
    index, count = part
    mine = set(deal({_file(i) for i in items}, read_durations(config.rootpath), count)[index - 1])
    others = [i for i in items if _file(i) not in mine]
    if others:
        config.hook.pytest_deselected(items=others)
        items[:] = [i for i in items if _file(i) in mine]


def pytest_configure(config: pytest.Config) -> None:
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
        stage.write_text(
            json.dumps(dict(sorted(stored.items())), indent=1) + "\n", encoding="utf-8"
        )
        os.replace(stage, path)
