"""deploy/make_firmware.py: the script that builds and signs the package the app sends."""
import base64
import io
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sc1_updater.updater import firmware_package as fp
from tools import make_firmware as mf

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def test_a_key_pair_round_trips_and_signs_what_the_unit_trusts():
    private, public = mf.generate_keypair()
    key = mf.load_private_key(private + "\n")

    package = mf.build_package(private_key=key, version="1.0.0", payload=b"code")

    assert fp.verify_package(io.BytesIO(package), fp.load_public_key(public)).version == "1.0.0"
    assert len(base64.b64decode(private)) == 32 and len(base64.b64decode(public)) == 32


@pytest.mark.parametrize("text", ["not base64 !!", base64.b64encode(b"short").decode()])
def test_a_bad_private_key_is_refused(text):
    with pytest.raises(ValueError):
        mf.load_private_key(text)


def test_the_same_inputs_make_the_same_package():
    key = Ed25519PrivateKey.generate()
    args = dict(private_key=key, version="1.0.0", payload=b"code", built="2026-11-27", commit="abc1234")

    assert mf.build_package(**args) == mf.build_package(**args)


def test_wheels_are_listed_under_wheels_and_must_be_plain_whl_names():
    key = Ed25519PrivateKey.generate()

    package = mf.build_package(private_key=key, version="1.0.0", payload=b"code",
                               wheels={"segno-1.6.6-py3-none-any.whl": b"w"})

    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        assert archive.namelist() == [fp.MANIFEST_NAME, fp.SIGNATURE_NAME, fp.PAYLOAD_NAME,
                                      "wheels/segno-1.6.6-py3-none-any.whl"]
    for bad in ("../evil.whl", "sub/dir.whl", "notawheel.txt"):
        with pytest.raises(ValueError):
            mf.build_package(private_key=key, version="1.0.0", payload=b"code", wheels={bad: b"w"})


def test_keygen_writes_both_keys_and_never_overwrites_one(tmp_path, capsys):
    assert mf.main(["keygen", "--out", str(tmp_path / "keys")]) == 0

    private = (tmp_path / "keys" / mf.PRIVATE_KEY_FILE).read_text()
    public = (tmp_path / "keys" / mf.PUBLIC_KEY_FILE).read_text().strip()
    assert capsys.readouterr().out.strip().endswith(public)
    assert mf.load_private_key(private).public_key().public_bytes_raw() == base64.b64decode(public)
    with pytest.raises(SystemExit, match="already exists"):
        mf.main(["keygen", "--out", str(tmp_path / "keys")])
    assert (tmp_path / "keys" / mf.PRIVATE_KEY_FILE).read_text() == private


def test_keygen_refuses_a_folder_inside_the_repository():
    with pytest.raises(SystemExit, match="outside the repository"):
        mf.main(["keygen", "--out", str(mf.REPO / "keys")])
    assert not (mf.REPO / "keys").exists()


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


@pytest.fixture
def controller_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "main.py").write_text("print('hello')\n")
    (repo / "tests" / "test_main.py").write_text("x = 1\n")
    (repo / "requirements.txt").write_text("structlog\n")
    (repo / ".env.example").write_text("JWT_SECRET=changeme\n")
    _git(repo.parent, "init", str(repo))
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "controller")
    return repo


@needs_git
def test_build_then_verify_from_a_commit(controller_repo, tmp_path, capsys):
    keys = tmp_path / "keys"
    mf.main(["keygen", "--out", str(keys)])
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "segno-1.6.6-py3-none-any.whl").write_bytes(b"wheel")
    out = tmp_path / "update-1.2.0.zip"

    code = mf.main(["build", "--private-key", str(keys / mf.PRIVATE_KEY_FILE), "--version", "1.2.0",
                    "--repo", str(controller_repo), "--wheels", str(wheels), "--notes", "First one",
                    "--out", str(out)])

    assert code == 0
    assert "version 1.2.0" in capsys.readouterr().out
    with zipfile.ZipFile(out) as archive:
        with tarfile.open(fileobj=io.BytesIO(archive.read(fp.PAYLOAD_NAME)), mode="r:gz") as tree:
            files = {name for name in tree.getnames() if not name.endswith("/")}
            # The controller only: no tests, no other files, and never the updater.
            assert {name for name in files if tree.getmember(name).isreg()} == {"app/main.py", "requirements.txt"}
    assert mf.main(["verify", str(out), "--public-key", str(keys / mf.PUBLIC_KEY_FILE)]) == 0
    assert "OK: version 1.2.0" in capsys.readouterr().out


@needs_git
def test_verify_says_why_a_package_is_refused(controller_repo, tmp_path, capsys):
    keys, other = tmp_path / "keys", tmp_path / "other"
    mf.main(["keygen", "--out", str(keys)])
    mf.main(["keygen", "--out", str(other)])
    out = tmp_path / "update.zip"
    mf.main(["build", "--private-key", str(keys / mf.PRIVATE_KEY_FILE), "--version", "1.2.0",
             "--repo", str(controller_repo), "--out", str(out)])
    capsys.readouterr()

    assert mf.main(["verify", str(out), "--public-key", str(other / mf.PUBLIC_KEY_FILE)]) == 1
    assert "REFUSED: bad_signature" in capsys.readouterr().out

    assert mf.main(["verify", str(out), "--public-key", str(keys / mf.PUBLIC_KEY_FILE),
                    "--current-version", "1.2.0 abc 2026-11-27"]) == 1
    assert "REFUSED: version_not_newer" in capsys.readouterr().out


@needs_git
def test_a_commit_that_is_not_the_controller_is_not_packaged(tmp_path):
    repo = tmp_path / "other"
    repo.mkdir()
    (repo / "readme.txt").write_text("not the controller\n")
    _git(repo.parent, "init", str(repo))
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "x")

    with pytest.raises(SystemExit, match="not the controller code"):
        mf.code_from_git(repo, "HEAD")
    with pytest.raises(SystemExit, match="git rev-parse"):
        mf.code_from_git(repo, "no-such-commit")
