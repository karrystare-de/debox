"""What `files.pack` puts in its zip, and the zip itself (light: the standard library's zip).

`names` are entries of one folder (`dir`): files, folders (packed with everything in them) or
patterns. Each member keeps its path under `dir`. A link, or a Windows junction, is never
followed: it is left out and named in a LINK_SKIPPED warning, so nothing outside what was
named gets in; so is a file swapped for another (a link) between the walk and its read. A
lake inside a folder named is refused: its files are its tables' versions. Messages name the
scope's files, never what is in them.
"""

from __future__ import annotations

import errno
import fnmatch
import os
import stat
import time
import zipfile
import zlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.paths import same_name_key
from debox.dispatch.files import check_folder
from debox_files.archives import RATIO
from debox_files.reading import unreadable
from debox_files.sources import bracket_note, close_names, patterned
from debox_files.writing import disk_full

CHUNK = 2**20
NAMED = 10  # links a warning names, then how many more
FILE_HINT = "Check that the file can be read (open or copy it), then pack again."
CHANGED_HINT = "It changed while it was packed; pack again once nothing is writing to it."
# Opening a file to pack never follows a link swapped in after the walk, nor waits on a FIFO,
# where the OS can say so (POSIX); O_BINARY keeps Windows from translating line ends.
READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_NOFOLLOW", 0)
)
NOFOLLOW_REFUSED = {errno.ELOOP, errno.EMLINK}  # O_NOFOLLOW on a link: Linux and macOS, BSD


@dataclass(frozen=True)
class Packed:
    """A file to pack: where it is, its name in the zip (its path under `dir`), its size,
    and which file the walk saw there (`(st_dev, st_ino)` of its lstat; None when its path
    could not be stat'ed, as Windows' for a name ending in a space)."""

    path: Path
    name: str
    size: int
    key: tuple[int, int] | None


@dataclass
class Gathered:
    """What `names` take: the files to pack in order, the folders named (whose level the
    handler asks storage for), and the links and special files left out."""

    files: list[Packed] = field(default_factory=list)
    folders: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def _invalid(message: str, hint: str, code: str = "INVALID_PARAMS") -> DeboxError:
    return DeboxError(ErrorCategory.INVALID_INPUT, code, message, hint)


def join(folder: str, name: str) -> str:
    """`name` in `folder` (the scope's top folder is ''), as messages and storage name it."""
    return f"{folder}/{name}" if folder else name


# -- the params ----------------------------------------------------------------------------


def check_names(names: Sequence[str]) -> tuple[str, ...]:
    """`names`, each an entry of `dir`: a file, a folder or a pattern, never a path."""
    if not names:
        raise _invalid(
            "`names` names nothing to pack",
            "Name the files, folders or patterns in dir to pack, e.g. names=['a.csv', '2026'] "
            "(on the CLI: debox files pack SCOPE DIR a.csv 2026 --to-scope X).",
        )
    for name in names:
        if not name or name in (".", "..") or "/" in name or "\\" in name:
            raise _invalid(
                f"`names` holds {name!r}, which is not a name in dir",
                "Put the folder in dir and keep each name an entry of it, e.g. dir='in/2026', "
                "names=['a.csv'].",
            )
    return tuple(names)


def source_dir(raw: str) -> str:
    """`dir` as a folder inside the scope; `.` (and an empty one) is its top folder."""
    folder = raw.strip("/")
    if folder == ".":
        return ""
    check_folder(folder, "dir")
    return folder


def default_name(scope: str, folder: str) -> str:
    """`<dir's last folder>.zip`, or the scope's last segment's for its top folder."""
    return (folder or scope).rsplit("/", 1)[-1] + ".zip"


def check_zip(name: str) -> None:
    """files.pack makes zips only: `name` must end in .zip."""
    if not name.lower().endswith(".zip"):
        raise DeboxError(
            ErrorCategory.UNSUPPORTED,
            "ARCHIVE_FORMAT_UNSUPPORTED",
            f"files pack makes zip archives only, and {name!r} does not end in .zip",
            f"Name the archive with .zip, e.g. to_name='{name.split('.')[0] or 'files'}.zip' "
            "(files unpack reads zip and tar archives).",
        )


# -- the files -----------------------------------------------------------------------------


def gather(
    root: Path, names: Sequence[str], *, scope: str, folder: str, lakes: Mapping[str, str]
) -> Gathered:
    """The files `names` take in `root` (`dir`'s folder; `folder` names it in messages), in
    the order named, each folder's files in name order. An entry that has exactly a name
    given is that entry, even when the name holds a pattern's character (`report [1].csv`).
    `lakes` maps the real path of every lake that may lie below to its scope's name."""
    if not root.is_dir():
        raise _no_folder(root, scope, folder)
    entries = _entries(root, folder)
    by_name = {same_name_key(e.name): e for e in entries}
    walk = _Walk(scope, lakes)
    for name in names:
        one = by_name.get(same_name_key(name))
        if one is not None:
            matched = [one]
        elif patterned(name):
            matched = [e for e in entries if _listed(e.name) and fnmatch.fnmatch(e.name, name)]
        else:
            matched = []
        if not matched:
            raise _not_found(scope, join(folder, name), name, [e.name for e in entries])
        for entry in matched:
            walk.add(entry, folder)
    return walk.gathered


def _listed(name: str) -> bool:
    """Whether a pattern takes `name`: not a dotfile, nor a download not finished."""
    return not name.startswith(".") and not name.endswith(".part")


def _entries(path: Path, label: str) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(path) as found:
            return sorted(found, key=lambda e: e.name)
    except OSError as exc:
        raise unreadable("FILE_UNREADABLE", label or ".", exc, FILE_HINT) from None


class _Walk:
    """The files under the entries named, links and special files left out."""

    def __init__(self, scope: str, lakes: Mapping[str, str]) -> None:
        self.scope, self.lakes = scope, lakes
        self.gathered = Gathered()
        self.seen: set[str] = set()  # the members so far: one named twice is packed once

    def add(self, top: os.DirEntry[str], folder: str) -> None:
        """`top` (an entry of `dir`) and everything under it, depth first, each folder's
        entries in name order. Its own stack, so no tree is too deep for it."""
        got = self.gathered
        stack = [(top, top.name)]
        while stack:
            entry, name = stack.pop()
            label = join(folder, name)
            if entry.is_symlink() or entry.is_junction():
                self._skip(label)
            elif entry.is_dir(follow_symlinks=False):
                self._lake(entry, label)
                if entry is top and name not in got.folders:
                    got.folders.append(name)
                children = _entries(Path(entry.path), label)
                stack.extend((c, f"{name}/{c.name}") for c in reversed(children))
            elif entry.is_file(follow_symlinks=False):
                if name not in self.seen:
                    self.seen.add(name)
                    got.files.append(_packed(entry, name))
            else:  # a device, a FIFO or a socket: never read
                self._skip(label)

    def _skip(self, label: str) -> None:
        if label not in self.gathered.skipped:
            self.gathered.skipped.append(label)

    def _lake(self, entry: os.DirEntry[str], label: str) -> None:
        if not self.lakes:
            return
        lake = self.lakes.get(real(entry.path))
        if lake is not None:
            raise _invalid(
                f"{self.scope}:{label} is the lake {lake}: its files are the versions of its "
                "tables, deleted rows included until they are vacuumed",
                "Leave it out: name the files and folders beside it instead of the folder "
                "holding it. Read a table with debox dataset fetch-all ALIAS.TABLE.",
                "LAKE_FILES_REFUSED",
            )


def _packed(entry: os.DirEntry[str], name: str) -> Packed:
    """The file `entry`, as the walk saw it: lstat, since a DirEntry's stat has no st_ino
    on Windows. A path Windows can't stat (a name ending in a space or a dot) keeps no key:
    the name check refuses it before any read (and a read would fail anyway)."""
    size = entry.stat(follow_symlinks=False).st_size
    try:
        return Packed(Path(entry.path), name, size, _identity(os.lstat(entry.path)))
    except OSError:
        return Packed(Path(entry.path), name, size, None)


def _identity(st: os.stat_result) -> tuple[int, int]:
    return (st.st_dev, st.st_ino)


def real(path: str | Path) -> str:
    """`path` as the file system knows it (links followed, case as it compares it): a key
    for "is this the same folder"."""
    return os.path.normcase(os.path.realpath(path))


def without(files: list[Packed], target: Path) -> list[Packed]:
    """`files` less the archive being written, when it is one of them (the zip replacing
    it is never packed into itself)."""
    if not target.is_file():
        return files
    key = same_name_key(target.name)
    return [
        f
        for f in files
        if same_name_key(f.path.name) != key or not os.path.samefile(f.path, target)
    ]


def skipped(labels: Sequence[str]) -> Issue:
    """LINK_SKIPPED, naming the first links and special files left out."""
    named = ", ".join(labels[:NAMED])
    more = f" and {len(labels) - NAMED} more" if len(labels) > NAMED else ""
    count = f"{len(labels)} link{'s' if len(labels) > 1 else ''}"
    return Issue(
        "LINK_SKIPPED",
        f"skipped {count} (or special files): {named}{more}",
        "A link is never followed: copy the file or folder it points at into place to pack it.",
    )


def nothing_to_pack(scope: str, folder: str, names: Iterable[str]) -> DeboxError:
    shown = ", ".join(join(folder, n) for n in names)
    return DeboxError(
        ErrorCategory.NOT_FOUND,
        "FILE_NOT_FOUND",
        f"nothing to pack: {shown} in {scope} hold no file (links, special files and the "
        "archive itself are left out)",
        f"Name files, or folders that hold files. To list them: debox storage search --scope "
        f"{scope} --name '*'",
    )


def _no_folder(root: Path, scope: str, folder: str) -> DeboxError:
    if root.exists():
        parent, _, leaf = folder.rpartition("/")
        return _invalid(
            f"dir {folder!r} in {scope} is a file, not a folder",
            f"Give the folder first, then the names in it: debox files pack {scope} "
            f"{parent or '.'} {leaf} --to-scope X (. is the scope's top folder).",
            "NOT_A_FOLDER",
        )
    return DeboxError(
        ErrorCategory.NOT_FOUND,
        "FILE_NOT_FOUND",
        f"no folder {folder} in {scope}",
        f"To list its files and folders: debox storage search --scope {scope} --name '*'",
    )


def _not_found(scope: str, wanted: str, name: str, names: list[str]) -> DeboxError:
    near = close_names(name, names)
    return DeboxError(
        ErrorCategory.NOT_FOUND,
        "FILE_NOT_FOUND",
        f"no file or folder {wanted} in {scope}",
        (f"Did you mean {', '.join(f'`{n}`' for n in near)}? " if near else "")
        + bracket_note(name)
        + f"To list them: debox storage search --scope {scope} --name '*'",
    )


# -- the zip -------------------------------------------------------------------------------


def build(files: Sequence[Packed], path: Path, *, folder: str) -> list[Packed]:
    """Write `files` into a new zip at `path` (in the call's temp scope), deflated, or
    stored where deflate shrinks a file past unpack's ratio rule; the files left out, since
    each was swapped for another after the walk. A file that cannot be read is
    FILE_UNREADABLE with the readers' hints (`folder` is `dir`, to name it); the disk
    filling up is DISK_FULL."""
    swapped = []
    try:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for item in files:
                if not _add(archive, item, join(folder, item.name)):
                    swapped.append(item)
    except OSError as exc:  # the zip's own side: reading a file raises DeboxError
        if exc.errno == errno.ENOSPC:
            raise disk_full(path.name) from None
        raise
    return swapped


def _add(archive: zipfile.ZipFile, item: Packed, label: str) -> bool:
    """`item` added to `archive`: exactly the `size` bytes the walk measured (and held to
    unpack's rules), FILE_CHANGED when it holds more or fewer by then. False when what is
    open is not the regular file the walk saw (one the walk could not stat is stat'ed
    now). Its entry's time and mode come from the open file's own stat, never from its
    path."""
    # shortcut: Windows has no O_NOFOLLOW, so there the open follows a link swapped in
    # after the walk; the (st_dev, st_ino) check leaves it out before a byte is read. (A
    # FIFO can't be put in a folder there.)
    try:
        key = item.key or _identity(os.lstat(item.path))
        source = _open(item.path)
    except OSError as exc:
        if exc.errno in NOFOLLOW_REFUSED:
            return False  # a link swapped in after the walk
        raise unreadable("FILE_UNREADABLE", label, exc, FILE_HINT) from None
    with source:
        st = os.fstat(source.fileno())
        # a FIFO made where the file was deleted takes its inode on ext4: same identity
        if not stat.S_ISREG(st.st_mode) or _identity(st) != key:
            return False
        info = zipfile.ZipInfo(item.name, _stamp(st.st_mtime))
        info.external_attr = (st.st_mode & 0xFFFF) << 16
        info.file_size = item.size
        info.compress_type = _method(source, item.size, label)
        _rewind(source, label)
        with archive.open(info, "w", force_zip64=item.size > zipfile.ZIP64_LIMIT) as out:
            _copy(source, out, item.size, label)
    return True


def _open(path: Path) -> IO[bytes]:
    """`path` opened to read with READ_FLAGS: a FIFO opens without waiting, a link not at
    all (POSIX)."""
    fd = os.open(path, READ_FLAGS)
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _copy(source: IO[bytes], out: IO[bytes], size: int, label: str) -> None:
    """Exactly `size` bytes of `source` into `out`: FILE_CHANGED when it ends sooner or holds
    more, since a zip of other bytes than those measured may break unpack's rules."""
    left = size
    while left:
        chunk = _read(source, label, min(CHUNK, left))
        if not chunk:
            raise _changed(label, size)
        out.write(chunk)
        left -= len(chunk)
    if _read(source, label, 1):
        raise _changed(label, size)


def _changed(label: str, size: int) -> DeboxError:
    return DeboxError(
        ErrorCategory.CONFLICT,
        "FILE_CHANGED",
        f"{label} changed while it was packed: it held {size:,} bytes when it was measured",
        CHANGED_HINT,
    )


def _stamp(mtime: float) -> tuple[int, ...]:
    """A zip entry's date and time, from 1980 to 2107 (all a zip holds), as
    ZipInfo.from_file(strict_timestamps=False) makes it."""
    when = time.localtime(mtime)[:6]
    if when[0] < 1980:
        return (1980, 1, 1, 0, 0, 0)
    if when[0] > 2107:
        return (2107, 12, 31, 23, 59, 59)
    return tuple(when)


def _method(source: IO[bytes], size: int, label: str) -> int:
    """ZIP_STORED for a file deflate shrinks by more than RATIO, whatever its size (unpack
    calls such a member, or a zip of them, a bomb), else ZIP_DEFLATED. Measured by deflating
    it as zipfile does, and stopped once the file can no longer pass RATIO: a file that
    compresses as data does is read a few per cent of the way, one that passes RATIO whole."""
    squeeze = zlib.compressobj(zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, -15)
    packed = read = 0
    while read < size and (chunk := _read(source, label, min(CHUNK, size - read))):
        read += len(chunk)
        packed += len(squeeze.compress(chunk))
        if packed * RATIO >= size:
            return zipfile.ZIP_DEFLATED
    packed += len(squeeze.flush())
    return zipfile.ZIP_STORED if read > RATIO * packed else zipfile.ZIP_DEFLATED


def _rewind(source: IO[bytes], label: str) -> None:
    try:
        source.seek(0)
    except OSError as exc:
        raise unreadable("FILE_UNREADABLE", label, exc, FILE_HINT) from None


def _read(source: IO[bytes], label: str, size: int = CHUNK) -> bytes:
    try:
        return source.read(size)
    except OSError as exc:
        raise unreadable("FILE_UNREADABLE", label, exc, FILE_HINT) from None
