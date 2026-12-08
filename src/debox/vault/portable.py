"""The vault's export format: profiles with their secrets, encrypted with a passphrase.

An export is an envelope around a JSON document (the design, "Vault and connectors"):

    magic `DBXVAULT` | version 1 | scrypt log2 N, r, p (one byte each) | salt (16) | nonce (12)
    | AES-GCM ciphertext of the document, with its 16-byte tag

The key is scrypt (`hashlib`) of the passphrase (NFC, UTF-8) and the salt; the whole header is
the AEAD's associated data, so a changed header fails like a changed body. A reader accepts only
version 1, r 8, p 1 and log2 N 14-20, and refuses anything else before deriving a key: a crafted
header must not cost gigabytes of memory. A wrong passphrase and a damaged file are one error,
EXPORT_NOT_DECRYPTED (AES-GCM can't tell them apart).

The document is main's shape (`format`, `schema_version`, `exported_at`, `profiles`) at schema
version 2, each profile with its id, settings, connector values, tag and classification, and its
secret (null when none). A reader ignores unknown fields and refuses other schema versions.
Main's old metadata-only export (plain JSON, schema version 1, no secrets) reads without a
passphrase: `params` become settings, `environment` the tag, and a profile that had a secret
(`rebind_required`) needs it set again.

`cryptography` is main's extra: it is imported only when an export is sealed or opened, so a
runtime (debox with no extra) imports this module.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from debox.core.errors import DeboxError, ErrorCategory

FORMAT = "debox.vault.profiles"
SCHEMA_VERSION = 2  # this debox writes; a reader refuses others but OLD_SCHEMA_VERSION
OLD_SCHEMA_VERSION = 1  # main's metadata-only export, plain JSON
MAGIC = b"DBXVAULT"
VERSION = 1
LOG2_N = 17  # scrypt's cost: N = 2**17 (128 MiB with r 8), read at call time
R = 8
P = 1
LOG2_N_ACCEPTED = range(14, 21)  # 2**20 is 1 GiB of memory: the most a header may ask for
HEADER = struct.Struct(">8sBBBB16s12s")  # magic, version, log2 N, r, p, salt, nonce
KEY_BYTES = 32  # AES-256
TAG_BYTES = 16
MAX_IMPORT_BYTES = 10 * 1024 * 1024  # main's cap on an import

_INSTALL = "Run: uv sync --extra main"
_READS = (
    f"This debox reads schema {SCHEMA_VERSION} (encrypted, from debox vault export) and "
    f"schema {OLD_SCHEMA_VERSION} (an old debox's metadata-only export)."
)


@dataclass(frozen=True, kw_only=True)
class Entry:
    """One profile in an export. `needs_secret`: it has no secret here but needs one (its
    store entry was gone when it was exported, or it comes from an old export). `id`: the
    profile's id where it was exported, for backup's restore, which puts each secret back
    under its id; `vault.import` adds new profiles with new ids and ignores it."""

    id: str | None = None
    name: str
    platform: str
    tag: str | None
    settings: Mapping[str, Any]
    connector: Mapping[str, Any]
    classification: str | None
    secret: str | None = field(repr=False)
    needs_secret: bool = False
    archived: bool = False  # an old export's archived profile


@dataclass(frozen=True)
class Document:
    """What an export holds: its schema version, whether it was encrypted, its profiles."""

    schema_version: int
    encrypted: bool
    entries: tuple[Entry, ...]


# -- the envelope ------------------------------------------------------------------------------


def seal(plaintext: bytes, passphrase: str) -> bytes:
    """`plaintext` encrypted with a key from `passphrase`: the header, then the ciphertext."""
    aesgcm = _aesgcm()  # first: a missing cryptography costs no key derivation
    salt, nonce = os.urandom(16), os.urandom(12)
    header = HEADER.pack(MAGIC, VERSION, LOG2_N, R, P, salt, nonce)
    key = _derive(passphrase, salt, LOG2_N, R, P)
    return header + aesgcm(key).encrypt(nonce, plaintext, header)


def unseal(blob: bytes, passphrase: str) -> bytes:
    """The plaintext of a sealed export. Its header is checked before any key is derived."""
    if len(blob) < HEADER.size + TAG_BYTES or not blob.startswith(MAGIC):
        raise _invalid("it is not a debox vault export (too short, or no DBXVAULT header)")
    if blob[len(MAGIC)] != VERSION:
        raise _unsupported(f"envelope version {blob[len(MAGIC)]}")
    header, body = blob[: HEADER.size], blob[HEADER.size :]
    _, _, log2_n, r, p, salt, nonce = HEADER.unpack(header)
    if r != R or p != P or log2_n not in LOG2_N_ACCEPTED:
        raise _unsupported(f"key settings log2 N {log2_n}, r {r}, p {p}")
    aesgcm = _aesgcm()
    from cryptography.exceptions import InvalidTag  # present: _aesgcm imported cryptography

    key = _derive(passphrase, salt, log2_n, r, p)
    try:
        return aesgcm(key).decrypt(nonce, body, header)
    except InvalidTag:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "EXPORT_NOT_DECRYPTED",
            "the export could not be decrypted",
            "Check the passphrase; the file may be damaged.",
        ) from None


def _derive(passphrase: str, salt: bytes, log2_n: int, r: int, p: int) -> bytes:
    n = 1 << log2_n
    # OpenSSL needs 128*r*(N+2) bytes for V and 128*r*p for B; the default allows 32 MiB
    maxmem = 128 * r * (n + p + 2)
    secret = unicodedata.normalize("NFC", passphrase).encode("utf-8")
    return hashlib.scrypt(secret, salt=salt, n=n, r=r, p=p, maxmem=maxmem, dklen=KEY_BYTES)


def _aesgcm() -> Any:
    """The AES-GCM class (`cryptography`, main's extra), imported here only."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise DeboxError(
            ErrorCategory.UNSUPPORTED,
            "NOT_INSTALLED",
            "cryptography is not installed, so the vault cannot encrypt or decrypt an export",
            _INSTALL,
        ) from None
    return AESGCM


# -- the document ------------------------------------------------------------------------------


def document(entries: Sequence[Entry], *, exported_at: str) -> bytes:
    """The plaintext of an export (schema 2): each profile with its secret, as JSON."""
    doc = {
        "format": FORMAT,
        "schema_version": SCHEMA_VERSION,
        "exported_at": exported_at,
        "profiles": [
            {
                "id": e.id,
                "name": e.name,
                "platform": e.platform,
                "environment": e.tag,
                "settings": dict(e.settings),
                "connector": dict(e.connector),
                "classification": e.classification,
                "secret": e.secret,
                "needs_secret": e.needs_secret,
            }
            for e in entries
        ],
    }
    return json.dumps(doc, sort_keys=True).encode("utf-8")


def check_size(size: int) -> None:
    """EXPORT_INVALID for more than `MAX_IMPORT_BYTES`: a file that big is no export, and it
    is refused before it is read."""
    if size > MAX_IMPORT_BYTES:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "EXPORT_INVALID",
            f"cannot import: it is {size} bytes, larger than an export can be "
            f"({MAX_IMPORT_BYTES} bytes)",
            "Check that this is a file from debox vault export: an export holds profiles "
            "only, and is far smaller.",
        )


def read(blob: bytes, passphrase: str | None) -> Document:
    """The profiles of an export: a sealed one (with its passphrase), or main's old plain JSON
    (no passphrase needed; one given is not used)."""
    check_size(len(blob))
    if blob.startswith(MAGIC):
        if passphrase is None:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "PASSPHRASE_REQUIRED",
                "the export is encrypted, and no passphrase was given",
                "Give the passphrase it was exported with: --passphrase - (typed hidden), or "
                "answer the prompt in a terminal (in Python: passphrase=...).",
            )
        return _document(_json(unseal(blob, passphrase)), encrypted=True)
    return _document(_json(blob), encrypted=False)


def _json(data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise _invalid("it is neither an encrypted export nor JSON") from None


def _document(doc: Any, *, encrypted: bool) -> Document:
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise _invalid(f"it is not a debox vault export (no format {FORMAT!r})")
    version = doc.get("schema_version")
    if type(version) is not int:  # JSON true and 1.0 equal 1 in Python, and are no version
        raise _unsupported(f"schema_version {version!r}")
    if version == SCHEMA_VERSION and not encrypted:
        raise _invalid(f"a schema {SCHEMA_VERSION} export is always encrypted, and this is not")
    if version not in (SCHEMA_VERSION, OLD_SCHEMA_VERSION) or (
        encrypted and version != SCHEMA_VERSION
    ):
        raise _unsupported(f"schema_version {version!r}")
    profiles = doc.get("profiles")
    if not isinstance(profiles, list):
        raise _invalid("its profiles are not a list")
    read_one = _entry if version == SCHEMA_VERSION else _old_entry
    entries = tuple(read_one(item, f"profiles[{i}]") for i, item in enumerate(profiles))
    seen: set[str] = set()
    for i, e in enumerate(entries):
        if e.name in seen:
            raise _invalid(f"profiles[{i}].name {e.name!r} appears twice")
        seen.add(e.name)
    return Document(version, encrypted, entries)


def _entry(item: Any, where: str) -> Entry:
    """A schema 2 profile; unknown fields are ignored."""
    item = _object(item, where)
    return Entry(
        id=_optional_text(item, "id", where),
        name=_text(item, "name", where),
        platform=_text(item, "platform", where),
        tag=_optional_text(item, "environment", where),
        settings=_mapping(item, "settings", where),
        connector=_mapping(item, "connector", where),
        classification=_optional_text(item, "classification", where),
        secret=_optional_text(item, "secret", where),
        needs_secret=_flag(item, "needs_secret", where),
    )


def _old_entry(item: Any, where: str) -> Entry:
    """A profile of main's old export: `params` are settings, `environment` the tag, no
    connector values, and no secret: one that had a secret (`rebind_required: true`) needs
    it set again, one without (`false`, or no flag) has none. `id`, `tags`, `aliases` and
    `secret_ref` mean nothing here."""
    item = _object(item, where)
    return Entry(
        name=_text(item, "name", where),
        platform=_text(item, "platform", where),
        tag=_optional_text(item, "environment", where),
        settings=_mapping(item, "params", where),
        connector={},
        classification=_optional_text(item, "classification", where),
        secret=None,
        needs_secret=_flag(item, "rebind_required", where),
        archived=_optional_text(item, "archived_at", where) is not None,
    )


def _object(item: Any, where: str) -> Mapping[str, Any]:
    if not isinstance(item, dict):
        raise _invalid(f"{where} is not an object")
    return item


def _text(item: Mapping[str, Any], key: str, where: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value:
        raise _invalid(f"{where}.{key} is not a non-empty text")
    return value


def _optional_text(item: Mapping[str, Any], key: str, where: str) -> str | None:
    value = item.get(key)
    if value is not None and not isinstance(value, str):
        raise _invalid(f"{where}.{key} is neither text nor null")
    return value


def _mapping(item: Mapping[str, Any], key: str, where: str) -> Mapping[str, Any]:
    value = item.get(key, {})
    if not isinstance(value, dict):
        raise _invalid(f"{where}.{key} is not an object")
    return value


def _flag(item: Mapping[str, Any], key: str, where: str) -> bool:
    value = item.get(key, False)
    if not isinstance(value, bool):
        raise _invalid(f"{where}.{key} is not true or false")
    return value


def _invalid(why: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "EXPORT_INVALID",
        f"cannot import: {why}",
        "Pick a file made by debox vault export (or an old debox's vault export). " + _READS,
    )


def _unsupported(what: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.UNSUPPORTED,
        "EXPORT_UNSUPPORTED",
        f"cannot import: this debox does not read an export with {what}",
        f"{_READS} If a newer debox wrote it, import it with that one, or export it again "
        "with this one; otherwise the file is damaged.",
    )
