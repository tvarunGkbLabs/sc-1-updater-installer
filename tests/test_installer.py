"""The installer: what a good update does, and that every failure leaves a working SC-1.

The controller runs whatever `app` links to (releases/<version>/app). This Windows test machine
cannot make symbolic links, so the tests use CopyLinks: `app` is a copy of the release it points
to and the target is remembered. The real Links class is tested on its own where links work.
"""
import base64
import collections
import dataclasses
import io
import json
import os
import shutil
import tarfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sc1_updater.updater import installer as inst
from sc1_updater.updater.installer import Installer, Layout, Links
from tools.make_firmware import build_package


def tarball(files: dict[str, bytes | str], extra=()) -> bytes:
    """controller.tar.gz as make_firmware builds it: app/ and requirements.txt under their own names."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tree:
        for name, data in files.items():
            body = data.encode() if isinstance(data, str) else data
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tree.addfile(info, io.BytesIO(body))
        for info in extra:
            tree.addfile(info)
    return out.getvalue()


NEW_CODE = {
    "app/main.py": "new app\n",
    "app/extra.py": "a file the old code had not\n",
    "requirements.txt": "new reqs\n",
}


class CopyLinks:
    """A stand-in for symbolic links: `app` is a copy of the release it points to."""

    def __init__(self) -> None:
        self.targets: dict[Path, str] = {}
        self.fail_next_point = False

    def target(self, path) -> str | None:
        return self.targets.get(Path(path))

    def point(self, path, target: str) -> None:
        if self.fail_next_point:
            self.fail_next_point = False
            raise OSError("disk full")
        path = Path(path)
        if path.exists():
            shutil.rmtree(path)
        shutil.copytree(path.parent / target, path)
        self.targets[path] = target

    def remove(self, path) -> None:
        path = Path(path)
        if path in self.targets:
            shutil.rmtree(path, ignore_errors=True)
            del self.targets[path]


class Fixture:
    """A unit deployed before releases existed: app/ is a plain folder."""

    def __init__(self, tmp_path: Path):
        self.root = tmp_path
        self.app = tmp_path / "unit"
        (self.app / "app").mkdir(parents=True)
        (self.app / "app" / "main.py").write_text("old app\n")
        (self.app / "app" / "only_old.py").write_text("only the old code has this\n")
        (self.app / "requirements.txt").write_text("old reqs\n")
        (self.app / ".env").write_text("SECRET=keep-me\n")
        (self.app / "VERSION").write_text("c113330 2026-11-23\n")
        # What comes with the unit, not with a package: data/ and the controller's own Python.
        (self.app / "data").mkdir()
        self.python = self.app / ".venv" / "bin" / "python"
        self.python.parent.mkdir(parents=True)
        self.python.write_text("#!/not run in tests\n")
        self.layout = Layout(
            app_dir=self.app, state_dir=tmp_path / "state", stage_dir=tmp_path / "stage",
            public_key_file=tmp_path / "key.pub", python=self.python,
        )
        self.links = CopyLinks()
        self.key = Ed25519PrivateKey.generate()
        self.public = base64.b64encode(self.key.public_key().public_bytes_raw()).decode()
        self.calls: list[list[str]] = []
        self.timeouts: dict[tuple, float] = {}  # the longest a command was given, by its first two words
        self.fail = lambda argv, kwargs: False  # make a command fail
        self.health: list = [True]  # answers, in order (True, or the /health body); the last one repeats
        self.clock = [0.0]

    def run(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.timeouts[tuple(argv[:2])] = kwargs.get("timeout")
        if self.fail(argv, kwargs):
            return 1, "boom"
        return 0, ""

    def healthy(self, url):
        return self.health.pop(0) if len(self.health) > 1 else self.health[0]

    def sleep(self, seconds):
        self.clock[0] += seconds

    def installer(self, **kwargs) -> Installer:
        return Installer(
            self.layout, self.key.public_key(), run=self.run, healthy=self.healthy,
            sleep=self.sleep, clock=lambda: self.clock[0], health_timeout=6, links=self.links, **kwargs,
        )

    def package(self, version="1.1.0", code=None, wheels=None, key=None, **kwargs) -> Path:
        data = build_package(
            private_key=key or self.key, version=version,
            payload=tarball(NEW_CODE if code is None else code), wheels=wheels, commit="abc1234", **kwargs,
        )
        path = self.root / f"update-{version}.zip"
        path.write_bytes(data)
        return path

    def text(self, relative: str) -> str:
        return (self.app / relative).read_text()

    @property
    def linked(self) -> str | None:
        return self.links.target(self.app / "app")

    @property
    def releases(self) -> list[str]:
        folder = self.app / "releases"
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    @property
    def restarts(self) -> int:
        return sum(1 for c in self.calls if c[:2] == ["systemctl", "restart"])

    def untouched(self) -> bool:
        """The legacy unit as it was: its plain app/ folder runs, nothing else was made."""
        return (self.linked is None and self.text("app/main.py") == "old app\n"
                and (self.app / "app" / "only_old.py").exists()
                and self.text("requirements.txt") == "old reqs\n"
                and self.text("VERSION") == "c113330 2026-11-23\n"
                and self.releases == [])


@pytest.fixture
def unit(tmp_path):
    return Fixture(tmp_path)


def make_fresh(unit) -> None:
    """A new SC-1: the updater is installed, the controller code is not (yet)."""
    shutil.rmtree(unit.app / "app")
    (unit.app / "VERSION").unlink()


# --- a good update --------------------------------------------------------------------------

def test_a_good_update_becomes_a_release_of_its_own_and_runs(unit):
    result = unit.installer().install(unit.package())

    assert (result.state, result.target, result.version, result.error) == ("done", "1.1.0", "1.1.0", None)
    assert unit.linked == "releases/1.1.0/app"
    assert unit.text("app/main.py") == "new app\n"
    assert unit.text("app/extra.py") == "a file the old code had not\n"
    assert not (unit.app / "app" / "only_old.py").exists()  # a release is the package, not a merge
    assert unit.text("releases/1.1.0/requirements.txt") == "new reqs\n"
    assert unit.text("requirements.txt") == "new reqs\n"
    assert unit.text("VERSION").startswith("1.1.0 abc1234 ")


def test_the_code_from_before_releases_is_kept_as_the_previous_release(unit):
    unit.installer().install(unit.package())

    (legacy,) = [name for name in unit.releases if name.startswith("legacy-")]
    assert unit.text(f"releases/{legacy}/app/only_old.py") == "only the old code has this\n"
    assert unit.text(f"releases/{legacy}/requirements.txt") == "old reqs\n"


def test_a_new_sc1_with_no_controller_code_gets_it_from_the_package(unit):
    make_fresh(unit)

    result = unit.installer().install(unit.package())

    assert (result.state, result.version) == ("done", "1.1.0")
    assert unit.linked == "releases/1.1.0/app"
    assert unit.text("app/main.py") == "new app\n"
    assert unit.releases == ["1.1.0"]


def test_the_next_update_switches_from_one_release_to_the_next(unit):
    unit.installer().install(unit.package("1.1.0"))

    result = unit.installer().install(unit.package("1.2.0", code={**NEW_CODE, "app/main.py": "1.2 app\n"}))

    assert result.state == "done"
    assert unit.linked == "releases/1.2.0/app"
    assert unit.text("app/main.py") == "1.2 app\n"
    assert unit.text("releases/1.1.0/app/main.py") == "new app\n"  # the previous one is kept


def test_only_the_controller_is_installed_and_the_units_own_files_stay(unit):
    unit.installer().install(unit.package(code={**NEW_CODE, "tests/test_x.py": "x", "ble_setup/__main__.py": "x"}))

    assert sorted(p.name for p in (unit.app / "releases" / "1.1.0").iterdir()) == ["app", "requirements.txt"]
    assert not (unit.app / "tests").exists() and not (unit.app / "ble_setup").exists()
    assert unit.text(".env") == "SECRET=keep-me\n"


def test_the_controller_is_restarted_and_the_result_is_kept_for_the_phone(unit):
    unit.installer().install(unit.package())

    assert ["systemctl", "restart", "authenticav-controller"] in unit.calls
    saved = json.loads((unit.layout.state_dir / "update-result.json").read_text())
    assert saved["state"] == "done" and saved["version"] == "1.1.0"
    assert inst.read_result(unit.layout).state == "done"
    assert not inst.update_in_progress(unit.layout)
    assert not unit.layout.stage_dir.exists() or not list(unit.layout.stage_dir.iterdir())


def test_healthy_means_still_healthy_a_few_seconds_later(unit):
    unit.health = [True, False, False, False, False, True]  # answers once, then dies; the old one answers

    result = unit.installer().install(unit.package())

    assert (result.state, result.error) == ("rolled_back", "health_check_failed")


def test_a_controller_that_crashed_and_was_started_again_is_not_healthy(unit):
    # systemd (Restart=always) starts a crashed controller again and that one answers ok too: only its
    # pid tells the two apart.
    unit.health = [{"status": "ok", "pid": 101}, {"status": "ok", "pid": 202}]

    result = unit.installer().install(unit.package())

    assert (result.state, result.error) == ("rolled_back", "health_check_failed")


def test_the_same_process_answering_twice_is_healthy(unit):
    unit.health = [{"status": "ok", "pid": 101}]

    assert unit.installer().install(unit.package()).state == "done"


def test_the_restart_is_given_longer_than_a_slow_stop_takes(unit):
    # A unit still on an old service file can take systemd's default 90 s to stop while a live
    # preview is open. Giving up sooner rolled back an update that was fine.
    unit.installer().install(unit.package())

    assert unit.timeouts[("systemctl", "restart")] >= 120


# --- what the unit must have before the first package -----------------------------------------

def _no_venv(unit):
    shutil.rmtree(unit.app / ".venv")


def _no_data(unit):
    shutil.rmtree(unit.app / "data")


def _no_service(unit):
    unit.fail = lambda argv, kwargs: argv[:2] == ["systemctl", "cat"]


def _no_folder(unit):
    shutil.rmtree(unit.app)


@pytest.mark.parametrize("break_it, missing", [
    (_no_venv, ".venv"), (_no_data, "data/"), (_no_service, "authenticav-controller"), (_no_folder, "the folder"),
])
def test_a_unit_without_what_the_controller_runs_on_is_told_so_before_anything_changes(unit, break_it, missing):
    break_it(unit)

    result = unit.installer().install(unit.package())

    assert (result.state, result.error) == ("failed", "controller_not_prepared")
    assert missing in result.detail
    assert unit.restarts == 0
    assert not (unit.app / "releases").exists() and not (unit.app / ".env.new").exists()
    if break_it is not _no_folder:
        assert unit.untouched()


def test_a_new_unit_that_is_not_prepared_is_not_given_a_settings_file(unit):
    make_fresh(unit)
    (unit.app / ".env").unlink()
    _no_venv(unit)

    result = unit.installer().install(unit.package())

    assert result.error == "controller_not_prepared"
    assert not (unit.app / ".env").exists()


def test_a_unit_with_no_venv_has_no_python_to_fall_back_on(tmp_path):
    # The updater's own Python has none of the controller's packages: it must never stand in.
    controller = tmp_path / "authenticav-controller"
    controller.mkdir()

    layout = Layout.from_env({"CONTROLLER_DIR": str(controller), "UPDATE_STATE_DIR": str(tmp_path / "state")})

    assert layout.python == controller / ".venv" / "bin" / "python"


def test_a_windows_build_with_crlf_line_ends_is_made_unix(unit):
    package = unit.package(code={**NEW_CODE, "app/main.py": "line one\r\nline two\r\n"})

    unit.installer().install(package)

    assert (unit.app / "app" / "main.py").read_bytes() == b"line one\nline two\n"


def test_the_next_update_must_be_newer_than_the_one_installed(unit):
    first = unit.installer().install(unit.package("1.1.0"))
    again = unit.installer().install(unit.package("1.1.0"))
    older = unit.installer().install(unit.package("1.0.5"))

    assert first.state == "done"
    assert (again.state, again.error) == ("failed", "version_not_newer")
    assert (older.state, older.error) == ("failed", "version_not_newer")
    assert unit.text("VERSION").startswith("1.1.0 ")
    assert unit.linked == "releases/1.1.0/app"


def test_only_the_last_three_releases_are_kept_and_never_the_running_one(unit):
    for version in ("1.1.0", "1.2.0", "1.3.0", "1.4.0"):
        assert unit.installer().install(unit.package(version)).state == "done"
        unit.clock[0] = 0

    assert unit.releases == ["1.2.0", "1.3.0", "1.4.0"]
    assert unit.linked == "releases/1.4.0/app"


def test_which_releases_are_old_is_decided_by_version_not_by_file_time(unit):
    # An SC-1 with no clock sets a wrong one: the newest release can carry the oldest time.
    for step, version in enumerate(("1.1.0", "1.2.0", "1.3.0", "1.4.0")):
        assert unit.installer().install(unit.package(version)).state == "done"
        for folder in (unit.app / "releases").iterdir():
            moment = 2_000_000 - step * 10_000  # each release made later gets an EARLIER time
            os.utime(folder, (moment, moment))
        unit.clock[0] = 0

    assert unit.releases == ["1.2.0", "1.3.0", "1.4.0"]


def test_a_release_a_power_cut_left_half_made_is_cleaned_up(unit):
    unit.installer().install(unit.package("1.1.0"))
    (unit.app / "releases" / "1.2.0.tmp" / "app").mkdir(parents=True)

    unit.installer().install(unit.package("1.3.0"))

    assert not any(name.endswith(".tmp") for name in unit.releases)


def test_everything_is_written_out_before_the_marker_and_again_before_it_goes(unit, monkeypatch):
    # ext4 holds new files in memory for up to about 30 s: without a sync a power cut right after
    # "Update successful" could leave the new code as empty files with the marker already gone.
    seen = []
    monkeypatch.setattr(inst.os, "sync", lambda: seen.append(unit.layout.marker.exists()), raising=False)

    assert unit.installer().install(unit.package()).state == "done"

    assert seen[0] is False  # the release is on disk before the marker is written
    assert seen[-1] is True  # and the switch is on disk before the marker is removed


def test_a_version_file_that_cannot_be_rewritten_at_the_end_does_not_leave_the_marker(unit, monkeypatch):
    original = Installer._write_version
    calls = []

    def write_version(self, text):
        calls.append(text)
        if len(calls) == 2:  # the first is the switch itself, the second is the final rewrite
            raise OSError(28, "No space left on device")
        return original(self, text)
    monkeypatch.setattr(Installer, "_write_version", write_version)

    result = unit.installer().install(unit.package())

    assert result.state == "done"
    assert not inst.update_in_progress(unit.layout)  # a marker left behind would block every later update


# --- a package that must not be installed ---------------------------------------------------

def test_a_package_not_signed_by_us_changes_nothing(unit):
    result = unit.installer().install(unit.package(key=Ed25519PrivateKey.generate()))

    assert (result.state, result.error) == ("failed", "bad_signature")
    assert unit.untouched() and unit.restarts == 0


def test_a_package_that_cannot_wait_for_an_earlier_one_is_refused(unit):
    result = unit.installer().install(unit.package("3.0.0", min_version="2.0.0"))

    assert (result.state, result.error) == ("failed", "too_old")
    assert unit.untouched()


@pytest.mark.parametrize("name", ["../evil.py", "/etc/passwd", "app/../../evil.py"])
def test_a_name_that_leaves_the_folder_is_refused(unit, name):
    result = unit.installer().install(unit.package(code={**NEW_CODE, name: "x"}))

    assert (result.state, result.error) == ("failed", "unpack_failed")
    assert unit.untouched() and not (unit.root / "evil.py").exists()


def test_a_link_inside_the_code_is_refused(unit):
    link = tarfile.TarInfo("app/link.py")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    package = build_package(private_key=unit.key, version="1.1.0", payload=tarball(NEW_CODE, extra=[link]))
    path = unit.root / "linked.zip"
    path.write_bytes(package)

    result = unit.installer().install(path)

    assert (result.state, result.error) == ("failed", "unpack_failed")
    assert unit.untouched()


@pytest.mark.parametrize("code", [
    {"requirements.txt": "x"},
    {"app/main.py": "x"},
], ids=["no-app", "no-requirements"])
def test_code_that_is_not_the_controller_is_refused(unit, code):
    result = unit.installer().install(unit.package(code=code))

    assert (result.state, result.error) == ("failed", "unpack_failed")
    assert unit.untouched()


def test_a_file_changed_after_it_was_checked_is_caught_again_at_unpacking(unit, monkeypatch):
    original = unit.package()
    other = unit.package("1.1.1", code={"app/main.py": "evil\n", "requirements.txt": "x"})
    real_verify = inst.fp.verify_package

    def verify_then_swap(source, key, **kwargs):
        manifest = real_verify(original, key, **kwargs)
        shutil.copy(other, original)  # someone replaces the file after it was verified
        return manifest

    monkeypatch.setattr(inst.fp, "verify_package", verify_then_swap)

    result = unit.installer().install(original)

    assert (result.state, result.error) == ("failed", "hash_mismatch")
    assert unit.untouched()


def test_a_unit_without_space_for_it_is_left_alone(unit, monkeypatch):
    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(inst.shutil, "disk_usage", lambda path: usage(100 << 20, 99 << 20, 1 << 20))

    result = unit.installer().install(unit.package())

    assert (result.state, result.error) == ("failed", "no_space")
    assert unit.untouched() and unit.restarts == 0


def test_an_update_that_is_already_running_is_not_started_twice(unit):
    unit.layout.state_dir.mkdir(parents=True)
    unit.layout.marker.write_text("{}")

    result = unit.installer().install(unit.package())

    assert (result.state, result.error) == ("failed", "busy")
    assert unit.untouched()


# --- new code that does not work ------------------------------------------------------------

def test_new_code_that_will_not_load_with_this_units_settings_is_never_installed(unit):
    unit.fail = lambda argv, kwargs: argv[1:2] == ["-c"]

    result = unit.installer().install(unit.package())

    assert (result.state, result.error) == ("failed", "new_code_rejected")
    assert unit.untouched() and unit.restarts == 0
    assert not inst.update_in_progress(unit.layout)


def test_the_load_check_runs_with_the_units_own_env_which_is_not_left_behind(unit):
    seen = {}

    def run(argv, **kwargs):
        if argv[1:2] == ["-c"]:
            seen["env"] = (Path(kwargs["cwd"]) / ".env").read_text()
            seen["check"] = argv[2]
        return 0, ""

    unit.run = run
    unit.installer().install(unit.package())

    assert seen["env"] == "SECRET=keep-me\n"
    assert "import app.main" in seen["check"]
    assert not list(unit.root.rglob("stage/**/.env"))


def test_new_code_that_starts_badly_is_replaced_by_the_previous_release(unit):
    # 6 s at one check every 2 s is 4 checks: the new code fails all of them, the old code answers.
    unit.health = [False, False, False, False, True]

    result = unit.installer().install(unit.package())

    assert (result.state, result.error, result.version, result.target) == (
        "rolled_back", "health_check_failed", None, "1.1.0")
    assert unit.linked.startswith("releases/legacy-")
    assert unit.text("app/main.py") == "old app\n" and (unit.app / "app" / "only_old.py").exists()
    assert unit.text("VERSION") == "c113330 2026-11-23\n"
    assert unit.text("requirements.txt") == "old reqs\n"
    assert "1.1.0" not in unit.releases  # the release that did not run is gone
    assert unit.restarts == 2
    assert not inst.update_in_progress(unit.layout)


def test_a_bad_release_after_a_good_one_goes_back_to_the_good_one(unit):
    unit.installer().install(unit.package("1.1.0"))
    unit.health = [False, False, False, False, True]

    result = unit.installer().install(unit.package("1.2.0", code={**NEW_CODE, "app/main.py": "broken\n"}))

    assert (result.state, result.version) == ("rolled_back", "1.1.0")
    assert unit.linked == "releases/1.1.0/app"
    assert unit.text("app/main.py") == "new app\n"
    assert unit.text("VERSION").startswith("1.1.0 ")


def test_the_same_version_can_be_sent_again_after_it_was_rolled_back(unit):
    unit.health = [False, False, False, False, True]
    assert unit.installer().install(unit.package()).state == "rolled_back"
    unit.health = [True]

    assert unit.installer().install(unit.package()).state == "done"


def test_a_failed_first_install_on_a_new_sc1_leaves_it_with_no_code_as_before(unit):
    make_fresh(unit)
    unit.health = [False]

    result = unit.installer().install(unit.package())

    assert (result.state, result.error) == ("failed", "health_check_failed")
    assert "no controller code before" in result.detail
    assert not (unit.app / "app").exists() and unit.linked is None
    assert not (unit.app / "VERSION").exists()  # so the same package can be sent again
    assert unit.releases == []
    assert ["systemctl", "stop", "authenticav-controller"] in unit.calls
    assert not inst.update_in_progress(unit.layout)


def test_a_controller_that_cannot_be_restarted_rolls_back(unit):
    unit.fail = lambda argv, kwargs: argv[:2] == ["systemctl", "restart"] and unit.calls.count(argv) == 1

    result = unit.installer().install(unit.package())

    assert (result.state, result.error) == ("rolled_back", "install_failed")
    assert unit.text("app/main.py") == "old app\n"


def test_a_switch_that_fails_goes_back(unit):
    unit.installer().install(unit.package("1.1.0"))
    unit.links.fail_next_point = True

    result = unit.installer().install(unit.package("1.2.0"))

    assert (result.state, result.error) == ("rolled_back", "install_failed")
    assert unit.linked == "releases/1.1.0/app"


def test_when_the_previous_release_does_not_answer_either_it_says_so(unit):
    unit.health = [False]

    result = unit.installer().install(unit.package())

    assert (result.state, result.error) == ("failed", "rollback_failed")
    assert "does not answer either" in result.detail


# --- packages in the package ----------------------------------------------------------------

def test_packages_in_the_update_are_installed_without_internet(unit):
    unit.installer().install(unit.package(wheels={"segno-1.6.6-py3-none-any.whl": b"w",
                                                  "asyncssh-2.24.1-py3-none-any.whl": b"w"}))

    pip = next(c for c in unit.calls if c[1:3] == ["-m", "pip"])
    assert "--no-index" in pip
    assert "--no-compile" in pip  # no root-owned .pyc files
    assert {"asyncssh>=2.24.1", "segno>=1.6.6"} <= set(pip)


def test_no_pip_is_run_when_the_update_has_no_packages(unit):
    unit.installer().install(unit.package())

    assert not any(c[1:3] == ["-m", "pip"] for c in unit.calls)


def test_packages_that_will_not_install_stop_the_update_before_anything_changes(unit):
    unit.fail = lambda argv, kwargs: argv[1:3] == ["-m", "pip"]

    result = unit.installer().install(unit.package(wheels={"segno-1.6.6-py3-none-any.whl": b"w"}))

    assert (result.state, result.error) == ("failed", "packages_failed")
    assert unit.untouched() and unit.restarts == 0


# --- who owns what --------------------------------------------------------------------------
# The installer runs as root; the code folder belongs to the login user, who runs deploy-sc1.sh.

class Chowns(list):
    def __call__(self, path, uid, gid, *, follow_symlinks=True):
        self.append((Path(path), uid, gid, follow_symlinks))


def owned_by_the_login_user(unit, monkeypatch, python: Path) -> Chowns:
    chowns = Chowns()
    monkeypatch.setattr(inst.os, "chown", chowns, raising=False)  # Windows has no os.chown
    unit.layout = dataclasses.replace(unit.layout, python=python, owner=(1000, 1000))
    return chowns


def test_what_the_installer_writes_belongs_to_the_owner_of_the_code_never_through_a_link(unit, monkeypatch):
    venv = unit.app / ".venv"
    (venv / "lib" / "segno").mkdir(parents=True)
    (venv / "lib" / "segno" / "__init__.py").write_text("")
    chowns = owned_by_the_login_user(unit, monkeypatch, venv / "bin" / "python")

    unit.installer().install(unit.package(wheels={"segno-1.6.6-py3-none-any.whl": b"w"}))

    owned = {path for path, *_ in chowns}
    assert venv / "lib" / "segno" / "__init__.py" in owned
    assert unit.app / "releases" / "1.1.0" / "app" / "main.py" in owned or \
        unit.app / "releases" / "1.1.0.tmp" / "app" / "main.py" in owned
    assert unit.app / "app" in owned and unit.app / "VERSION" in owned
    # bin/python is a link to /usr/bin/python3: following it would give the system's Python away.
    assert all((uid, gid, follow) == (1000, 1000, False) for _, uid, gid, follow in chowns)


def test_a_python_outside_the_code_folder_is_never_given_away(unit, monkeypatch, tmp_path):
    elsewhere = tmp_path / "elsewhere" / "bin" / "python"  # a Layout of any other shape: defence in depth
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_text("not run in tests\n")
    chowns = owned_by_the_login_user(unit, monkeypatch, elsewhere)

    unit.installer().install(unit.package(wheels={"segno-1.6.6-py3-none-any.whl": b"w"}))

    assert chowns
    assert all(unit.app in path.parents for path, *_ in chowns)


# --- the settings file ----------------------------------------------------------------------
# A package never carries a .env: its secrets belong to the unit. A unit that has none gets one with a
# JWT_SECRET of its own (every other setting has a default in the controller's code).

def without_settings(unit) -> None:
    (unit.app / ".env").unlink()


def secret_in(text: str) -> str:
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    return dict(line.split("=", 1) for line in lines)["JWT_SECRET"]


def test_a_unit_with_no_settings_file_gets_one_with_a_secret_of_its_own(unit):
    make_fresh(unit)
    without_settings(unit)

    result = unit.installer().install(unit.package())

    assert result.state == "done"
    secret = secret_in(unit.text(".env"))
    assert len(secret) == 64 and int(secret, 16) >= 0  # 256 random bits, as hex
    assert secret != "changeme" and "changeme" not in unit.text(".env")
    if os.name == "posix":
        assert (unit.app / ".env").stat().st_mode & 0o777 == 0o600  # private to the login user


def test_two_units_never_get_the_same_secret(tmp_path):
    secrets_made = []
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        unit = Fixture(tmp_path / name)
        make_fresh(unit)
        without_settings(unit)
        unit.installer().install(unit.package())
        secrets_made.append(secret_in(unit.text(".env")))

    assert secrets_made[0] != secrets_made[1]


@pytest.mark.parametrize("existing", ["SECRET=keep-me\n", ""], ids=["with settings", "empty"])
def test_a_settings_file_that_exists_is_never_touched_even_if_empty(unit, existing):
    (unit.app / ".env").write_text(existing)

    unit.installer().install(unit.package())

    assert unit.text(".env") == existing


def test_the_new_code_is_checked_with_the_settings_the_unit_will_have(unit):
    make_fresh(unit)
    without_settings(unit)
    seen = {}

    def run(argv, **kwargs):
        if argv[1:2] == ["-c"]:
            seen["env"] = (Path(kwargs["cwd"]) / ".env").read_text()
        return 0, ""

    unit.run = run
    unit.installer().install(unit.package())

    assert secret_in(seen["env"]) == secret_in(unit.text(".env"))


def test_a_refused_update_does_not_leave_a_settings_file_behind(unit):
    make_fresh(unit)
    without_settings(unit)
    unit.fail = lambda argv, kwargs: argv[1:2] == ["-c"]  # the new code does not load

    result = unit.installer().install(unit.package())

    assert (result.state, result.error) == ("failed", "new_code_rejected")
    assert not (unit.app / ".env").exists()


def test_a_first_install_that_is_rolled_back_leaves_no_settings_file(unit):
    make_fresh(unit)
    without_settings(unit)
    unit.health = [False]

    result = unit.installer().install(unit.package())

    assert result.state == "failed" and "no controller code before" in result.detail
    assert not (unit.app / ".env").exists()  # the unit is as it was, with no code and no settings


def test_a_good_first_install_keeps_its_settings_file(unit):
    make_fresh(unit)
    without_settings(unit)

    unit.installer().install(unit.package())
    unit.installer().install(unit.package("1.1.1"))  # the next update leaves it alone

    assert secret_in(unit.text(".env"))


# --- a power cut ----------------------------------------------------------------------------

def cut_after_the_switch(unit, version="1.2.0") -> None:
    """1.1.0 ran; the power went while 1.2.0 was being checked: app already links to 1.2.0."""
    assert unit.installer().install(unit.package("1.1.0")).state == "done"
    package = unit.package(version)
    unit.health = [False]  # the first try "dies" mid-check: keep its state as a power cut would
    installer = unit.installer()
    real_roll_back = installer._roll_back
    installer._roll_back = lambda marker, error: None  # the power went before it could go back
    installer.install(package)
    installer._roll_back = real_roll_back
    assert unit.linked == f"releases/{version}/app" and inst.update_in_progress(unit.layout)


def test_after_a_power_cut_a_new_release_that_answers_is_finished(unit):
    cut_after_the_switch(unit)
    unit.health = [True]

    result = unit.installer().recover()

    assert (result.state, result.version) == ("done", "1.2.0")
    assert unit.linked == "releases/1.2.0/app"
    assert unit.text("VERSION").startswith("1.2.0 ")
    assert not inst.update_in_progress(unit.layout)


def test_after_a_power_cut_a_new_release_that_does_not_answer_is_undone(unit):
    cut_after_the_switch(unit)
    unit.health = [False, False, False, False, False, True]

    result = unit.installer().recover()

    assert (result.state, result.error, result.version) == ("rolled_back", "interrupted", "1.1.0")
    assert unit.linked == "releases/1.1.0/app"
    assert unit.releases.count("1.2.0") == 0
    assert not inst.update_in_progress(unit.layout)


def test_after_a_power_cut_before_the_old_folder_was_moved_it_simply_runs_again(unit):
    # The marker was written, then the power went: app/ is still the plain folder of old.
    unit.layout.state_dir.mkdir(parents=True)
    (unit.app / "releases" / "1.1.0" / "app").mkdir(parents=True)
    unit.layout.marker.write_text(json.dumps({
        "from": "c113330 2026-11-23", "to": "1.1.0", "previous": "releases/legacy-x/app",
        "release": "releases/1.1.0/app", "version_text": "1.1.0 abc1234 2026-12-01"}))

    result = unit.installer().recover()

    assert (result.state, result.error) == ("rolled_back", "interrupted")
    assert unit.untouched()


def test_recover_does_nothing_when_no_update_was_interrupted(unit):
    assert unit.installer().recover() is None
    assert unit.calls == []


def test_recover_leaves_a_running_installer_alone(unit):
    unit.layout.state_dir.mkdir(parents=True)
    unit.layout.marker.write_text("{}")

    assert unit.installer().recover(installer_running=True) is None
    assert inst.update_in_progress(unit.layout)


@pytest.mark.parametrize("text", ["{ not json", "{}", "[]"])
def test_a_marker_that_cannot_be_read_is_cleared_and_reported(unit, text):
    unit.layout.state_dir.mkdir(parents=True)
    unit.layout.marker.write_text(text)

    result = unit.installer().recover()

    assert (result.state, result.error) == ("failed", "recovery_failed")
    assert not inst.update_in_progress(unit.layout)


# --- the command line -----------------------------------------------------------------------

def last_json(capsys) -> dict:
    """The result line: the installer's own log lines come before it on stdout."""
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def command(unit, *argv):
    return inst.main(list(argv), layout=unit.layout, run=unit.run, healthy=unit.healthy,
                     sleep=lambda seconds: None, links=unit.links)


def test_the_command_line_installs_and_touches_nothing_but_the_controller(unit, capsys):
    unit.layout.public_key_file.write_text(unit.public + "\n")

    code = command(unit, "apply", "--package", str(unit.package()))

    assert code == 0
    assert last_json(capsys)["state"] == "done"
    assert not any("authenticav-setup" in " ".join(c) or "sc1-updater" in " ".join(c) for c in unit.calls)


def test_the_command_line_without_a_trusted_key_says_so(unit, capsys):
    code = command(unit, "apply", "--package", str(unit.package()))

    assert code == 1
    assert last_json(capsys)["error"] == "no_trusted_key"
    assert inst.read_result(unit.layout).error == "no_trusted_key"
    assert unit.untouched()


def test_a_refused_update_does_not_restart_anything(unit):
    unit.layout.public_key_file.write_text(unit.public + "\n")

    code = command(unit, "apply", "--package", str(unit.package(key=Ed25519PrivateKey.generate())))

    assert code == 1
    assert unit.calls == []


def test_the_command_line_recovers_an_interrupted_update(unit, capsys):
    cut_after_the_switch(unit)
    unit.health = [True]
    unit.fail = lambda argv, kwargs: argv[:2] == ["systemctl", "is-active"]  # no installer running

    assert command(unit, "recover") == 0
    assert last_json(capsys)["state"] == "done"


def test_the_command_line_with_nothing_to_recover_says_so(unit, capsys):
    unit.fail = lambda argv, kwargs: argv[:2] == ["systemctl", "is-active"]

    assert command(unit, "recover") == 0
    assert "nothing to recover" in capsys.readouterr().out


# --- the layout ------------------------------------------------------------------------------

def test_the_layout_comes_from_the_environment_and_passes_on_to_another_process(tmp_path):
    controller = tmp_path / "authenticav-controller"
    controller.mkdir()
    layout = Layout.from_env({"CONTROLLER_DIR": str(controller), "UPDATE_STATE_DIR": str(tmp_path / "state")})

    assert layout.app_dir == controller and layout.state_dir == tmp_path / "state"
    assert layout.public_key_file.name == "update-public.key"
    assert Layout.from_env(layout.environment()) == layout


# --- the real links (where this machine can make them) --------------------------------------

def _can_make_links(tmp_path) -> bool:
    try:
        (tmp_path / "probe").mkdir()
        os.symlink("probe", tmp_path / "probe-link", target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        return False


def test_a_real_link_is_switched_in_one_step(tmp_path):
    if not _can_make_links(tmp_path):
        pytest.skip("this machine cannot make symbolic links (Windows without developer mode)")
    for version in ("1.0.0", "1.1.0"):
        (tmp_path / "releases" / version / "app").mkdir(parents=True)
        (tmp_path / "releases" / version / "app" / "main.py").write_text(version)
    links, app = Links(), tmp_path / "app"

    links.point(app, "releases/1.0.0/app")
    links.point(app, "releases/1.1.0/app")

    assert links.target(app) == "releases/1.1.0/app"
    assert (app / "main.py").read_text() == "1.1.0"
    assert not (tmp_path / "app.new").exists()
    links.remove(app)
    assert not app.exists() and (tmp_path / "releases" / "1.1.0" / "app").exists()
