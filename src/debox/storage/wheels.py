"""The package store (`runtimes/store/`): `Fetch`, the one place that downloads packages for
runtimes, its requirement files with hashes, and `store.toml`, which records every wheel and
the runtimes that use it (the runtimes spec, "Environment operations").

A fetch takes the exact versions from the checkout's `uv.lock` (`uv export --frozen`),
resolves them and any plain package for this system (`uv pip compile --generate-hashes`), adds
what building debox's packages as editables needs, and downloads only what the store lacks.
The download is ported from the toolkit's wheel fetch (`debox_kit/runtimes.py`: `wheels`,
`_download_all`, `_one_wheel`, `_download_verified`, `_requirement_blocks`), without
importing it: pip downloads every wheel at once, else one by one, and a requirement with no
wheel is built, which is kept only when the result is pure Python. Nothing reaches the store
before every wheel matched its hash: the lock's hash for a pinned version."""

from __future__ import annotations

import os
import re
import shutil
import tomllib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from debox.core import locks
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.shell import quoted
from debox.storage import uv as uvmod
from debox.storage.configs import toml_str
from debox.storage.fsutil import remove_tree, replace_file
from debox.storage.scopes import sha256_of
from debox.storage.uv import Uv, UvResult

STORE_TOML = "store.toml"
STORE_LOCK = ".store.lock"
STORE_WAIT = 300.0  # seconds a fetch waits while another one fills the same store
# What an editable build asks for on top of `[build-system] requires` (PEP 660's
# get_requires_for_build_editable). Only the backend can tell, and an offline install can't
# fetch what it learns that way, so it is named here for the backends debox's packages use.
EDITABLE_REQUIRES = {"hatchling": ("editables~=0.3",)}
# `{name}-{version}(-{build})?-{python}-{abi}-{platform}.whl`: one file name, never a path
# (no separator, no drive or stream colon), so `folder / name` stays in the folder
WHEEL = re.compile(
    r"^(?P<name>[A-Za-z0-9_.]+)-(?P<version>[A-Za-z0-9_.!+]+)(?:-\d[A-Za-z0-9_.]*)?"
    r"-[A-Za-z0-9_.]+-[A-Za-z0-9_.]+-[A-Za-z0-9_.]+\.whl$"
)
PIN = re.compile(r"(?<![<>!~=])==\s*([^\s;,]+)")
HASH = re.compile(r"--hash=sha256:([0-9a-fA-F]{64})")

PipRun = Callable[[list[str]], UvResult]  # runs `pip <args>` (through `uv tool run`)


def normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


@dataclass(frozen=True)
class Requirement:
    """One line of a requirements file: `spec` is the line without its hashes."""

    name: str  # normalized project name
    spec: str
    version: str | None  # the exact pin (`==`), if any
    hashes: tuple[str, ...] = ()  # sha256 hex digests

    @property
    def key(self) -> tuple[str, str | None]:
        return self.name, self.version


def read_requirements(path: Path) -> list[Requirement]:
    """The requirements of a `uv export` or `uv pip compile` output, each with its hashes
    (continuation lines joined, comments and options dropped)."""
    blocks: list[list[str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        line = line.rstrip("\\").strip()
        if line.startswith("--hash") and blocks:
            blocks[-1].append(line)
        elif not line.startswith("-"):
            blocks.append([line])
    return [_requirement(" ".join(b)) for b in blocks]


def _requirement(text: str) -> Requirement:
    hashes = tuple(h.lower() for h in HASH.findall(text))
    spec = re.sub(r"\s*--hash=\S+", "", text).strip()
    name = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", spec)
    pin = PIN.search(spec.split(";", 1)[0])
    version = pin[1].lower() if pin else None
    return Requirement(normal(name[0] if name else spec), spec, version, hashes)


def merge_pin(a: Requirement, b: Requirement) -> Requirement:
    """One pin from two exports that pin the same version (debox and a plugin): it applies
    where either applies, with the hashes of both. No marker on one side: none at all."""
    base, _, mark_a = (s.strip() for s in a.spec.partition(";"))
    mark_b = b.spec.partition(";")[2].strip()
    if not mark_a or not mark_b:
        spec = base
    elif mark_a == mark_b:
        spec = a.spec
    else:
        spec = f"{base} ; ({mark_a}) or ({mark_b})"
    return replace(a, spec=spec, hashes=tuple(sorted({*a.hashes, *b.hashes})))


def requirements_text(reqs: Iterable[Requirement], *, hashes: bool = True) -> str:
    lines = [
        " \\\n    ".join([r.spec, *(f"--hash=sha256:{h}" for h in r.hashes if hashes)])
        for r in reqs
    ]
    return "\n".join(lines) + "\n"


def wheel_key(filename: str) -> tuple[str, str] | None:
    """(normalized name, version) of a wheel file name, or None for anything else."""
    m = WHEEL.fullmatch(filename)
    return (normal(m["name"]), m["version"].lower()) if m else None


# -- store.toml -----------------------------------------------------------------------------


@dataclass(frozen=True)
class StoreWheel:
    """A wheel in the store: its hash and size when it was checked, whether it belongs to
    the build backend, the runtimes that use it (a runtime scope name each), and when a fetch
    last needed it (UTC, ISO 8601; None in a store.toml from before it was recorded), from
    which `runtimes gc` counts the age of a wheel no runtime uses."""

    sha256: str
    size: int
    build: bool = False
    users: tuple[str, ...] = ()
    fetched_at: str | None = None


def read_store(path: Path) -> dict[str, StoreWheel]:
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        return {
            name: StoreWheel(
                str(w["sha256"]),
                int(w["size"]),
                bool(w.get("build", False)),
                tuple(str(u) for u in w.get("users", [])),
                _fetched_at(w.get("fetched_at")),
            )
            for name, w in data.get("wheels", {}).items()
            if WHEEL.fullmatch(name)
        }
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError, KeyError, TypeError, ValueError):
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "BAD_STORE_TOML",
            f"{path} can't be read",
            "store.toml is written by debox: delete it, then run debox runtimes fetch "
            "FEATURES for each runtime's features (the wheels stay; they are checked again).",
        ) from None


def _fetched_at(value: Any) -> str | None:
    """A recorded fetch time, checked: one that is no ISO 8601 text makes the file broken."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(value)
    datetime.fromisoformat(value)  # ValueError: not a time
    return value


def fetch_time() -> str:
    """Now, as store.toml records a fetch."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def store_text(wheels: Mapping[str, StoreWheel]) -> str:
    lines = [
        "# Written by debox: the package store's wheels, each checked against its hash, the",
        "# runtimes that use it, and when a fetch last needed it (runtimes gc removes a wheel",
        "# no runtime uses once that is keep_unused_days ago).",
    ]
    for name in sorted(wheels):
        w = wheels[name]
        lines += ["", f"[wheels.{toml_str(name)}]", f"sha256 = {toml_str(w.sha256)}"]
        lines += [f"size = {w.size}", *(["build = true"] if w.build else [])]
        lines.append("users = [" + ", ".join(toml_str(u) for u in sorted(set(w.users))) + "]")
        if w.fetched_at is not None:
            lines.append(f"fetched_at = {toml_str(w.fetched_at)}")
    return "\n".join(lines) + "\n"


def _lock_packages(lock: Path) -> list[dict[str, Any]] | None:
    """The `[[package]]` tables of a uv.lock, or None when it can't be read or has another
    shape: a package, a source or a wheel that is no table, or wheels that are no list."""
    try:
        data = tomllib.loads(lock.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None
    packages = data.get("package", [])
    if not isinstance(packages, list) or not all(isinstance(p, dict) for p in packages):
        return None
    for pkg in packages:
        found = pkg.get("wheels", [])
        if not isinstance(pkg.get("source", {}), dict) or not isinstance(found, list):
            return None
        if not all(isinstance(w, dict) for w in found):
            return None
    return packages


def lock_wheels(lock: Path) -> set[str] | None:
    """The wheel file names a runtime's uv.lock installs, or None when it can't be read."""
    packages = _lock_packages(lock)
    if packages is None:
        return None
    names: set[str] = set()
    for pkg in packages:
        for w in pkg.get("wheels", []):
            ref = w.get("path") or w.get("url") or w.get("filename")
            if isinstance(ref, str) and ref:
                names.add(re.split(r"[?#]", ref)[0].replace("\\", "/").rsplit("/", 1)[-1])
    return names


def lock_versions(lock: Path) -> dict[str, str] | None:
    """{package: version} a runtime's uv.lock installs, without the runtime's own project
    (a virtual source), or None when it can't be read."""
    packages = _lock_packages(lock)
    if packages is None:
        return None
    versions: dict[str, str] = {}
    for pkg in packages:
        name, version = pkg.get("name"), pkg.get("version")
        if "virtual" in pkg.get("source", {}):
            continue
        if isinstance(name, str) and isinstance(version, str):
            versions[normal(name)] = version
    return dict(sorted(versions.items()))


def match_store(
    req: Requirement, records: Mapping[str, StoreWheel], folder: Path
) -> tuple[str, StoreWheel] | None:
    """The store's wheel for `req`: a recorded one whose file is still there and whose
    recorded hash is one `req` allows, else a file nobody recorded (a fetch stopped before
    it wrote store.toml) whose hash matches."""
    for name, w in records.items():
        allowed = not req.hashes or w.sha256.lower() in req.hashes
        if wheel_key(name) == req.key and allowed and _same_size(folder / name, w.size):
            return name, w
    for path in sorted(folder.glob("*.whl")) if folder.is_dir() else []:
        if path.name not in records and wheel_key(path.name) == req.key:
            digest = sha256_of(path)
            if digest in req.hashes:
                return path.name, StoreWheel(digest, path.stat().st_size)
    return None


def _same_size(path: Path, size: int) -> bool:
    try:
        return path.is_file() and path.stat().st_size == size
    except OSError:
        return False


# -- downloading ----------------------------------------------------------------------------


def download_all(
    pip: PipRun,
    missing: Sequence[Requirement],
    dest: Path,
    scratch: Path,
    fail: Callable[[UvResult], DeboxError],
) -> set[str]:
    """A wheel for each requirement in `dest`: all at once, else one by one. Returns the
    names of wheels built here from a source release (they have no published hash; pip
    checked the hash of the source it built them from). `fail` maps pip's failure."""
    every = scratch / "missing.txt"
    every.write_text(requirements_text(missing), encoding="utf-8")
    if pip(_download_args(["-r", str(every)], dest)).code == 0:
        return set()
    built: set[str] = set()
    one = scratch / "one.txt"
    for req in missing:
        one.write_text(requirements_text([req]), encoding="utf-8")
        got = pip(_download_args(["-r", str(one)], dest))
        if got.code != 0:
            built |= _build_one(pip, req, one, dest, scratch, lambda got=got: fail(got))
    return built


def _download_args(what: list[str], dest: Path) -> list[str]:
    return [
        "download",
        *what,
        "--no-deps",
        "--only-binary=:all:",
        "--disable-pip-version-check",
        "--no-cache-dir",  # pip's cache is per user: no tenant fetches from another's
        "--quiet",
        "-d",
        str(dest),
    ]


def _build_one(
    pip: PipRun,
    req: Requirement,
    one: Path,
    dest: Path,
    scratch: Path,
    unavailable: Callable[[], DeboxError],
) -> set[str]:
    """Build `req` from its source release; only pure-Python wheels are kept."""
    out = scratch / "built"
    remove_tree(out)
    made = pip(["wheel", "--no-deps", "--disable-pip-version-check", "--no-cache-dir", "--quiet"]
               + ["-w", str(out), "-r", str(one)])  # fmt: skip
    wheels = sorted(out.glob("*.whl")) if out.is_dir() else []
    if made.code != 0 or not wheels:
        raise unavailable()
    if not all(_pure(w.name) for w in wheels):
        raise DeboxError(
            ErrorCategory.EXTERNAL,
            "PACKAGES_UNAVAILABLE",
            f"{req.spec} has no wheel for this system, and it is not pure Python",
            "Pick a version that publishes a wheel for this system (debox runtimes install "
            f"NAME --package {quoted('NAME==VERSION')}), or leave the package out.",
        )
    dest.mkdir(parents=True, exist_ok=True)
    for w in wheels:
        shutil.copy2(w, dest / w.name)
    return {w.name for w in wheels}


def _pure(name: str) -> bool:
    return name.endswith(("-py3-none-any.whl", "-py2.py3-none-any.whl"))


@dataclass(frozen=True)
class Checked:
    """A downloaded wheel that matched its requirement's hash (or was built here)."""

    requirement: Requirement
    sha256: str
    size: int


def verify(
    dest: Path, missing: Sequence[Requirement], built: set[str], features: Sequence[str]
) -> tuple[dict[str, Checked], list[Requirement]]:
    """Each wheel in `dest` checked against its requirement's hashes: (file name -> what
    matched, the requirements nothing matched). One mismatch refuses them all
    (HASH_MISMATCH); the caller then removes `dest`, so nothing unchecked stays."""
    by_key = {r.key: r for r in missing}
    checked: dict[str, Checked] = {}
    for path in sorted(dest.glob("*.whl")):
        req = by_key.get(wheel_key(path.name) or ("", None))
        if req is None:  # pip fetched something nobody asked for: it stays behind
            continue
        digest = sha256_of(path)
        if path.name not in built and digest not in req.hashes:
            raise DeboxError(
                ErrorCategory.EXTERNAL,
                "HASH_MISMATCH",
                f"{path.name} does not match the hash of {req.spec}; no wheel was kept",
                "A proxy or package mirror changed the download, or the index serves "
                "another file than the lock names. Check HTTPS_PROXY / UV_INDEX_URL, then "
                f"run: debox runtimes fetch {' '.join(features) or 'FEATURES'}",
            )
        checked[path.name] = Checked(req, digest, path.stat().st_size)
    got = {c.requirement.key for c in checked.values()}
    return checked, [r for r in missing if r.key not in got]


def move_in(checked: Iterable[str], dest: Path, folder: Path) -> None:
    """Move checked wheels from `dest` into the store's folder. A file of the same name
    there is replaced: it did not match its record or its hash, else it would not have been
    missing (the caller holds the store's lock, so no other fetch writes meanwhile)."""
    for name in sorted(checked):
        os.replace(dest / name, folder / name)


# -- a fetch --------------------------------------------------------------------------------


@contextmanager
def store_lock(store: Path) -> Iterator[None]:
    """The package store's lock: one fetch or store.toml update at a time."""
    fh = locks.wait_for(lambda: locks.try_lock(store / STORE_LOCK), wait_s=STORE_WAIT, every_s=0.5)
    if fh is None:
        raise DeboxError(
            ErrorCategory.RESOURCE,
            "STORE_BUSY",
            "another debox process is filling the package store",
            "Wait for it to finish, then run the command again.",
        )
    try:
        yield
    finally:
        locks.unlock(fh)


@dataclass(frozen=True)
class Dist:
    """A distribution installed from the checkout: its name, the extras installed (its
    lock's `--extra`s) and its folder (which holds its pyproject.toml)."""

    name: str
    extras: tuple[str, ...]
    path: Path


Key = tuple[str, str | None]


class Fetch:
    """One fetch into `store`, run under the store's lock in its own staging folder
    (`scratch`, which the caller removes). `features` and `packages` name the request in
    errors; `dists` are debox and the features' plugins."""

    def __init__(
        self,
        uv: Uv,
        ck: Path,
        store: Path,
        dists: Sequence[Dist],
        features: Sequence[str],
        packages: Sequence[str],
        scratch: Path,
    ) -> None:
        self.uv, self.ck, self.store, self.dists = uv, ck, store, dists
        self.features, self.packages, self.scratch = list(features), list(packages), scratch

    def fail(self, res: UvResult, what: str, env: Mapping[str, str] | None = None) -> DeboxError:
        return uvmod.failure(
            res, what=what, features=self.features, packages=self.packages, env=env or self.uv.env
        )

    def run(self, runtime: str | None, *, refresh: bool = False) -> dict[str, Any]:
        """Fetch what's missing; store.toml then lists every wheel needed, with `runtime`
        (if given) among its users. Resolution asks the store first; `refresh` asks the
        index first, for newer releases of packages without an exact version."""
        pins = self.export()
        locked = {p.key: p for p in pins}
        lines = [p.spec for p in pins] + self.packages
        needed: dict[Key, tuple[Requirement, bool]] = {}  # -> (requirement, build backend)
        for r in self.compile("runtime", lines, online_first=refresh):
            needed[r.key] = (_allowed(r, locked), False)
        for r in self.compile("build", self.build_requires(), online_first=False):
            needed[r.key] = (_allowed(r, locked), True)
        records = read_store(self.store / STORE_TOML)
        found: dict[str, StoreWheel] = {}
        builds: set[str] = set()  # the build backend's wheels this fetch needed
        missing: list[Requirement] = []
        for req, build in needed.values():
            hit = match_store(req, records, self.store / "wheels")
            if hit is None:
                missing.append(req)
                continue
            found[hit[0]] = replace(hit[1], build=hit[1].build or build)
            if build:
                builds.add(hit[0])
        present = len(found)
        downloaded = self.download(missing, needed, found) if missing else []
        builds.update(n for n in downloaded if found[n].build)
        updated = dict(records)
        now = fetch_time()  # every wheel this fetch needed, present or downloaded
        for name, w in found.items():
            users = set(records[name].users if name in records else w.users)
            if runtime is not None:
                users.add(runtime)
            updated[name] = replace(w, users=tuple(sorted(users)), fetched_at=now)
        if updated != records:
            replace_file(self.store / STORE_TOML, store_text(updated).encode("utf-8"))
        return {
            "features": self.features,
            "packages": self.packages,
            "wheels": len(found),
            "present": present,
            "downloaded": downloaded,
            "fetched": len(downloaded),
            "build_wheels": sorted(builds),
            "pins": sorted({p.spec for p in pins}),
        }

    def export(self) -> list[Requirement]:
        """The lock's exact versions, with hashes, for every dist (debox without extras)."""
        pins: dict[Key, Requirement] = {}
        for dist in self.dists:
            out = self.scratch / f"export-{dist.name}.txt"
            args = ["export", "--frozen", "--offline", "--quiet", "--no-dev"]
            args += ["--no-emit-workspace", "--no-header", "--project", str(self.ck)]
            args += ["--package", dist.name, *(a for x in dist.extras for a in ("--extra", x))]
            res = self.uv.run([*args, "-o", str(out)], self.ck)
            if res.code != 0:
                raise self.fail(res, "export")
            for r in read_requirements(out):
                had = pins.get(r.key)
                pins[r.key] = r if had is None else merge_pin(had, r)
        return list(pins.values())

    def compile(self, label: str, lines: Sequence[str], *, online_first: bool) -> list[Requirement]:
        """The requirements resolved for this system, with hashes: from the store first (no
        network when it holds them), or from the index first when asked for newer releases.
        Only a conflict stops the other attempt."""
        if not lines:
            return []
        src, out = self.scratch / f"{label}.in", self.scratch / f"{label}.txt"
        src.write_text("\n".join(lines) + "\n", encoding="utf-8")
        base = ["pip", "compile", str(src), "--quiet", "--generate-hashes", "--no-header"]
        base += ["--no-annotate", *self.uv.python, "-o", str(out)]
        online: DeboxError | None = None
        failed: DeboxError | None = None
        for offline in (False, True) if online_first else (True, False):
            res = self.uv.run(base + (self.uv.offline if offline else []), self.scratch)
            if res.code == 0:
                return read_requirements(out)
            failed = self.fail(res, "pip compile")
            if failed.code != "PACKAGES_UNAVAILABLE":
                raise failed
            online = online if offline else failed
        raise online or failed  # the index's reason says more than the store's

    def build_requires(self) -> list[str]:
        """What building the dists as editables needs (hatchling, editables): an offline
        editable install builds them with these wheels."""
        found: set[str] = set()
        for dist in self.dists:
            data = tomllib.loads((dist.path / "pyproject.toml").read_text(encoding="utf-8"))
            for spec in data.get("build-system", {}).get("requires", []):
                name = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", spec)
                extra = EDITABLE_REQUIRES.get(normal(name[0])) if name else None
                found.update([spec, *(extra or ())])
        return sorted(found)

    def download(
        self,
        missing: Sequence[Requirement],
        needed: Mapping[Key, tuple[Requirement, bool]],
        found: dict[str, StoreWheel],
    ) -> list[str]:
        """Download, check every hash, then move the wheels in: one mismatch keeps none."""
        dest = self.scratch / "downloads"
        env = self.uv.pip_env()

        def pip(args: list[str]) -> UvResult:
            return self.uv.run(["tool", "run", *self.uv.python, "pip", *args], self.scratch, env)

        built = download_all(
            pip, missing, dest, self.scratch, lambda res: self.fail(res, "pip download", env)
        )
        checked, left = verify(dest, missing, built, self.features)
        if left:
            raise DeboxError(
                ErrorCategory.EXTERNAL,
                "PACKAGES_UNAVAILABLE",
                f"no wheel arrived for {', '.join(r.spec for r in left)}",
                uvmod.FETCH_HINT.format(features=" ".join(self.features) or "FEATURES"),
            )
        move_in(checked, dest, self.store / "wheels")
        for name, c in checked.items():
            found[name] = StoreWheel(c.sha256, c.size, needed[c.requirement.key][1])
        return sorted(checked)


def _allowed(r: Requirement, locked: Mapping[Key, Requirement]) -> Requirement:
    """`r` with the hashes its wheel must match: the lock's for a pinned version."""
    pin = locked.get(r.key)
    return replace(r, hashes=pin.hashes) if pin is not None and pin.hashes else r
