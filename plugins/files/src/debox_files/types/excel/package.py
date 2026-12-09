"""A workbook's zip package, checked before openpyxl opens it (defusedxml where it is used).

A workbook is a zip of XML parts, and a small file can hold parts that unpack to gigabytes:
openpyxl holds the shared strings whole, so a 1 MiB file could cost hundreds of MiB before a
row is read. zipfile never returns more of a part than the size the package declares for it,
so the declared sizes bound what openpyxl can read:

- a part over 1 MiB that expands more than 100 times is WORKBOOK_UNSAFE (spreadsheet XML
  compresses about ten times), and so is a `[Content_Types].xml` over 16 MiB (it is parsed
  whole, below; a workbook's is a few KiB);
- parts that declare more than `FilesConfig.max_unpack_bytes` in all, or shared strings that
  declare more than `max_shared_strings_bytes`, are WORKBOOK_TOO_LARGE. The shared strings
  are found where openpyxl finds them, by their content type in `[Content_Types].xml`, so a
  renamed part is counted too.

A row's width is the reader's to check, as it streams the sheet (EXCEL_ROW_TOO_WIDE).
"""

from __future__ import annotations

import zipfile
from typing import IO

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.sizes import human_size
from debox_files.configs import FilesConfig

RATIO = 100  # how many times its zipped size a part may unpack to
SMALL = 2**20  # parts up to this size are never a bomb, however well they compress
CONTENT_TYPES = "[Content_Types].xml"
# read whole to find the shared strings: a few KiB in any workbook, so a declared size past
# this is refused before a byte of it is read
MAX_CONTENT_TYPES = 16 * 2**20
SHARED_STRINGS = "xl/sharedStrings.xml"  # where Excel keeps them
SHARED_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"
UNSAFE_HINT = (
    "The workbook expands far more than a spreadsheet does. Open and save it again in Excel, "
    "or export the sheet as CSV."
)


def check(file: IO[bytes], label: str, limits: FilesConfig) -> None:
    """Refuse the workbook in `file` when its parts would cost far more than the file does.
    zipfile and XML errors pass through, for the reader to name."""
    with zipfile.ZipFile(file) as z:
        parts = z.infolist()
        for part in parts:
            if part.file_size > SMALL and part.file_size > RATIO * part.compress_size:
                raise DeboxError(
                    ErrorCategory.INVALID_INPUT,
                    "WORKBOOK_UNSAFE",
                    f"{label}: its part {part.filename} unpacks to {human_size(part.file_size)} "
                    f"from {human_size(part.compress_size)}, more than {RATIO} times",
                    UNSAFE_HINT,
                )
        for part in parts:
            if part.filename == CONTENT_TYPES and part.file_size > MAX_CONTENT_TYPES:
                raise DeboxError(
                    ErrorCategory.INVALID_INPUT,
                    "WORKBOOK_UNSAFE",
                    f"{label}: its part {CONTENT_TYPES} unpacks to {human_size(part.file_size)}, "
                    f"more than the {human_size(MAX_CONTENT_TYPES)} a workbook's content types "
                    "need",
                    UNSAFE_HINT,
                )
        total = sum(part.file_size for part in parts)
        if total > limits.max_unpack_bytes:
            raise _too_large(
                f"{label} unpacks to {human_size(total)}",
                "max_unpack_bytes",
                limits.max_unpack_bytes,
            )
        sizes = {part.filename: part.file_size for part in parts}
        for name in _shared_strings(z, sizes):
            if sizes.get(name, 0) > limits.max_shared_strings_bytes:
                raise _too_large(
                    f"{label}: its shared strings ({name}), which are held in memory whole, "
                    f"unpack to {human_size(sizes[name])}",
                    "max_shared_strings_bytes",
                    limits.max_shared_strings_bytes,
                )


def _shared_strings(z: zipfile.ZipFile, sizes: dict[str, int]) -> set[str]:
    """The parts holding shared strings: Excel's, and each `[Content_Types].xml` gives that
    content type (openpyxl reads the first)."""
    from defusedxml.ElementTree import fromstring

    names = {SHARED_STRINGS}
    if CONTENT_TYPES in sizes:  # without it openpyxl refuses the workbook itself
        for element in fromstring(z.read(CONTENT_TYPES)).iter():
            if element.tag.rsplit("}", 1)[-1] == "Override" and (
                element.get("ContentType") == SHARED_TYPE
            ):
                names.add((element.get("PartName") or "").removeprefix("/"))
    return names


def _too_large(what: str, field: str, limit: int) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "WORKBOOK_TOO_LARGE",
        f"{what}, more than FilesConfig {field} allows ({human_size(limit)})",
        f"Export the sheet as CSV and read that, or raise the limit: "
        f"debox.session(files=FilesConfig({field}=N)).",
    )
