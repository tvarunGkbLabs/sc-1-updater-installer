"""install.sh refuses to start when the unit or the bundle is not what it needs, and changes nothing.

It runs as root on a unit, so the checks of step 0 are tested for real here, with a fake systemctl and
python3 on the PATH. Everything after them needs systemd, sudo and the Bluetooth stack: that part is
tested on a unit (SC1-Update.md).
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "install" / "install.sh"


def find_bash() -> str | None:
    """A bash that works with this machine's paths. On Windows `bash` may be the WSL launcher, whose
    paths differ (/mnt/c): Git for Windows ships a bash next to git, which is tried first."""
    candidates = []
    git = shutil.which("git")
    if git:
        root = Path(git).resolve().parent.parent
        candidates += [str(root / "bin" / "bash.exe"), str(root / "usr" / "bin" / "bash.exe")]
    candidates.append(shutil.which("bash"))
    for candidate in candidates:
        if not candidate:
            continue
        try:
            done = subprocess.run([candidate, "-c", "echo ok"], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if done.returncode == 0 and done.stdout.strip() == "ok":
            return candidate
    return None


BASH = find_bash()

pytestmark = pytest.mark.skipif(BASH is None, reason="needs a working bash")


def posix(path: Path) -> str:
    """The path as bash writes it: C:/x becomes /c/x under Git Bash on Windows."""
    text = path.as_posix()
    if os.name == "nt" and len(text) > 2 and text[1] == ":":
        return "/" + text[0].lower() + text[2:]
    return text


@pytest.fixture
def unit(tmp_path):
    """A unit as far as step 0 can tell: systemctl and python3 exist, with a Bluetooth adapter, a
    controller folder and a bundle."""
    fakes = tmp_path / "fakes"
    fakes.mkdir()
    for name in ("systemctl", "python3", "sudo"):
        tool = fakes / name
        tool.write_text("#!/bin/sh\nexit 0\n", newline="\n")
        tool.chmod(0o755)
    sysfs = tmp_path / "sysfs"
    (sysfs / "hci0").mkdir(parents=True)
    controller = tmp_path / "controller"
    controller.mkdir()
    bundle = tmp_path / "bundle"
    (bundle / "wheels").mkdir(parents=True)
    (bundle / "wheels" / "structlog-26.1.0-py3-none-any.whl").write_bytes(b"w")
    (bundle / "sc1-updater-abc1234.tar.gz").write_bytes(b"not a real tarball")
    shutil.copy(SCRIPT, bundle / "install.sh")
    return {"fakes": fakes, "sysfs": sysfs, "controller": controller, "bundle": bundle, "root": tmp_path}


def run(unit, *args, **overrides):
    env = {
        **os.environ,  # Windows needs its own variables (SYSTEMROOT...) for bash to start
        "PATH": f"{posix(unit['fakes'])}:/usr/bin:/bin",
        "HOME": posix(unit["root"]),
        "SYSFS_BLUETOOTH": posix(unit["sysfs"]),
        "CONTROLLER_DIR": posix(unit["controller"]),
        "UPDATER_DIR": posix(unit["root"] / "opt-sc1-updater"),
        "ENV_FILE_ETC": posix(unit["root"] / "sc1-updater.env"),
        "UNIT_DIR": posix(unit["root"] / "units"),
        **overrides,
    }
    done = subprocess.run([BASH, posix(unit["bundle"] / "install.sh"), *args], env=env,
                          capture_output=True, text=True, timeout=60)
    return done.returncode, done.stdout + done.stderr


def untouched(unit) -> bool:
    return (not (unit["bundle"] / "stage").exists() and not (unit["root"] / "opt-sc1-updater").exists()
            and not (unit["root"] / "sc1-updater.env").exists() and not (unit["root"] / "units").exists())


def test_help_and_wrong_options_change_nothing(unit):
    code, out = run(unit, "--help")
    assert code == 0 and "Install (or upgrade) the updater" in out

    code, out = run(unit, "--nonsense")
    assert code == 2 and "unknown option" in out

    code, out = run(unit, "--hotspot", "sometimes")
    assert code == 2 and "always, fallback or off" in out
    assert untouched(unit)


def test_a_unit_with_no_bluetooth_adapter_is_refused_and_says_why(unit):
    shutil.rmtree(unit["sysfs"] / "hci0")  # e.g. a Compute Module without the wireless part

    code, out = run(unit)

    assert code == 1
    assert "no Bluetooth adapter (hci0)" in out and "Nothing about this unit was changed." in out
    assert untouched(unit)


def test_a_missing_controller_folder_is_refused(unit):
    shutil.rmtree(unit["controller"])

    code, out = run(unit)

    assert code == 1 and "no controller folder" in out
    assert untouched(unit)


def test_an_updater_is_not_replaced_while_it_is_installing_a_controller(unit):
    # Step 4 moves /opt/sc1-updater aside; the installer that is running lives in it.
    state = unit["root"] / "state"
    state.mkdir()
    (state / "update-in-progress.json").write_text("{}")

    code, out = run(unit, STATE_DIR=posix(state))

    assert code == 1 and "update is running or was interrupted" in out
    assert "Nothing about this unit was changed." in out
    assert untouched(unit)


def test_the_script_is_valid_shell():
    done = subprocess.run([BASH, "-n", posix(SCRIPT)], capture_output=True, text=True, timeout=30)

    assert done.returncode == 0, done.stderr


def test_a_bundle_without_exactly_one_package_is_refused(unit):
    (unit["bundle"] / "sc1-updater-abc1234.tar.gz").unlink()
    code, out = run(unit)
    assert code == 1 and "exactly one sc1-updater-<commit>.tar.gz" in out

    (unit["bundle"] / "sc1-updater-aaa.tar.gz").write_bytes(b"x")
    (unit["bundle"] / "sc1-updater-bbb.tar.gz").write_bytes(b"x")
    code, out = run(unit)
    assert code == 1 and "exactly one sc1-updater-<commit>.tar.gz" in out
    assert untouched(unit)


def test_a_bundle_without_packages_is_refused(unit):
    (unit["bundle"] / "wheels" / "structlog-26.1.0-py3-none-any.whl").unlink()

    code, out = run(unit)

    assert code == 1 and "no wheels/" in out
    assert untouched(unit)


def test_a_hotspot_mode_that_does_not_exist_in_the_settings_is_refused(unit):
    (unit["controller"] / ".env").write_text("HOTSPOT_MODE=sometimes\n")

    code, out = run(unit)

    assert code == 1 and "HOTSPOT_MODE is 'sometimes'" in out
    assert untouched(unit)


def test_the_package_check_does_not_need_a_version_attribute_that_some_packages_lack():
    """The first run on a real unit stopped on `dbus_fast.__version__`, which does not exist."""
    code = "\n".join(line for line in SCRIPT.read_text(encoding="utf-8").splitlines()
                     if not line.lstrip().startswith("#"))
    assert "__version__" not in code  # the comment that explains it may name it
    assert "importlib.metadata" in code


UNITS = ("sc1-updater.service", "authenticav-hotspot.service",
         "authenticav-wifi-reset.service", "authenticav-wifi-reset.path")


def test_the_script_is_unix_text_and_names_every_unit_it_installs():
    text = SCRIPT.read_bytes()
    assert b"\r" not in text
    for unit_file in UNITS:
        assert unit_file.encode() in text
        assert (SCRIPT.parent / unit_file).is_file()
        assert b"\r" not in (SCRIPT.parent / unit_file).read_bytes()


@pytest.mark.parametrize("unit_file", UNITS)
def test_every_unit_is_a_template_for_this_project_with_nothing_left_of_the_old_layout(unit_file):
    """install.sh fills @UPDATER_DIR@ and @CONTROLLER_DIR@ in. A copy of an old unit (python -m
    ble_setup, /home/pi) would install fine and start nothing: this is how that is caught."""
    lines = (SCRIPT.parent / unit_file).read_text(encoding="utf-8").splitlines()
    code = [line for line in lines if line.strip() and not line.lstrip().startswith("#")]
    text = "\n".join(code)

    assert "/home/pi" not in text and "ble_setup" not in text
    assert "@UPDATER_DIR@" in text or "@CONTROLLER_DIR@" in text  # the .path unit only watches a controller file
    for line in code:
        if line.startswith(("ExecStart", "ExecStartPre")):
            assert "@UPDATER_DIR@" in line or line.split("=", 1)[1].startswith(("-/usr/", "/usr/"))
    if unit_file.endswith(".service"):
        assert "-m sc1_updater" in text
