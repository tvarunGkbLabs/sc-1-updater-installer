"""The update package: what the SC-1 accepts, and every way it must refuse one."""
import base64
import io
import stat
import sys
import warnings
import zipfile

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sc1_updater.updater import firmware_package as fp
from sc1_updater.updater.firmware_package import PackageError, installed_version, parse_version, verify_package
from tools.make_firmware import build_manifest, build_package, generate_keypair, zip_package

PAYLOAD = b"code" * 100


@pytest.fixture
def key():
    return Ed25519PrivateKey.generate()


def good(key, version="1.1.0", **kwargs) -> bytes:
    return build_package(private_key=key, version=version, payload=PAYLOAD, **kwargs)


def check(data: bytes, key, **kwargs):
    return verify_package(io.BytesIO(data), key.public_key(), **kwargs)


def refused(data: bytes, key, code: str, **kwargs) -> PackageError:
    with pytest.raises(PackageError) as caught:
        check(data, key, **kwargs)
    assert caught.value.code == code, caught.value
    return caught.value


def members(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {info.filename: archive.read(info) for info in archive.infolist()}


def rezip(entries) -> bytes:
    """A ZIP of (name-or-ZipInfo, bytes) pairs, written as given (a name is not cleaned up)."""
    out = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warns about duplicate names; that is what we test
        with zipfile.ZipFile(out, "w") as archive:
            for name, data in entries:
                if isinstance(name, str):
                    info = zipfile.ZipInfo("placeholder")
                    info.filename = name  # ZipInfo() would tidy "\\" and NUL away
                else:
                    info = name
                info.compress_type = zipfile.ZIP_STORED
                archive.writestr(info, data)
    return out.getvalue()


def forged(key, mutate=None, files=None) -> bytes:
    """A correctly signed package whose manifest `mutate` has changed."""
    files = files if files is not None else {fp.PAYLOAD_NAME: PAYLOAD}
    manifest = build_manifest(version="1.1.0", files=files)
    if mutate:
        mutate(manifest)
    return zip_package(key, manifest, files)


# --- a good package -------------------------------------------------------------------------

def test_a_good_package_is_accepted_and_its_manifest_returned(key):
    manifest = check(good(key, notes="Faster scans", commit="c113330", min_version="1.0.0"), key,
                     current_version="1.0.0")

    assert (manifest.version, manifest.min_version, manifest.commit, manifest.notes) == (
        "1.1.0", "1.0.0", "c113330", "Faster scans")
    assert list(manifest.files) == [fp.PAYLOAD_NAME]
    assert manifest.files[fp.PAYLOAD_NAME].size == len(PAYLOAD)


def test_it_reads_a_path_as_well_as_an_open_file(key, tmp_path):
    path = tmp_path / "update.zip"
    path.write_bytes(good(key, wheels={"segno-1.6.6-py3-none-any.whl": b"wheel"}))

    manifest = verify_package(path, key.public_key())

    assert set(manifest.files) == {fp.PAYLOAD_NAME, "wheels/segno-1.6.6-py3-none-any.whl"}


def test_folder_entries_are_ignored(key):
    entries = list(members(good(key)).items())
    entries.insert(2, ("wheels/", b""))

    assert check(rezip(entries), key).version == "1.1.0"


# --- who signed it, and was it touched ------------------------------------------------------

def test_a_package_signed_by_another_key_is_refused(key):
    refused(good(Ed25519PrivateKey.generate()), key, "bad_signature")


def test_an_edited_manifest_is_refused(key):
    parts = members(good(key))
    parts[fp.MANIFEST_NAME] = parts[fp.MANIFEST_NAME].replace(b"1.1.0", b"9.9.9")

    refused(rezip(parts.items()), key, "bad_signature")


def test_a_signature_that_is_not_base64_is_refused(key):
    parts = members(good(key))
    parts[fp.SIGNATURE_NAME] = b"!!! not base64 !!!"

    refused(rezip(parts.items()), key, "bad_signature")


def test_the_signature_is_checked_before_the_manifest_is_read(key):
    # Garbage signed by a stranger must be "not signed", never "not JSON": unsigned bytes are not parsed.
    stranger = Ed25519PrivateKey.generate()
    data = zip_package(stranger, b"{ not json", {fp.PAYLOAD_NAME: PAYLOAD})

    refused(data, key, "bad_signature")


def test_a_payload_changed_after_signing_is_refused(key):
    parts = members(good(key))
    parts[fp.PAYLOAD_NAME] = b"evil" * 100  # same size, valid ZIP, not what was signed

    refused(rezip(parts.items()), key, "hash_mismatch")


def test_a_file_of_another_size_than_signed_is_refused(key):
    data = forged(key, lambda m: m["files"][fp.PAYLOAD_NAME].update(size=10))

    refused(data, key, "size_mismatch")


def test_bytes_damaged_inside_the_zip_are_reported_as_a_damaged_file(key):
    data = good(key)
    damaged = data.replace(PAYLOAD, b"c0de" + PAYLOAD[4:], 1)  # the ZIP's own checksum no longer matches

    refused(damaged, key, "corrupt")


def test_a_file_the_manifest_does_not_list_is_refused(key):
    parts = members(good(key))
    parts["wheels/extra.whl"] = b"smuggled"

    refused(rezip(parts.items()), key, "file_unlisted")


def test_a_listed_file_that_is_missing_is_refused(key):
    data = forged(key, files={fp.PAYLOAD_NAME: PAYLOAD, "wheels/a.whl": b"w"})
    parts = members(data)
    del parts["wheels/a.whl"]

    refused(rezip(parts.items()), key, "file_missing")


def test_missing_manifest_or_signature_is_refused(key):
    parts = members(good(key))

    refused(rezip([(n, d) for n, d in parts.items() if n != fp.MANIFEST_NAME]), key, "missing_manifest")
    refused(rezip([(n, d) for n, d in parts.items() if n != fp.SIGNATURE_NAME]), key, "missing_signature")


# --- what is not a package ------------------------------------------------------------------

def test_a_file_that_is_not_a_zip_is_refused(key):
    refused(b"this is not a zip file at all", key, "not_zip")
    refused(good(key)[:60], key, "not_zip")  # cut off: the end of the ZIP is gone


def test_a_package_over_the_size_limit_is_refused(key, monkeypatch):
    monkeypatch.setattr(fp, "MAX_PACKAGE_BYTES", 100)

    refused(good(key), key, "too_large")


def test_a_package_that_unpacks_to_too_much_is_refused(key, monkeypatch):
    monkeypatch.setattr(fp, "MAX_UNPACKED_BYTES", len(PAYLOAD) - 1)

    refused(good(key), key, "too_large")


def test_too_many_entries_are_refused(key, monkeypatch):
    monkeypatch.setattr(fp, "MAX_FILES", 3)

    refused(good(key, wheels={"a.whl": b"w"}), key, "too_many_files")  # manifest, sig, payload, wheel


def test_an_oversized_manifest_is_refused(key, monkeypatch):
    monkeypatch.setattr(fp, "MAX_MANIFEST_BYTES", 20)

    refused(good(key), key, "bad_manifest")


@pytest.mark.parametrize("name", [
    "../evil.py", "wheels/../../evil.py", "/etc/passwd", "C:evil.whl", "a//b", "./a", "",
])
def test_names_that_could_leave_the_folder_are_refused(key, name):
    parts = list(members(good(key)).items()) + [(name, b"x")]

    refused(rezip(parts), key, "unsafe_path")


@pytest.mark.parametrize("name", ["wheels\\evil.whl", "nul\x00byte"])
def test_a_backslash_or_a_null_byte_in_a_name_is_refused(key, name):
    # The SC-1 (Linux) sees the name as written and says unsafe_path. Python's zipfile on
    # Windows tidies such a name while reading it, so there the entry is simply not listed.
    parts = list(members(good(key)).items()) + [(name, b"x")]

    refused(rezip(parts), key, "file_unlisted" if sys.platform == "win32" else "unsafe_path")


def test_two_entries_with_one_name_are_refused(key):
    parts = list(members(good(key)).items())
    parts.append((fp.PAYLOAD_NAME, b"a second payload"))

    refused(rezip(parts), key, "duplicate_entry")


def test_a_file_and_a_folder_with_one_name_are_refused(key):
    parts = list(members(good(key)).items()) + [("wheels", b"x"), ("wheels/", b"")]

    refused(rezip(parts), key, "duplicate_entry")


def test_a_symbolic_link_is_refused(key):
    link = zipfile.ZipInfo("wheels/link.whl")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    parts = list(members(good(key)).items()) + [(link, b"/etc/passwd")]

    refused(rezip(parts), key, "unsupported_entry")


def test_an_encrypted_entry_is_refused(key):
    parts = list(members(good(key)).items()) + [("wheels/locked.whl", b"x")]
    # zipfile clears the flag when writing, so set "encrypted" in the central directory afterwards.
    data = bytearray(rezip(parts))
    name = b"wheels/locked.whl"
    at = data.find(b"PK\x01\x02")
    while at != -1:
        if bytes(data[at + 46:at + 46 + len(name)]) == name:
            data[at + 8] |= 0x1
        at = data.find(b"PK\x01\x02", at + 4)

    refused(bytes(data), key, "unsupported_entry")


def test_an_unusual_compression_is_refused(key):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_BZIP2) as archive:
        for name, data in members(good(key)).items():
            archive.writestr(name, data)

    refused(out.getvalue(), key, "unsupported_entry")


# --- what the manifest says -----------------------------------------------------------------

def test_a_newer_package_format_is_refused(key):
    refused(forged(key, lambda m: m.update(format=2)), key, "unsupported_format")
    refused(forged(key, lambda m: m.update(format=True)), key, "unsupported_format")  # True == 1 in Python


def test_a_package_for_another_product_is_refused(key):
    refused(forged(key, lambda m: m.update(product="something-else")), key, "wrong_product")


def test_a_package_without_the_controller_code_is_refused(key):
    data = forged(key, files={"wheels/a.whl": b"w"})

    refused(data, key, "no_payload")


@pytest.mark.parametrize("mutate", [
    lambda m: m.update(version="1.4"),
    lambda m: m.update(version="1.4.0-rc1"),
    lambda m: m.update(version=140),
    lambda m: m.update(min_version="soon"),
    lambda m: m.update(notes=["a list"]),
    lambda m: m.update(notes="x" * (fp.MAX_NOTES_LEN + 1)),
    lambda m: m.update(commit="x" * 41),
    lambda m: m.update(files=["controller.tar.gz"]),
    lambda m: m["files"][fp.PAYLOAD_NAME].update(sha256="ABC"),
    lambda m: m["files"][fp.PAYLOAD_NAME].update(sha256="A" * 64),
    lambda m: m["files"][fp.PAYLOAD_NAME].update(size=-1),
    lambda m: m["files"][fp.PAYLOAD_NAME].update(size=True),
    lambda m: m["files"][fp.PAYLOAD_NAME].update(size="400"),
    lambda m: m["files"].update({fp.MANIFEST_NAME: {"sha256": "a" * 64, "size": 1}}),
], ids=["short-version", "pre-release", "int-version", "bad-min", "notes-list", "long-notes",
        "long-commit", "files-list", "sha-short", "sha-upper", "size-negative", "size-bool",
        "size-text", "lists-itself"])
def test_a_signed_manifest_that_is_not_well_formed_is_refused(key, mutate):
    refused(forged(key, mutate), key, "bad_manifest")


def test_a_manifest_that_is_not_an_object_is_refused(key):
    refused(zip_package(key, b"[1, 2, 3]", {fp.PAYLOAD_NAME: PAYLOAD}), key, "bad_manifest")
    refused(zip_package(key, b"\xff\xfe not utf-8", {fp.PAYLOAD_NAME: PAYLOAD}), key, "bad_manifest")


def test_a_manifest_naming_an_unsafe_file_is_refused(key):
    data = forged(key, files={fp.PAYLOAD_NAME: PAYLOAD, "../evil.whl": b"w"})

    refused(data, key, "unsafe_path")


# --- versions -------------------------------------------------------------------------------

def test_only_a_newer_package_is_accepted(key):
    assert check(good(key, "1.1.0"), key, current_version="1.0.9").version == "1.1.0"
    assert check(good(key, "2.0.0"), key, current_version="1.99.99").version == "2.0.0"
    assert check(good(key, "1.10.0"), key, current_version="1.9.0").version == "1.10.0"  # numbers, not text

    refused(good(key, "1.1.0"), key, "version_not_newer", current_version="1.1.0")
    refused(good(key, "1.1.0"), key, "version_not_newer", current_version="1.2.0")


def test_a_deliberate_reinstall_or_downgrade_is_allowed_only_when_asked(key):
    data = good(key, "1.0.0")

    assert check(data, key, current_version="1.0.0", allow_same_or_older=True).version == "1.0.0"
    assert check(data, key, current_version="2.0.0", allow_same_or_older=True).version == "1.0.0"


def test_allow_same_or_older_skips_nothing_else(key):
    stranger = Ed25519PrivateKey.generate()

    refused(good(stranger, "1.0.0"), key, "bad_signature", current_version="2.0.0", allow_same_or_older=True)


def test_a_unit_below_min_version_must_take_the_steps_in_between(key):
    data = good(key, "3.0.0", min_version="2.0.0")

    refused(data, key, "too_old", current_version="1.5.0")
    assert check(data, key, current_version="2.0.0").version == "3.0.0"


def test_a_unit_deployed_over_ssh_counts_as_0_0_0(key):
    # deploy-sc1.sh writes "<commit> <date>": no version, so the first package always applies.
    assert check(good(key, "0.0.1"), key, current_version="c113330 2026-11-23").version == "0.0.1"
    assert check(good(key, "0.0.1"), key, current_version=None).version == "0.0.1"
    assert check(good(key, "0.0.1"), key, current_version="").version == "0.0.1"


def test_the_installed_version_is_the_first_word_of_the_version_file():
    assert installed_version("1.4.0") == (1, 4, 0)
    assert installed_version("1.4.0 a99b316 2026-11-27\n") == (1, 4, 0)
    assert installed_version("a99b316 2026-10-15") == (0, 0, 0)
    assert installed_version("1.4 a99b316") == (0, 0, 0)
    assert installed_version(None) == (0, 0, 0)


def test_parse_version_is_strict():
    assert parse_version("10.20.30") == (10, 20, 30)
    for bad in ("1.4", "1.4.0.1", "v1.4.0", "1.4.x", "", " 1.4.0", "1.4.0\n", "1234567.0.0", None, 1.4):
        with pytest.raises(ValueError):
            parse_version(bad)


# --- the trusted key ------------------------------------------------------------------------

def test_the_public_key_loads_from_its_base64_text():
    private, public = generate_keypair()
    signer = Ed25519PrivateKey.from_private_bytes(base64.b64decode(private))

    trusted = fp.load_public_key(public + "\n")

    assert verify_package(io.BytesIO(good(signer)), trusted).version == "1.1.0"


@pytest.mark.parametrize("text", ["not base64 !!", base64.b64encode(b"short").decode(), ""])
def test_a_bad_public_key_is_refused(text):
    with pytest.raises(ValueError):
        fp.load_public_key(text)


def test_package_error_carries_a_code_for_the_app_and_detail_for_the_log():
    error = PackageError("hash_mismatch", "'controller.tar.gz'")

    assert error.code == "hash_mismatch"
    assert error.detail == "'controller.tar.gz'"
    assert str(error) == "hash_mismatch: 'controller.tar.gz'"
    assert str(PackageError("not_zip")) == "not_zip"
