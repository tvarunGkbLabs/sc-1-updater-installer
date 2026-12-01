"""The update package: the one file the app sends to an SC-1 over Bluetooth.

A package is a ZIP holding:

- `manifest.json`  what is inside: format, product, version, min_version, the
                   built date, the commit, release notes, and for every other
                   file its SHA-256 and size.
- `manifest.sig`   Ed25519 signature of the exact bytes of manifest.json,
                   base64 text. Only our private key makes one. The SC-1 holds
                   the public key.
- `controller.tar.gz`  the controller code (required).
- anything else the manifest lists, such as `wheels/<name>.whl` when a release
  needs Python packages the unit lacks.

Because the signature covers the manifest and the manifest covers every file,
a package that was edited anywhere, or signed by another key, is refused. That
makes it safe to receive over an open Bluetooth link: the package itself proves
where it came from.

`verify_package` is the only door. It checks, in this order, and stops at the
first problem by raising `PackageError(code, detail)`:

    too_large          the file, or what it unpacks to, is over the limits
    not_zip            not a ZIP file
    corrupt            a ZIP that cannot be read to the end
    too_many_files     more entries than MAX_FILES
    duplicate_entry    two entries with one name
    unsafe_path        a name that could escape a folder (.., /abs, \\, drive)
    unsupported_entry  encrypted, a link, or an exotic compression
    missing_manifest / missing_signature
    bad_signature      wrong key, edited manifest, or unreadable signature
    bad_manifest       signed, but not what we expect
    unsupported_format a newer package format than this SC-1 understands
    wrong_product      meant for something else
    no_payload         controller.tar.gz is missing from the manifest
    version_not_newer  same or older than what is installed
    too_old            the installed version is below the package's min_version
    file_unlisted / file_missing   the ZIP and the manifest disagree
    size_mismatch / hash_mismatch  a file is not the one that was signed

The signature is checked before the manifest is parsed, so unsigned bytes are
never interpreted. Nothing is written to disk and nothing is extracted here:
installing a verified package is a separate step (installer.py).

Versions are MAJOR.MINOR.PATCH. A unit deployed over SSH has a VERSION file of
"<commit> <date>", which counts as 0.0.0 so that the first package always
applies (give that release min_version 0.0.0). An install by package writes
"<version> <commit> <date>", and the first word is the version.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import zipfile
import zlib
from dataclasses import dataclass
from typing import BinaryIO

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

FORMAT = 1
PRODUCT = "authenticav-controller"
MANIFEST_NAME = "manifest.json"
SIGNATURE_NAME = "manifest.sig"
PAYLOAD_NAME = "controller.tar.gz"

MAX_PACKAGE_BYTES = 32 * 1024 * 1024    # the ZIP as received
MAX_UNPACKED_BYTES = 64 * 1024 * 1024   # everything in it, as declared
MAX_FILES = 200
MAX_MANIFEST_BYTES = 64 * 1024
MAX_SIGNATURE_BYTES = 1024
MAX_NAME_LEN = 200
MAX_NOTES_LEN = 2000
_CHUNK = 64 * 1024

Version = tuple[int, int, int]

_VERSION_RE = re.compile(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_ALLOWED_COMPRESSION = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
# Zip reading errors that mean "this file is damaged", not "the code is wrong".
_DAMAGED = (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError)


class PackageError(Exception):
    """The package must not be installed. `code` is for the app, `detail` for the log."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class FileEntry:
    sha256: str
    size: int


@dataclass(frozen=True)
class Manifest:
    format: int
    product: str
    version: str
    min_version: str
    built: str
    commit: str
    notes: str
    files: dict[str, FileEntry]


def parse_version(text: str) -> Version:
    """'1.4.0' -> (1, 4, 0). Anything else, including '1.4' or '1.4.0-rc1', is refused."""
    match = _VERSION_RE.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        raise ValueError(f"not a MAJOR.MINOR.PATCH version: {str(text)[:40]!r}")
    return int(match[1]), int(match[2]), int(match[3])


def installed_version(version_file_text: str | None) -> Version:
    """The version a unit runs, from its VERSION file.

    The first word counts, so both "1.4.0" and "1.4.0 a99b316 2026-11-27" work.
    No file, or the old "<commit> <date>" form, is 0.0.0.
    """
    words = (version_file_text or "").split()
    if words:
        try:
            return parse_version(words[0])
        except ValueError:
            pass
    return (0, 0, 0)


def load_public_key(text: str | bytes) -> Ed25519PublicKey:
    """The trusted key: base64 of the raw 32 bytes (what `make_firmware keygen` writes)."""
    data = text.encode() if isinstance(text, str) else text
    try:
        raw = base64.b64decode(data.strip(), validate=True)
    except ValueError as exc:
        raise ValueError("the public key is not base64") from exc
    if len(raw) != 32:
        raise ValueError(f"an Ed25519 public key is 32 bytes, this is {len(raw)}")
    return Ed25519PublicKey.from_public_bytes(raw)


def verify_package(
    source: str | os.PathLike | BinaryIO,
    public_key: Ed25519PublicKey,
    *,
    current_version: str | None = None,
    allow_same_or_older: bool = False,
) -> Manifest:
    """Check a package end to end and return its manifest, or raise PackageError.

    `source` is a path or an open binary file. `current_version` is the unit's
    VERSION file text. `allow_same_or_older` is for a deliberate reinstall or a
    support-driven downgrade: it skips only the "must be newer" rule, and every
    other check still applies.
    """
    if _source_size(source) > MAX_PACKAGE_BYTES:
        raise PackageError("too_large", f"over {MAX_PACKAGE_BYTES} bytes")
    try:
        archive = zipfile.ZipFile(source)
    except zipfile.BadZipFile as exc:
        raise PackageError("not_zip", str(exc)[:80]) from exc
    with archive:
        try:
            return _verify(archive, public_key, current_version, allow_same_or_older)
        except _DAMAGED as exc:
            raise PackageError("corrupt", f"{type(exc).__name__}: {str(exc)[:80]}") from exc


def _verify(archive, public_key, current_version, allow_same_or_older) -> Manifest:
    entries = _list_entries(archive)

    manifest_info = entries.get(MANIFEST_NAME)
    signature_info = entries.get(SIGNATURE_NAME)
    if manifest_info is None:
        raise PackageError("missing_manifest")
    if signature_info is None:
        raise PackageError("missing_signature")
    if manifest_info.file_size > MAX_MANIFEST_BYTES:
        raise PackageError("bad_manifest", f"{MANIFEST_NAME} is too large")
    if signature_info.file_size > MAX_SIGNATURE_BYTES:
        raise PackageError("bad_signature", f"{SIGNATURE_NAME} is too large")

    manifest_bytes = archive.read(manifest_info)
    _check_signature(public_key, manifest_bytes, archive.read(signature_info))

    manifest = _parse_manifest(manifest_bytes)
    _check_version_rules(manifest, current_version, allow_same_or_older)

    listed = set(manifest.files)
    present = set(entries) - {MANIFEST_NAME, SIGNATURE_NAME}
    for name in sorted(present - listed):
        raise PackageError("file_unlisted", repr(name[:80]))
    for name in sorted(listed - present):
        raise PackageError("file_missing", repr(name[:80]))
    for name in sorted(listed):
        _check_file(archive, entries[name], manifest.files[name], name)
    return manifest


def _source_size(source) -> int:
    if hasattr(source, "seek"):
        position = source.tell()
        source.seek(0, os.SEEK_END)
        size = source.tell()
        source.seek(position)
        return size
    return os.path.getsize(source)


def _safe_name(name: str) -> str:
    parts = name.split("/")
    if (
        not name
        or len(name) > MAX_NAME_LEN
        or "\\" in name
        or "\x00" in name
        or ":" in name
        or name.startswith("/")
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise PackageError("unsafe_path", repr(name[:80]))
    return name


def _list_entries(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    """Every file entry by name, after the checks that need no signature."""
    infos = archive.infolist()
    if len(infos) > MAX_FILES:
        raise PackageError("too_many_files", f"{len(infos)} entries")
    if sum(info.file_size for info in infos) > MAX_UNPACKED_BYTES:
        raise PackageError("too_large", f"unpacks to over {MAX_UNPACKED_BYTES} bytes")
    seen: set[str] = set()
    entries: dict[str, zipfile.ZipInfo] = {}
    for info in infos:
        is_directory = info.filename.endswith("/")
        name = _safe_name(info.filename.rstrip("/") if is_directory else info.filename)
        if name in seen:
            raise PackageError("duplicate_entry", repr(name[:80]))
        seen.add(name)
        if info.flag_bits & 0x1:
            raise PackageError("unsupported_entry", f"{name[:80]!r} is encrypted")
        if stat.S_ISLNK(info.external_attr >> 16):
            raise PackageError("unsupported_entry", f"{name[:80]!r} is a link")
        if not is_directory and info.compress_type not in _ALLOWED_COMPRESSION:
            raise PackageError("unsupported_entry", f"{name[:80]!r} uses compression {info.compress_type}")
        if not is_directory:
            entries[name] = info
    return entries


def _check_signature(public_key: Ed25519PublicKey, manifest_bytes: bytes, signature_text: bytes) -> None:
    try:
        signature = base64.b64decode(signature_text.strip(), validate=True)
    except ValueError as exc:
        raise PackageError("bad_signature", f"{SIGNATURE_NAME} is not base64") from exc
    try:
        public_key.verify(signature, manifest_bytes)
    except InvalidSignature as exc:
        raise PackageError("bad_signature", "not signed by the trusted key") from exc


def _parse_manifest(manifest_bytes: bytes) -> Manifest:
    try:
        raw = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PackageError("bad_manifest", "not JSON") from exc
    if not isinstance(raw, dict):
        raise PackageError("bad_manifest", "not an object")

    format_number = raw.get("format")
    if format_number != FORMAT or isinstance(format_number, bool):
        raise PackageError("unsupported_format", f"format {str(format_number)[:20]}")
    if raw.get("product") != PRODUCT:
        raise PackageError("wrong_product", str(raw.get("product"))[:60])

    version = raw.get("version")
    min_version = raw.get("min_version", "0.0.0")
    for label, value in (("version", version), ("min_version", min_version)):
        try:
            parse_version(value)
        except ValueError as exc:
            raise PackageError("bad_manifest", f"{label}: {exc}") from exc

    built, commit, notes = raw.get("built", ""), raw.get("commit", ""), raw.get("notes", "")
    if not all(isinstance(value, str) for value in (built, commit, notes)):
        raise PackageError("bad_manifest", "built, commit and notes must be text")
    if len(built) > 40 or len(commit) > 40 or len(notes) > MAX_NOTES_LEN:
        raise PackageError("bad_manifest", "built, commit or notes is too long")

    raw_files = raw.get("files")
    if not isinstance(raw_files, dict) or len(raw_files) > MAX_FILES:
        raise PackageError("bad_manifest", "files must be an object")
    files: dict[str, FileEntry] = {}
    total = 0
    for name, item in raw_files.items():
        _safe_name(name)
        if name in (MANIFEST_NAME, SIGNATURE_NAME):
            raise PackageError("bad_manifest", f"{name} cannot list itself")
        sha256 = item.get("sha256") if isinstance(item, dict) else None
        size = item.get("size") if isinstance(item, dict) else None
        if not (isinstance(sha256, str) and _SHA256_RE.fullmatch(sha256)):
            raise PackageError("bad_manifest", f"{name[:80]!r}: sha256 must be 64 lowercase hex")
        if not (isinstance(size, int) and not isinstance(size, bool) and 0 <= size <= MAX_UNPACKED_BYTES):
            raise PackageError("bad_manifest", f"{name[:80]!r}: size must be a whole number of bytes")
        total += size
        files[name] = FileEntry(sha256=sha256, size=size)
    if total > MAX_UNPACKED_BYTES:
        raise PackageError("too_large", f"files add up to over {MAX_UNPACKED_BYTES} bytes")
    if PAYLOAD_NAME not in files:
        raise PackageError("no_payload", f"{PAYLOAD_NAME} is not listed")

    return Manifest(
        format=FORMAT, product=PRODUCT, version=version, min_version=min_version,
        built=built, commit=commit, notes=notes, files=files,
    )


def _check_version_rules(manifest: Manifest, current_version: str | None, allow_same_or_older: bool) -> None:
    current = installed_version(current_version)
    new = parse_version(manifest.version)
    if not allow_same_or_older and new <= current:
        raise PackageError("version_not_newer", f"installed {_text(current)}, package {manifest.version}")
    if current < parse_version(manifest.min_version):
        raise PackageError(
            "too_old", f"installed {_text(current)}, this package needs at least {manifest.min_version}"
        )


def _text(version: Version) -> str:
    return ".".join(str(part) for part in version)


def _check_file(archive: zipfile.ZipFile, info: zipfile.ZipInfo, entry: FileEntry, name: str) -> None:
    if info.file_size != entry.size:
        raise PackageError("size_mismatch", f"{name[:80]!r}: zip says {info.file_size}, manifest {entry.size}")
    digest = hashlib.sha256()
    seen = 0
    with archive.open(info) as handle:
        while True:
            chunk = handle.read(_CHUNK)
            if not chunk:
                break
            seen += len(chunk)
            if seen > entry.size:
                raise PackageError("size_mismatch", f"{name[:80]!r}: longer than {entry.size} bytes")
            digest.update(chunk)
    if seen != entry.size:
        raise PackageError("size_mismatch", f"{name[:80]!r}: {seen} bytes, manifest {entry.size}")
    if digest.hexdigest() != entry.sha256:
        raise PackageError("hash_mismatch", repr(name[:80]))
