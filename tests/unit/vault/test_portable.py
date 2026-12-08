"""The export format (`debox.vault.portable`): the encrypted envelope and the document inside it,
and main's old metadata-only JSON. Pure functions, so tested directly; the handlers' tests are in
test_exports.py."""

from __future__ import annotations

import json
import struct
import sys

import pytest
from tests.unit.vault.vault_helpers import SECRET

from debox.core.errors import DeboxError
from debox.vault import portable
from debox.vault.portable import Entry

PASSPHRASE = "correct horse battery staple"
PLAINTEXT = b'{"secret": "' + SECRET.encode() + b'"}'


def refused(code: str, call, *args) -> DeboxError:
    with pytest.raises(DeboxError) as caught:
        call(*args)
    e = caught.value
    assert e.code == code, (e.code, e.message, e.hint)
    assert e.hint
    for text in (e.message, e.hint, repr(e)):
        assert PASSPHRASE not in text and SECRET not in text
    return e


def entry(name: str = "erp", **changes) -> Entry:
    base = {
        "name": name,
        "platform": "echo",
        "tag": "dev",
        "settings": {"host": "db1", "port": 1521},
        "connector": {"retries": 2},
        "classification": "internal",
        "secret": SECRET,
        "needs_secret": False,
    }
    return Entry(**{**base, **changes})


def test_the_envelope_round_trips_with_the_designs_header():
    """The default parameters, once: magic, version 1, scrypt log2 N 17, r 8, p 1, a 16-byte
    salt and a 12-byte nonce, then AES-GCM (a 16-byte tag)."""
    blob = portable.seal(PLAINTEXT, PASSPHRASE)
    magic, version, log2_n, r, p, salt, nonce = struct.unpack(">8sBBBB16s12s", blob[:40])
    assert (magic, version, log2_n, r, p) == (b"DBXVAULT", 1, 17, 8, 1)
    assert len(blob) == 40 + len(PLAINTEXT) + 16 and SECRET.encode() not in blob
    assert portable.unseal(blob, PASSPHRASE) == PLAINTEXT
    again = portable.seal(PLAINTEXT, PASSPHRASE)
    assert again[25:40] != blob[25:40] and again[40:] != blob[40:]  # a new salt and nonce


def test_a_wrong_passphrase_is_not_decrypted(fast_kdf):
    blob = portable.seal(PLAINTEXT, PASSPHRASE)
    e = refused("EXPORT_NOT_DECRYPTED", portable.unseal, blob, PASSPHRASE + "!")
    assert "passphrase" in e.hint and "damaged" in e.hint


def test_a_tampered_body_fails_like_a_wrong_passphrase(fast_kdf):
    blob = bytearray(portable.seal(PLAINTEXT, PASSPHRASE))
    blob[50] ^= 1
    wrong = refused("EXPORT_NOT_DECRYPTED", portable.unseal, bytes(blob[:-1]), PASSPHRASE)
    tampered = refused("EXPORT_NOT_DECRYPTED", portable.unseal, bytes(blob), PASSPHRASE)
    assert (tampered.message, tampered.hint) == (wrong.message, wrong.hint)


@pytest.mark.parametrize("where", [12, 20, 30], ids=["log2_n", "salt", "nonce"])
def test_a_tampered_header_fails_like_a_tampered_body(fast_kdf, where):
    """The header is the AEAD's associated data: a changed byte there (still a header debox
    reads: log2 N 14 becomes 15) fails like a changed body."""
    blob = bytearray(portable.seal(PLAINTEXT, PASSPHRASE))
    blob[where] ^= 1
    refused("EXPORT_NOT_DECRYPTED", portable.unseal, bytes(blob), PASSPHRASE)


@pytest.mark.parametrize(
    "header",
    [
        (2, 14, 8, 1),  # version
        (1, 13, 8, 1),  # log2 N below 14
        (1, 21, 8, 1),  # above 20
        (1, 40, 8, 1),  # 2**40: a terabyte of memory
        (1, 14, 16, 1),  # r
        (1, 14, 8, 2),  # p
    ],
)
def test_an_unsupported_header_is_refused_before_any_key_derivation(monkeypatch, header):
    def no_derivation(*args, **kwargs):
        pytest.fail("a key was derived for a header debox does not read")

    monkeypatch.setattr(portable.hashlib, "scrypt", no_derivation)
    blob = struct.pack(">8sBBBB16s12s", b"DBXVAULT", *header, b"s" * 16, b"n" * 12) + b"x" * 64
    e = refused("EXPORT_UNSUPPORTED", portable.unseal, blob, PASSPHRASE)
    assert "debox" in e.hint


def test_a_short_or_foreign_blob_is_no_export(fast_kdf):
    refused("EXPORT_INVALID", portable.unseal, b"DBXVAULT\x01", PASSPHRASE)
    refused("EXPORT_INVALID", portable.unseal, b"PK\x03\x04" + b"x" * 80, PASSPHRASE)


def test_without_cryptography_it_says_how_to_install_it(monkeypatch, fast_kdf):
    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.ciphers.aead", None)
    e = refused("NOT_INSTALLED", portable.seal, PLAINTEXT, PASSPHRASE)
    assert e.hint == "Run: uv sync --extra main"


# -- the document ------------------------------------------------------------------------------


def test_the_document_is_schema_2_and_reads_back(fast_kdf):
    profiles = [entry(), entry("plain", secret=None, tag=None, classification=None)]
    data = portable.document(profiles, exported_at="2026-12-08T10:00:00+00:00")
    doc = json.loads(data)
    assert (doc["format"], doc["schema_version"]) == ("debox.vault.profiles", 2)
    assert doc["exported_at"] == "2026-12-08T10:00:00+00:00"
    assert doc["profiles"][0] == {
        "name": "erp",
        "platform": "echo",
        "environment": "dev",
        "settings": {"host": "db1", "port": 1521},
        "connector": {"retries": 2},
        "classification": "internal",
        "secret": SECRET,
        "needs_secret": False,
    }
    got = portable.read(portable.seal(data, PASSPHRASE), PASSPHRASE)
    assert (got.schema_version, got.encrypted) == (2, True)
    assert got.entries == tuple(profiles)
    assert SECRET not in repr(got) and SECRET not in repr(got.entries[0])


def test_a_reader_ignores_unknown_fields_and_rejects_other_versions(fast_kdf):
    doc = json.loads(portable.document([entry()], exported_at="t"))
    doc["comment"] = "from a newer debox"
    doc["profiles"][0]["colour"] = "blue"
    got = portable.read(portable.seal(json.dumps(doc).encode(), PASSPHRASE), PASSPHRASE)
    assert got.entries == (entry(),)
    doc["schema_version"] = 3
    blob = portable.seal(json.dumps(doc).encode(), PASSPHRASE)
    e = refused("EXPORT_UNSUPPORTED", portable.read, blob, PASSPHRASE)
    assert "3" in e.message and "export it again" in e.hint


def test_an_encrypted_export_needs_its_passphrase(fast_kdf):
    blob = portable.seal(portable.document([entry()], exported_at="t"), PASSPHRASE)
    e = refused("PASSPHRASE_REQUIRED", portable.read, blob, None)
    assert "--passphrase -" in e.hint


OLD = {
    "format": "debox.vault.profiles",
    "schema_version": 1,
    "exported_at": "2026-01-02T03:04:05+00:00",
    "profiles": [
        {
            "id": "01OLD",
            "name": "dev",
            "platform": "oracle",
            "environment": "dev",
            "params": {"dsn": "db1/svc", "user": "reader"},
            "classification": "internal",
            "tags": ["team"],
            "aliases": ["d"],
            "archived_at": None,
            "secret_ref": None,
            "rebind_required": True,
        },
        {"name": "gone", "platform": "local", "archived_at": "2026-01-01T00:00:00+00:00"},
    ],
}


def test_mains_old_metadata_only_export_reads_without_a_passphrase():
    got = portable.read(json.dumps(OLD).encode(), None)
    assert (got.schema_version, got.encrypted) == (1, False)
    dev, gone = got.entries
    assert dev == Entry(
        name="dev",
        platform="oracle",
        tag="dev",
        settings={"dsn": "db1/svc", "user": "reader"},
        connector={},
        classification="internal",
        secret=None,
        needs_secret=True,  # its secret is in no export: each must be set again
    )
    assert (gone.name, gone.archived, gone.settings, gone.tag) == ("gone", True, {}, None)
    assert portable.read(json.dumps(OLD).encode(), PASSPHRASE).entries == got.entries


NESTED = {**OLD, "profiles": [{"name": "x", "platform": "p", "params": [1]}]}


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"not json at all", "EXPORT_INVALID"),
        (b"\xff\xfe\x00", "EXPORT_INVALID"),
        (json.dumps([1, 2]).encode(), "EXPORT_INVALID"),
        (json.dumps({**OLD, "format": "something.else"}).encode(), "EXPORT_INVALID"),
        (json.dumps({**OLD, "schema_version": 7}).encode(), "EXPORT_UNSUPPORTED"),
        (json.dumps({**OLD, "schema_version": 2}).encode(), "EXPORT_INVALID"),  # never plain
        (json.dumps({**OLD, "profiles": {"a": 1}}).encode(), "EXPORT_INVALID"),
        (json.dumps({**OLD, "profiles": [OLD["profiles"][0]] * 2}).encode(), "EXPORT_INVALID"),
        (json.dumps({**OLD, "profiles": [{"name": "x"}]}).encode(), "EXPORT_INVALID"),
        (json.dumps(NESTED).encode(), "EXPORT_INVALID"),
        (b"[" * 100_000, "EXPORT_INVALID"),  # nested past Python's recursion limit
    ],
)
def test_a_file_that_is_no_export_says_what_is_wrong(data, code):
    e = refused(code, portable.read, data, None)
    assert e.message


def test_a_bad_entry_in_an_encrypted_export_names_where(fast_kdf):
    doc = json.loads(portable.document([entry()], exported_at="t"))
    doc["profiles"][0]["secret"] = 42
    blob = portable.seal(json.dumps(doc).encode(), PASSPHRASE)
    e = refused("EXPORT_INVALID", portable.read, blob, PASSPHRASE)
    assert "profiles[0].secret" in e.message
