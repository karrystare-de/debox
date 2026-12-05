"""Build a tool's zip for a mode and target.

* ``slim``: the tool's three files.
* ``box``: plus the uv binary for the target and run wrappers (Task 6).
* ``package``: plus a standalone Python and the dependency wheels, offline (Task 6).

Everything is validated before anything is written, and the zip is written to a temporary
file and moved into place, so a failed build never leaves a half-written zip behind.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from debox_kit import __version__
from debox_kit.catalog import Tool, env_entries, is_placeholder
from debox_kit.errors import InvalidInput

if TYPE_CHECKING:
    from debox_kit.runtimes import RuntimeProvider

Mode = Literal["slim", "box", "package"]
Target = Literal["linux", "windows"]
MODES: tuple[str, ...] = ("slim", "box", "package")
TARGETS: tuple[str, ...] = ("linux", "windows")

FILE_MODE = 0o644
EXEC_MODE = 0o755


@dataclass(frozen=True)
class BuildResult:
    path: Path
    tool: str
    mode: Mode
    target: Target | None
    files: int
    bytes: int
    commit: str | None
    dirty: bool
    warnings: tuple[str, ...]
    run_command: str

    def to_dict(self) -> dict:
        data = asdict(self)
        data["path"] = str(self.path)
        data["warnings"] = list(self.warnings)
        return data


def default_target() -> Target | None:
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform in ("win32", "cygwin"):
        return "windows"
    return None


def zip_name(tool: str, mode: Mode, target: Target | None) -> str:
    return f"{tool}-slim.zip" if mode == "slim" else f"{tool}-{mode}-{target}.zip"


def run_command(tool: Tool, mode: Mode, target: Target | None) -> str:
    if mode == "slim":
        return f"uv run {tool.script}"
    return "run.cmd" if target == "windows" else "./run.sh"


def git_state(path: Path) -> tuple[str | None, bool]:
    """The commit checked out around ``path`` and whether ``path`` has uncommitted changes."""
    git = shutil.which("git")
    if git is None:
        return None, False
    try:
        head = subprocess.run(
            [git, "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
        status = subprocess.run(
            [git, "-C", str(path), "status", "--porcelain", "--", "."],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None, False
    return head or None, bool(status)


class _ZipWriter:
    """Adds files under one top folder and counts them."""

    def __init__(self, archive: zipfile.ZipFile, root: str) -> None:
        self.archive = archive
        self.root = root
        self.files = 0

    def add_bytes(self, rel: str, data: bytes, *, executable: bool = False) -> None:
        info = zipfile.ZipInfo(f"{self.root}/{rel}", date_time=(1980, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = ((EXEC_MODE if executable else FILE_MODE) | 0o100000) << 16
        self.archive.writestr(info, data)
        self.files += 1

    def add_file(self, rel: str, source: Path, *, executable: bool = False) -> None:
        self.add_bytes(rel, source.read_bytes(), executable=executable)

    def add_tree(self, rel: str, source: Path) -> None:
        """Add a directory, storing symlinks as the files they point to."""
        for path in sorted(source.rglob("*")):
            if path.is_dir():
                continue
            mode = path.stat().st_mode  # follows symlinks
            self.add_file(
                f"{rel}/{path.relative_to(source).as_posix()}",
                path,
                executable=bool(mode & 0o111),
            )


def _validate(
    tool: Tool, mode: str, target: str | None, with_client: bool
) -> tuple[Mode, Target | None]:
    if mode not in MODES:
        raise InvalidInput("BAD_MODE", f"mode must be one of {', '.join(MODES)}")
    if target is not None and target not in TARGETS:
        raise InvalidInput("BAD_TARGET", f"target must be one of {', '.join(TARGETS)}")
    if with_client and (mode != "package" or tool.client != "oracle-instantclient"):
        raise InvalidInput(
            "CLIENT_NOT_ALLOWED",
            "--with-client works only with --mode package and a tool that declares a client",
        )
    if mode == "slim":
        return "slim", None
    resolved = target or default_target()
    if resolved is None:
        raise InvalidInput(
            "TARGET_REQUIRED", f"{mode} bundles need --target linux or --target windows here"
        )
    return mode, resolved  # type: ignore[return-value]


def _check_placeholders(tool: Tool) -> None:
    filled = [e.key for e in env_entries(tool) if not is_placeholder(e.value)]
    if filled:
        raise InvalidInput(
            "ENV_NOT_PLACEHOLDER",
            f"{tool.name}/.env has real values for {', '.join(filled)}; only empty values or "
            "<placeholders> may ship. Test in an unzipped copy, not in the source folder.",
        )


def build(
    tool: Tool,
    *,
    mode: Mode = "slim",
    target: Target | None = None,
    out_dir: Path = Path("dist"),
    force: bool = False,
    with_client: bool = False,
    runtimes: RuntimeProvider | None = None,
    progress: Callable[[str], None] | None = None,
) -> BuildResult:
    mode, target = _validate(tool, mode, target, with_client)
    _check_placeholders(tool)
    out_dir = Path(out_dir)
    if not out_dir.is_absolute():
        out_dir = Path.cwd() / out_dir
    path = out_dir / zip_name(tool.name, mode, target)
    if path.exists() and not force:
        raise InvalidInput("EXISTS", f"{path} already exists; use --force to replace it")
    if mode != "slim":
        raise InvalidInput("UNSUPPORTED_MODE", f"{mode} bundles are not available yet")

    commit, dirty = git_state(tool.path)
    warnings: list[str] = []
    if dirty:
        warnings.append(f"{tool.name} has uncommitted changes; the zip contains them")

    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with zipfile.ZipFile(tmp, "w") as archive:
            writer = _ZipWriter(archive, tool.name)
            for name in (".env", tool.script, "pyproject.toml"):
                writer.add_file(name, tool.path / name)
            archive.comment = (
                f"kit:{tool.name} mode={mode} target={target or '-'} commit={commit or '-'} "
                f"dirty={str(dirty).lower()} kit={__version__}"
            ).encode()
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return BuildResult(
        path=path,
        tool=tool.name,
        mode=mode,
        target=target,
        files=writer.files,
        bytes=path.stat().st_size,
        commit=commit,
        dirty=dirty,
        warnings=tuple(warnings),
        run_command=run_command(tool, mode, target),
    )
