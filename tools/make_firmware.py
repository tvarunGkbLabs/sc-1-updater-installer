"""Build, sign and check an SC-1 update package (the ZIP the app sends over Bluetooth).

Run on the PC that holds the signing key, never on an SC-1:

    python tools/make_firmware.py keygen --out <folder-outside-any-repo>
    python tools/make_firmware.py build  --repo <authenticav-controller clone> --private-key <key> \\
                                         --version 1.0.0 --out sc1-update-1.0.0.zip
    python tools/make_firmware.py verify sc1-update-1.0.0.zip --public-key <key.pub>

`build` takes the controller code from a COMMIT (default: HEAD) of the controller repository
with `git archive`, so what ships is exactly what was committed. A package holds only the
controller, app/ and requirements.txt: the updater (this project) is never in it. Wheels
(packages the unit may lack, e.g. built for aarch64) go in with --wheels <folder>.

The private key is a secret. `keygen` refuses to overwrite one and never writes inside this
repository: pick a folder outside it. The public key (base64, one line) is what the SC-1 trusts;
see sc1_updater/updater/firmware_package.py for the package layout and every reason a package
is refused.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from sc1_updater.updater import firmware_package as fp  # noqa: E402

_FIXED_TIME = (2020, 1, 1, 0, 0, 0)  # the same inputs give the same ZIP
PRIVATE_KEY_FILE = "update-private.key"
PUBLIC_KEY_FILE = "update-public.key"


def generate_keypair() -> tuple[str, str]:
    """(private, public), each the base64 of the raw 32 bytes."""
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(private).decode(), base64.b64encode(public).decode()


def load_private_key(text: str | bytes) -> Ed25519PrivateKey:
    data = text.encode() if isinstance(text, str) else text
    try:
        raw = base64.b64decode(data.strip(), validate=True)
    except ValueError as exc:
        raise ValueError("the private key is not base64") from exc
    if len(raw) != 32:
        raise ValueError(f"an Ed25519 private key is 32 bytes, this is {len(raw)}")
    return Ed25519PrivateKey.from_private_bytes(raw)


def build_manifest(
    *, version: str, files: dict[str, bytes], min_version: str = "0.0.0",
    commit: str = "", built: str | None = None, notes: str = "",
) -> dict:
    return {
        "format": fp.FORMAT,
        "product": fp.PRODUCT,
        "version": version,
        "min_version": min_version,
        "built": built or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "commit": commit,
        "notes": notes,
        "files": {
            name: {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
            for name, data in sorted(files.items())
        },
    }


def zip_package(private_key: Ed25519PrivateKey, manifest: dict | bytes, files: dict[str, bytes]) -> bytes:
    """Sign `manifest` (the exact bytes) and write the ZIP. Takes any manifest: tests use it to forge bad ones."""
    manifest_bytes = manifest if isinstance(manifest, bytes) else json.dumps(manifest, indent=2, sort_keys=True).encode()
    signature = base64.b64encode(private_key.sign(manifest_bytes))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in [(fp.MANIFEST_NAME, manifest_bytes), (fp.SIGNATURE_NAME, signature), *files.items()]:
            info = zipfile.ZipInfo(name, date_time=_FIXED_TIME)
            info.compress_type = zipfile.ZIP_STORED  # the payload is already compressed
            info.external_attr = 0o644 << 16
            archive.writestr(info, data)
    return out.getvalue()


def build_package(
    *, private_key: Ed25519PrivateKey, version: str, payload: bytes,
    wheels: dict[str, bytes] | None = None, min_version: str = "0.0.0",
    commit: str = "", built: str | None = None, notes: str = "",
) -> bytes:
    """A signed package holding `payload` (controller.tar.gz) and any `wheels` (name -> bytes)."""
    files = {fp.PAYLOAD_NAME: payload}
    for name, data in (wheels or {}).items():
        if "/" in name or not name.endswith(".whl"):
            raise ValueError(f"a wheel is a plain *.whl file name: {name!r}")
        files[f"wheels/{name}"] = data
    manifest = build_manifest(
        version=version, files=files, min_version=min_version, commit=commit, built=built, notes=notes
    )
    return zip_package(private_key, manifest, files)


CONTROLLER_PATHS = ("app", "requirements.txt")  # all a package carries


def code_from_git(repo: Path, commit: str) -> tuple[bytes, str]:
    """(controller.tar.gz of that commit: app/ and requirements.txt only, its short hash).
    Refuses a tree that is not the controller."""
    def git(*args: str) -> bytes:
        done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
        if done.returncode != 0:
            raise SystemExit(f"git {' '.join(args)} failed: {done.stderr.decode(errors='replace').strip()}")
        return done.stdout

    short = git("rev-parse", "--short", commit).decode().strip()
    top = set(git("ls-tree", "--name-only", commit).decode().split())
    for required in CONTROLLER_PATHS:
        if required not in top:
            raise SystemExit(f"commit {short} has no {required}: this is not the controller code")
    tarball = git("archive", "--format=tar.gz", commit, *CONTROLLER_PATHS)
    return tarball, short


def read_wheels(folder: Path | None) -> dict[str, bytes]:
    if folder is None:
        return {}
    return {path.name: path.read_bytes() for path in sorted(folder.glob("*.whl"))}


def _write_secret(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never overwrite a key
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        handle.write(text + "\n")


def _cmd_keygen(args) -> int:
    folder = Path(args.out)
    if REPO in (folder.resolve(), *folder.resolve().parents):
        raise SystemExit("choose a folder outside the repository: the private key must never be committed")
    folder.mkdir(parents=True, exist_ok=True)
    private, public = generate_keypair()
    try:
        _write_secret(folder / PRIVATE_KEY_FILE, private)
    except FileExistsError:
        raise SystemExit(f"{folder / PRIVATE_KEY_FILE} already exists; not overwriting a key")
    (folder / PUBLIC_KEY_FILE).write_text(public + "\n", encoding="ascii")
    print(f"private key (keep it secret, back it up): {folder / PRIVATE_KEY_FILE}")
    print(f"public key  (goes to the SC-1)          : {folder / PUBLIC_KEY_FILE}")
    print(public)
    return 0


def _cmd_build(args) -> int:
    key = load_private_key(Path(args.private_key).read_text(encoding="ascii"))
    payload, short = code_from_git(Path(args.repo), args.commit)
    wheels = read_wheels(Path(args.wheels) if args.wheels else None)
    package = build_package(
        private_key=key, version=args.version, payload=payload, wheels=wheels,
        min_version=args.min_version, commit=short, notes=args.notes,
    )
    # Check what we built with the same code the SC-1 runs, before anyone sends it.
    public = key.public_key()
    manifest = fp.verify_package(io.BytesIO(package), public, allow_same_or_older=True)
    Path(args.out).write_bytes(package)
    print(f"{args.out}: version {manifest.version}, commit {short}, {len(package):,} bytes, "
          f"{len(manifest.files)} files ({len(wheels)} wheels)")
    return 0


def _cmd_verify(args) -> int:
    public = fp.load_public_key(Path(args.public_key).read_text(encoding="ascii"))
    try:
        manifest = fp.verify_package(
            args.package, public, current_version=args.current_version,
            allow_same_or_older=args.current_version is None,
        )
    except fp.PackageError as error:
        print(f"REFUSED: {error}")
        return 1
    print(f"OK: version {manifest.version} (min {manifest.min_version}), commit {manifest.commit}, "
          f"{len(manifest.files)} files")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)

    keygen = commands.add_parser("keygen", help="make a signing key pair")
    keygen.add_argument("--out", required=True, help="folder for the key files (outside the repo)")
    keygen.set_defaults(run=_cmd_keygen)

    build = commands.add_parser("build", help="build and sign a package from a commit")
    build.add_argument("--private-key", required=True)
    build.add_argument("--version", required=True, help="MAJOR.MINOR.PATCH, newer than what units run")
    build.add_argument("--out", required=True)
    build.add_argument("--commit", default="HEAD")
    build.add_argument("--repo", required=True, help="a clone of authenticav-controller")
    build.add_argument("--min-version", default="0.0.0", help="units older than this refuse the package")
    build.add_argument("--notes", default="", help="release notes shown to the person updating")
    build.add_argument("--wheels", help="folder of *.whl to include")
    build.set_defaults(run=_cmd_build)

    verify = commands.add_parser("verify", help="check a package the way an SC-1 does")
    verify.add_argument("package")
    verify.add_argument("--public-key", required=True)
    verify.add_argument("--current-version", help="the unit's VERSION text; without it the version rule is skipped")
    verify.set_defaults(run=_cmd_verify)

    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
