"""Zip and tar archives files.unpack reads (light: the standard library and debox's own
checks).

The ratio rule a zip's member, a workbook's part and a tar are held to: a small file can
declare members that unpack to gigabytes, so anything over `SMALL` that unpacks to more than
`RATIO` times its packed size is refused before it is read. Each caller keeps its own code
(`WORKBOOK_UNSAFE` for a workbook, `ARCHIVE_BOMB` for an archive).

An archive comes from outside debox, so `Archive.members` checks every member before anything
is written, and refuses, never repairs, on the first problem:

- formats `.zip` and `TARS` (NOT_AN_ARCHIVE); a file
  that is not the archive its name says, or is cut short, ARCHIVE_CORRUPT, as is a tar whose
  last member is not followed by its end (a block of zeros); an encrypted zip
  member ARCHIVE_ENCRYPTED, and one compressed in a way zipfile does not read
  ARCHIVE_FORMAT_UNSUPPORTED;
- at most `MAX_MEMBERS` members, folders counted (ARCHIVE_TOO_MANY_MEMBERS); a link, a device
  or a FIFO ARCHIVE_UNSAFE_MEMBER, as are two members that are one file where case does not
  matter (or an accent's form: NFC), and a file that another member needs as a folder;
- a path that is absolute, names a drive, holds `..`, a backslash or an empty name
  ARCHIVE_UNSAFE_PATH (a `.` folder is dropped: `tar -czf x.tgz .` lists `./a.csv`); a
  folder or file name Windows refuses (`check_folder`, `safe_name`) ARCHIVE_UNSAFE_NAME; a
  tar's members pass `tarfile.data_filter` too;
- declared sizes: a zip member past the ratio rule, or an archive whose declared total is
  past it against the archive's own size, ARCHIVE_BOMB; a declared total past
  `FilesConfig.max_unpack_bytes` ARCHIVE_TOO_LARGE. A tar is listed a header at a time, so
  its listing stops as soon as a limit is passed.

`Archive.extract` then copies each member into the call's temp scope, counting its bytes: a
member that holds more or less than its header declares is ARCHIVE_SIZE_MISMATCH, so a lying
header stops at its declared size. Messages name the archive and members from its own
listing (quoted, so no control character reaches a terminal), never a member's content or a
library's message.
"""

from __future__ import annotations

import errno
import os
import stat
import sys
import tarfile
import tempfile
import unicodedata
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import IO

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.paths import LONG_PATHS_HINT, path_too_long
from debox.core.sizes import human_size
from debox.dispatch.files import WINDOWS_NAME_RULE, check_folder, safe_name
from debox_files.reading import BROKEN_HINT, unreadable
from debox_files.writing import disk_full

RATIO = 100  # how many times its packed size a member may unpack to
SMALL = 2**20  # members up to this size are never a bomb, however well they compress
MAX_MEMBERS = 10_000  # an archive's members, folders counted
CHUNK = 2**20  # bytes copied at a time
BLOCK = 512  # a tar's block: its end is at least one block of zeros
END_READ = 2**20  # what is read of a tar past its last member, to check its end
# every name a tar goes by (files.show's too): opened with `r:*`, whatever it says
TARS = (".tar", ".tgz", ".tar.gz", ".tbz", ".tbz2", ".tar.bz2", ".txz", ".tar.xz")
FORMATS = (".zip", *TARS)
ZIP_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA)
# what a broken archive raises: a bad header or end, a stream cut short, bad compression
# (lzma's error too, once lzma is loaded: `broken_errors`)
BROKEN = (OSError, EOFError, zipfile.BadZipFile, tarfile.TarError, zlib.error)
XZ_MAGIC = (b"\xfd7zXZ\x00", b"\x5d\x00\x00\x80")  # an xz stream, and lzma's own (as tarfile)
NO_LZMA_HINT = "Run debox on a Python built with lzma (python.org's and uv's are), or "
SHOWN = 120  # a member's name in a message, at most (in characters)
FROM_ELSEWHERE = (
    "unpack it with your system's tool or 7-Zip, then copy the files in with debox storage "
    "copy-in SCOPE PATH"
)


def filter_root() -> str:
    """Where tarfile.data_filter places a member, to judge it: any absolute folder does, as
    a member is copied out by debox itself, never extracted by tarfile. Asked for when a tar
    is listed, never at import."""
    return str(Path(tempfile.gettempdir()) / "debox-unpack")


def expands_too_much(size: int, packed: int) -> bool:
    """Whether `size` bytes unpacked from `packed` bytes is a bomb: over `SMALL`, and more
    than `RATIO` times `packed`."""
    return size > SMALL and size > RATIO * packed


def kind_of(name: str) -> str | None:
    """`zip` or `tar` by the name's extension (any case), else None."""
    lower = name.lower()
    if lower.endswith(".zip"):
        return "zip"
    if lower.endswith(TARS):
        return "tar"
    return None


def shown(name: str) -> str:
    """A member's name for a message: quoted, its control characters escaped (a name from an
    archive could hold a terminal's escape codes), and cut at `SHOWN` characters."""
    return repr(name if len(name) <= SHOWN else name[:SHOWN] + "...")


def _err(
    code: str, message: str, hint: str, category: ErrorCategory = ErrorCategory.INVALID_INPUT
) -> DeboxError:
    return DeboxError(category, code, message, hint)


def not_an_archive(label: str) -> DeboxError:
    return _err(
        "NOT_AN_ARCHIVE",
        f"{label} is not an archive files.unpack reads",
        f"Unpack a {', '.join(FORMATS[:-1])} or {FORMATS[-1]} file (by its extension); read a "
        "data file with debox files fetch-all SCOPE PATH.",
    )


def broken_errors() -> tuple[type[BaseException], ...]:
    """What a broken archive raises: `BROKEN`, and lzma's error once lzma is loaded (it is
    never imported here at load, so a Python built without it still loads the plugin;
    zipfile loads it when it can, `_need_lzma` for an xz tar)."""
    lzma = sys.modules.get("lzma")
    return (*BROKEN, lzma.LZMAError) if lzma is not None else BROKEN


def has_lzma() -> bool:
    """Whether this Python reads lzma (xz): a build without its `_lzma` module does not."""
    try:
        import lzma  # noqa: F401 - imported only to know it loads
    except ImportError:
        return False
    return True


def _need_lzma(label: str) -> None:
    """lzma, loaded for an xz archive: one this Python can't read (built without lzma) is
    ARCHIVE_FORMAT_UNSUPPORTED, saying what to do."""
    if not has_lzma():
        raise _err(
            "ARCHIVE_FORMAT_UNSUPPORTED",
            f"{label} is compressed with xz, and this Python was built without lzma",
            f"{NO_LZMA_HINT}{FROM_ELSEWHERE}.",
            ErrorCategory.UNSUPPORTED,
        )


def _broken(label: str, exc: BaseException) -> DeboxError:
    """ARCHIVE_CORRUPT naming the error's type only; a file held open or not readable is the
    readers' ARCHIVE_UNREADABLE, with their hints."""
    code = "ARCHIVE_UNREADABLE" if isinstance(exc, PermissionError) else "ARCHIVE_CORRUPT"
    return unreadable(code, label, exc, BROKEN_HINT)


@dataclass(frozen=True)
class Member:
    """A file in an archive: its name as the archive lists it, the path it unpacks to (`/`
    between folders, `.` folders dropped), its declared size, and its entry."""

    name: str
    path: str
    size: int
    entry: zipfile.ZipInfo | tarfile.TarInfo | None  # None: a file pack will add


@dataclass(frozen=True)
class _Entry:
    """What the checks read of one entry of the listing, from a zip or a tar."""

    name: str
    kind: str  # file, folder, link or special file
    size: int
    packed: int | None  # a zip member's compressed size; a tar's members have none
    encrypted: bool
    readable: bool  # compressed in a way the library reads
    entry: zipfile.ZipInfo | tarfile.TarInfo | None  # None: a file pack will add


def _mode_kind(mode: int) -> str:
    """The kind a Unix mode in a zip says; none (0) is a file, as Windows' zips store it."""
    kind = stat.S_IFMT(mode)
    if kind in (0, stat.S_IFREG):
        return "file"
    if kind == stat.S_IFDIR:
        return "folder"
    return "link" if kind == stat.S_IFLNK else "special file"


def _zip_entry(info: zipfile.ZipInfo) -> _Entry:
    kind = "folder" if info.is_dir() else _mode_kind(info.external_attr >> 16)
    return _Entry(
        info.filename,
        kind,
        info.file_size,
        info.compress_size,
        bool(info.flag_bits & 0x1),
        info.compress_type in ZIP_METHODS
        and (info.compress_type != zipfile.ZIP_LZMA or has_lzma()),
        info,
    )


def _tar_entry(info: tarfile.TarInfo) -> _Entry:
    if info.isreg():
        kind = "file"
    elif info.isdir():
        kind = "folder"
    else:
        kind = "link" if info.issym() or info.islnk() else "special file"
    return _Entry(info.name, kind, info.size, None, False, True, info)


class Archive:
    """An open zip or tar: its members listed and checked, then copied out."""

    def __init__(self, handle: zipfile.ZipFile | tarfile.TarFile, label: str, size: int) -> None:
        self._handle, self.label, self.size = handle, label, size

    def members(self, cap: int) -> list[Member]:
        """The files to unpack, in the archive's order, once every entry passed the checks;
        folders are left out (an empty one is never made). `cap` is max_unpack_bytes."""
        listing = _Listing(self.label, cap, self.size)
        try:
            if isinstance(self._handle, zipfile.ZipFile):
                for info in self._handle.infolist():
                    listing.add(_zip_entry(info))
            else:
                last, after = None, -1
                for tar_info in self._handle:  # a header at a time: stops at the first refusal
                    after = self._forward(tar_info, after)
                    listing.add(_tar_entry(tar_info))
                    last = tar_info.name
                self._tar_end(self._handle, last)
        except broken_errors() as exc:
            raise _broken(self.label, exc) from None
        return listing.files

    def entries(self) -> Iterator[tuple[str, int]]:
        """Each file's name and declared size as the archive lists them, folders left out:
        files.show's look, which checks none of them. A broken archive is ARCHIVE_CORRUPT,
        as `members` says it, a tar's end included (tarfile stops without a word at a bad
        header, so a tar cut short would list fewer members)."""
        try:
            if isinstance(self._handle, zipfile.ZipFile):
                for info in self._handle.infolist():
                    if not info.is_dir():
                        yield info.filename, info.file_size
            else:
                last, after = None, -1
                for tar_info in self._handle:
                    after = self._forward(tar_info, after)
                    last = tar_info.name
                    if not tar_info.isdir():
                        yield tar_info.name, tar_info.size
                self._tar_end(self._handle, last)
        except broken_errors() as exc:
            raise _broken(self.label, exc) from None

    def _forward(self, info: tarfile.TarInfo, after: int) -> int:
        """`info`'s header offset, once it says a size of zero or more and starts past the
        header before it (`after`). Pythons before 3.12.12 follow a negative size back
        (CVE-2025-8194): the same member listed again, or the next read from inside this
        one's data; later ones refuse it themselves. Either way it is ARCHIVE_CORRUPT."""
        if info.size < 0 or info.offset <= after:
            raise _err(
                "ARCHIVE_CORRUPT",
                f"{self.label} could not be read at member {shown(info.name)}: its header "
                "says a negative size, which points back into the archive",
                BROKEN_HINT,
            )
        return info.offset

    def _tar_end(self, tar: tarfile.TarFile, last: str | None) -> None:
        """tarfile stops without a word at a header it can't read (a bad checksum, a copy
        cut short, junk), so what follows the last member must be a tar's end: at least one
        block of zeros (GNU tar accepts one), and nothing but zeros in the first MiB."""
        assert tar.fileobj is not None  # an open tar always has one
        tar.fileobj.seek(tar.offset)
        rest = tar.fileobj.read(END_READ)
        if len(rest) < BLOCK or rest.strip(b"\0"):
            after = f"member {shown(last)}" if last is not None else "its start"
            raise _err(
                "ARCHIVE_CORRUPT",
                f"{self.label} could not be read past {after}: a tar ends in blocks of zeros, "
                "and this one stops or holds something else there",
                BROKEN_HINT,
            )

    def extract(self, files: list[Member], folder: Path) -> None:
        """Copy each of `files` into `folder` (the call's temp scope) at its path, which the
        listing checked (and storage.write_files checks again where it lands)."""
        for member in files:
            path = folder / member.path
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise self._unwritable(member, path, exc) from None
            self._copy(member, path)

    def _copy(self, member: Member, path: Path) -> None:
        """Copy `member` to `path`, counting its bytes against its declared size."""
        copied = 0
        try:
            with self._open(member) as source, path.open("wb") as out:
                while chunk := self._read(source, member):
                    copied += len(chunk)
                    if copied > member.size:
                        raise _mismatch(self.label, member, "more")
                    out.write(chunk)
        except OSError as exc:  # the copy's own side: reading the archive raises DeboxError
            raise self._unwritable(member, path, exc) from None
        if copied < member.size:
            raise _mismatch(self.label, member, "less")

    def _unwritable(self, member: Member, path: Path, exc: OSError) -> BaseException:
        """Why `member` could not be copied out to `path`: the disk is full (DISK_FULL), or
        its path is longer than the system allows (PATH_TOO_LONG: Windows' long paths off);
        else `exc` as it is."""
        if exc.errno == errno.ENOSPC:
            return disk_full(member.path)
        if path_too_long(exc, path):
            return _err(
                "PATH_TOO_LONG",
                f"{self.label}: member {shown(member.name)} can't be copied out: its path is "
                "longer than the system allows",
                LONG_PATHS_HINT,
                ErrorCategory.RESOURCE,
            )
        return exc

    def _open(self, member: Member) -> IO[bytes]:
        label = f"{self.label}: member {shown(member.name)}"
        try:
            if isinstance(self._handle, zipfile.ZipFile):
                return self._handle.open(member.entry)  # type: ignore[arg-type]
            source = self._handle.extractfile(member.entry)  # type: ignore[arg-type]
        except broken_errors() as exc:
            raise _broken(label, exc) from None
        if source is None:  # checked a file when listed: the archive changed since
            raise _broken(label, tarfile.ReadError())
        return source

    def _read(self, source: IO[bytes], member: Member) -> bytes:
        try:
            return source.read(CHUNK)
        except broken_errors() as exc:
            raise _broken(f"{self.label}: member {shown(member.name)}", exc) from None


@contextmanager
def opened(path: Path, label: str) -> Iterator[Archive]:
    """The archive at `path` (`label` names it in messages), by its extension. One another
    program holds open, or that the user may not read, is ARCHIVE_UNREADABLE with the
    readers' hints; one that is not the archive its name says ARCHIVE_CORRUPT."""
    try:
        file = path.open("rb")
    except OSError as exc:
        raise unreadable("ARCHIVE_UNREADABLE", label, exc, BROKEN_HINT) from None
    with file:
        try:
            handle: zipfile.ZipFile | tarfile.TarFile
            if kind_of(label) == "zip":
                handle = zipfile.ZipFile(file)
            else:  # any compression tarfile reads, whatever the extension says
                if file.read(len(XZ_MAGIC[0])).startswith(XZ_MAGIC):
                    _need_lzma(label)  # tarfile would say only that no method opens it
                file.seek(0)
                handle = tarfile.open(fileobj=file, mode="r:*")  # noqa: SIM115 - with below
        except broken_errors() as exc:
            raise _broken(label, exc) from None
        with handle:
            yield Archive(handle, label, os.fstat(file.fileno()).st_size)


PACK_HINT = "Rename it, or leave it out of `names`; debox could not unpack an archive holding it."


def packable(files: Iterable[tuple[str, int]], label: str, cap: int) -> None:
    """What files.pack is to write into `label` (each file's name in the zip and its size)
    held to unpack's listing: the names and their paths, two that are one file where case
    does not matter, MAX_MEMBERS and `cap` (max_unpack_bytes). Whatever pack writes, unpack
    accepts. The codes are the listing's; the hints say what to do on pack's side."""
    listing = _Listing(label, cap, None)
    try:
        for name, size in files:
            listing.add(_Entry(name, "file", size, None, False, True, None))
    except DeboxError as exc:
        raise DeboxError(exc.category, exc.code, exc.message, _pack_hint(exc.code)) from None


def _pack_hint(code: str) -> str:
    if code == "ARCHIVE_TOO_MANY_MEMBERS":
        return (
            f"Pack at most {MAX_MEMBERS:,} files in one zip: name fewer, in several zips; "
            "debox could not unpack more."
        )
    if code == "ARCHIVE_TOO_LARGE":
        return (
            "Pack fewer files, in several zips, or raise the limit: "
            "debox.session(files=FilesConfig(max_unpack_bytes=N)); debox could not unpack more."
        )
    return PACK_HINT


class _Listing:
    """The checks of an archive's entries, one at a time, and the files they let through."""

    def __init__(self, label: str, cap: int, size: int | None) -> None:
        self.label, self.cap = label, cap
        # the archive file's size, which its declared total is held to (None: not made yet)
        self.size = size
        self.count = self.total = 0
        self.files: list[Member] = []
        self._files: dict[str, str] = {}  # each file's key (`_key`): its name as listed
        self._folders: dict[str, str] = {}  # each folder's key: a file listed inside it

    def add(self, e: _Entry) -> None:
        self.count += 1
        if self.count > MAX_MEMBERS:
            raise _err(
                "ARCHIVE_TOO_MANY_MEMBERS",
                f"{self.label} holds more than {MAX_MEMBERS:,} members",
                f"Split it into archives of at most {MAX_MEMBERS:,} members, or {FROM_ELSEWHERE}.",
            )
        path = self._path(e)
        if e.kind != "folder":
            self._file(e)
        if isinstance(e.entry, tarfile.TarInfo):
            self._filter(e)
        if e.kind == "folder":
            return
        self._unique(e.name, path)
        self._size(e)
        self.files.append(Member(e.name, path, e.size, e.entry))

    def _path(self, e: _Entry) -> str:
        """The relative path `e` unpacks to, every segment checked; "" for the archive's
        own top folder (`./`)."""
        folder = e.kind == "folder"
        raw = e.name.rstrip("/") if folder else e.name
        why = _unsafe(e.name, raw)
        parts = [part for part in raw.split("/") if part != "."]
        if why is None and not parts and not folder:
            why = "names no file"
        if why is not None:
            raise _err(
                "ARCHIVE_UNSAFE_PATH",
                f"{self.label}: member {shown(e.name)} {why}",
                "Unpack archives whose members have relative paths with / between names: no "
                "`..`, drive, leading / or backslash, and no empty name. Make the archive "
                "again from the folder that holds its files.",
            )
        try:
            check_folder("/".join(parts if folder else parts[:-1]), "member")
            if not folder and safe_name(parts[-1]) != parts[-1]:
                raise ValueError(parts[-1])
        except (DeboxError, ValueError):
            raise _err(
                "ARCHIVE_UNSAFE_NAME",
                f"{self.label}: member {shown(e.name)} has a name Windows refuses",
                f"Rename it in the archive (unpack never rewrites a name): {WINDOWS_NAME_RULE}; "
                "then unpack again.",
            ) from None
        return "/".join(parts)

    def _file(self, e: _Entry) -> None:
        """A regular file the library can read: never a link, a device or a FIFO."""
        if e.kind != "file":
            raise _err(
                "ARCHIVE_UNSAFE_MEMBER",
                f"{self.label}: member {shown(e.name)} is a {e.kind}: links and special files "
                "are never unpacked",
                "Make the archive again from regular files and folders: copy the file a link "
                "points at in its place.",
            )
        if e.encrypted:
            raise _err(
                "ARCHIVE_ENCRYPTED",
                f"{self.label}: member {shown(e.name)} is encrypted",
                "debox does not unpack encrypted archives: unpack it with your system's tool "
                "or 7-Zip, which ask for its password, then copy the files in with debox "
                "storage copy-in SCOPE PATH.",
                ErrorCategory.UNSUPPORTED,
            )
        if not e.readable:
            method = getattr(e.entry, "compress_type", "?")
            raise _err(
                "ARCHIVE_FORMAT_UNSUPPORTED",
                f"{self.label}: member {shown(e.name)} is compressed with a method Python's "
                f"zipfile does not read (method {method})",
                f"Make the archive again with deflate (any zip tool's default), or "
                f"{FROM_ELSEWHERE}.",
                ErrorCategory.UNSUPPORTED,
            )

    def _filter(self, e: _Entry) -> None:
        """tarfile's own rule for data archives, after debox's: it refuses what they refuse."""
        try:
            tarfile.data_filter(e.entry, filter_root())  # type: ignore[arg-type]
        except tarfile.FilterError as exc:
            raise _err(
                "ARCHIVE_UNSAFE_MEMBER",
                f"{self.label}: member {shown(e.name)} is refused by tarfile's data filter "
                f"({type(exc).__name__})",
                "Make the archive again from regular files and folders, with relative paths.",
            ) from None

    def _unique(self, name: str, path: str) -> None:
        """One member per file, where case does not matter too, and no file where another
        member needs a folder."""
        key = _key(path)
        other = self._files.get(key)
        if other is not None:
            if other == name:
                said = f"lists {shown(name)} twice"
            elif other.casefold() == name.casefold():
                said = (
                    f"has {shown(other)} and {shown(name)}, one file where case does not "
                    "matter (Windows, macOS)"
                )
            else:
                said = (
                    f"has {shown(other)} and {shown(name)}, one file where an accent written "
                    "two ways is one name (macOS)"
                )
            raise self._clash(said)
        inside = self._folders.get(key)
        if inside is not None:
            raise self._clash(f"has {shown(name)}, and {shown(inside)} needs it as a folder")
        parts = key.split("/")
        for end in range(1, len(parts)):
            folder = "/".join(parts[:end])
            if folder in self._files:
                file = self._files[folder]
                raise self._clash(f"has {shown(file)}, and {shown(name)} needs it as a folder")
            self._folders.setdefault(folder, name)
        self._files[key] = name

    def _clash(self, said: str) -> DeboxError:
        return _err(
            "ARCHIVE_UNSAFE_MEMBER",
            f"{self.label} {said}",
            "Rename one of them in the archive, then unpack again.",
        )

    def _size(self, e: _Entry) -> None:
        if e.packed is not None and expands_too_much(e.size, e.packed):
            raise _bomb(
                f"{self.label}: member {shown(e.name)} unpacks to {human_size(e.size)} from "
                f"{human_size(e.packed)}"
            )
        self.total += e.size
        if self.size is not None and expands_too_much(self.total, self.size):
            raise _bomb(
                f"{self.label} unpacks to {human_size(self.total)} from {human_size(self.size)}"
            )
        if self.total > self.cap:
            raise _err(
                "ARCHIVE_TOO_LARGE",
                f"{self.label} unpacks to more than FilesConfig max_unpack_bytes allows "
                f"({human_size(self.cap)})",
                "Unpack a smaller archive, or raise the limit: "
                "debox.session(files=FilesConfig(max_unpack_bytes=N)).",
            )


def _unsafe(name: str, raw: str) -> str | None:
    """Why a member's path leads out of its folder, or names no file in it; None if not.
    `raw` is the name without a folder's trailing /."""
    if "\\" in name:
        return "holds a backslash, which Windows reads as a folder"
    if name.startswith("/"):
        return "is an absolute path"
    if PureWindowsPath(name).drive:
        return "names a drive"
    parts = raw.split("/")
    if ".." in parts:
        return "leads out of its folder (`..`)"
    if "" in parts:
        return "has an empty name in its path"
    return None


def _key(path: str) -> str:
    """A member's path as Windows and macOS compare it (`core.paths.same_name_key` there),
    on every system: an archive whose members differ only in case could not be unpacked on
    those, nor copied to them once unpacked elsewhere. NFC first, so an accent written as
    one character or as a letter and a combining mark is one name, as on macOS (APFS); and
    again after `casefold`, which may leave a name in another form."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


def _bomb(what: str) -> DeboxError:
    return _err(
        "ARCHIVE_BOMB",
        f"{what}, more than {RATIO} times",
        "It expands far more than real data does, as a zip bomb does: nothing was unpacked. "
        "Check where the archive came from.",
    )


def _mismatch(label: str, member: Member, more: str) -> DeboxError:
    return _err(
        "ARCHIVE_SIZE_MISMATCH",
        f"{label}: member {shown(member.name)} holds {more} than the "
        f"{human_size(member.size)} its header declares",
        "The archive's listing does not match its content: it is broken or made to mislead, "
        "and nothing was written. Make it again from the original files.",
    )
