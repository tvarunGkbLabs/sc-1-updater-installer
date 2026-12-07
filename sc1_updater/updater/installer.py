"""Installs a verified controller package on this SC-1 as a release of its own, switches to
it, and goes back to the previous release if it does not run.

The controller's code folder (CONTROLLER_DIR, e.g. ~/authenticav-controller):

    releases/1.0.0/app/               a release: the controller code of one version
    releases/1.0.0/requirements.txt
    releases/1.1.0/app/
    app -> releases/1.1.0/app         the link the controller runs (its service imports app)
    requirements.txt, VERSION         what runs now, for deploy-sc1.sh and the phone
    .env, data/, .venv/               the unit's own: never in a release, never touched

This updater lives elsewhere (/opt/sc1-updater) and an update never changes it.

What happens, in order. Anything that goes wrong before step 5 leaves the unit exactly as it
was, and the result says why:

    1  verify    the package (firmware_package.verify_package): signed by us, intact, newer
    2  unpack    controller.tar.gz into a staging folder (RAM), plain files only, hashes checked
                 again against the signed manifest. It must hold app/ and requirements.txt
    3  packages  the wheels in the package, installed without internet (only if it has any)
    3b settings  a unit with no .env gets one, with a JWT_SECRET of its own (see _ensure_settings).
                 A .env that exists is never touched
    4  check     the new code loads with THIS unit's .env, like deploy-sc1.sh does
    5  release   copied to releases/<version>/. The running release is not touched. A marker
                 file says which release ran before
    6  switch    app now links to the new release: one rename, never half old and half new.
                 A unit whose app/ is still a plain folder (deployed before releases existed)
                 has it moved to releases/legacy-<time>/ first: that is the previous release
    7  restart   the controller; wait up to 60 s for /health to say ok, and ok again 5 s later
    8  result    healthy: done, the marker goes, old releases are pruned (the last three stay).
                 Not healthy: app links to the previous release again, the controller restarts,
                 "rolled_back". A unit that had no controller code before is left with none.

The result of the last update is kept in <state>/update-result.json, so the phone can read it.
If power is cut between 5 and 8, the marker is still there at the next start and `recover`
finishes the job: if app already links to the new release and it answers, the update is done;
otherwise app goes back to the previous release.

What an update never touches: .env, the settings database, the Python environment apart from
the package's own wheels, this updater, ~/sc1-* files, the unit's setup code.

Files it writes into the code folder, and the Python packages it installs into the folder's
.venv, are given to the folder's owner (the login user), never following a link (the venv's
bin/python points at the system's Python). A later SSH deploy runs as that user.

Nothing is written to disk outside an update (Zero-Write-Policy.md): the staging folder is RAM,
releases and the state folder change only while a person is updating the unit.

Run by the Bluetooth service, each as a transient systemd unit of its own (authenticav-update,
authenticav-update-recover), with PYTHONDONTWRITEBYTECODE=1 and the layout in UPDATE_* variables:

    python -m sc1_updater.updater.installer apply --package /run/authenticav-update/update.zip
    python -m sc1_updater.updater.installer recover
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import structlog

from sc1_updater.config import Settings
from sc1_updater.updater import firmware_package as fp

log = structlog.get_logger()

CODE_DIR = "app"  # what an update installs: the controller, and nothing else
RELEASE_FILES = ("requirements.txt",)  # kept with each release, and copied next to app
RELEASES_DIR = "releases"
TEXT_SUFFIXES = (".py", ".txt", ".service", ".md", ".sh")  # a Windows build may leave CRLF in these
KEEP_RELEASES = 3
MAX_TAR_MEMBERS = 5000
HEALTH_TIMEOUT_SECONDS = 60
HEALTH_POLL_SECONDS = 2
HEALTH_CONFIRM_SECONDS = 5  # still answering this long after the first ok
# `systemctl restart` returns when the old process has stopped and the new one has started. The unit
# cuts open requests after 5 s (--timeout-graceful-shutdown) and systemd kills it after 20 s
# (TimeoutStopSec), but a unit still on an older service file can take systemd's default 90 s to stop.
# Giving up before that would roll back an update that was fine.
RESTART_TIMEOUT_SECONDS = 120

MARKER_NAME = "update-in-progress.json"
RESULT_NAME = "update-result.json"

# What deploy-sc1.sh checks before it copies anything: the controller loads with this unit's .env.
_LOAD_CHECK = (
    "import sys\n"
    "sys.path.insert(0, '.')\n"
    "import app.config\n"
    "import app.main\n"
    "print('ok')\n"
)

# (argv, cwd, timeout, env) -> (exit code, output). Injected in tests.
Runner = Callable[..., tuple[int, str]]


def run_command(argv, *, cwd=None, timeout=120, env=None) -> tuple[int, str]:
    try:
        done = subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
            env={**os.environ, **env} if env else None,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, f"{type(exc).__name__}: {exc}"
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def http_health(url: str) -> dict | None:
    """The controller's /health answer if it says ok, otherwise None."""
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            answer = json.load(response)
            if response.status == 200 and isinstance(answer, dict) and answer.get("status") == "ok":
                return answer
    except (OSError, ValueError):
        pass
    return None


def _process_of(answer: object) -> object:
    """Which controller process answered (its pid), or None for a controller that does not say."""
    return answer.get("pid") if isinstance(answer, dict) else None


class InstallError(Exception):
    """The update stops here and nothing about the running unit was changed."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


class Links:
    """How app points at a release: a symbolic link, replaced in one rename (old or new, never
    half). Tests on a machine that cannot make links (Windows without developer mode) put a
    stand-in here."""

    def target(self, path: Path) -> str | None:
        """What the link points to (as written, relative), or None if path is not a link."""
        return os.readlink(path) if path.is_symlink() else None

    def point(self, path: Path, target: str) -> None:
        new = path.with_name(path.name + ".new")
        _remove(new)
        os.symlink(target, new, target_is_directory=True)
        os.replace(new, path)

    def remove(self, path: Path) -> None:
        if path.is_symlink():
            path.unlink()


def _release_order(folder: Path) -> tuple:
    """Sort key of a release folder: versions by number, anything else (legacy-<time>) before them all."""
    try:
        return 1, fp.parse_version(folder.name), folder.name
    except ValueError:
        return 0, (0, 0, 0), folder.name


def _remove(path: Path) -> None:
    """Whatever is at path: a link (never what it points to), a file or a folder."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


@dataclass
class Result:
    """How the last update ended: state is done, failed (nothing changed) or rolled_back."""

    state: str
    target: str | None = None  # the version that was being installed
    version: str | None = None  # the version the unit runs now
    error: str | None = None
    detail: str | None = None
    finished: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))


@dataclass(frozen=True)
class Layout:
    app_dir: Path  # the controller's code folder
    state_dir: Path  # marker and result: changes only while a person updates
    stage_dir: Path  # RAM
    public_key_file: Path
    python: Path  # the controller's Python: wheels go into its venv, the load check runs with it
    owner: tuple[int, int] | None = None  # who owns the installed files (that of app_dir)
    controller_service: str = "authenticav-controller"
    health_url: str = "http://127.0.0.1:8000/health"

    @staticmethod
    def from_env(env: Mapping[str, str] | None = None) -> "Layout":
        env = os.environ if env is None else env
        here = Path(__file__).resolve().parent
        app_dir = Path(env.get("UPDATE_APP_DIR") or Settings.from_env(env).controller_dir)
        # Never the updater's own Python in its place: a unit with no venv is told so (see
        # Installer._check_controller_ready), not given an update that cannot load.
        venv_python = app_dir / ".venv" / "bin" / "python"
        owner = None
        if hasattr(os, "chown") and app_dir.exists():
            stat = app_dir.stat()
            owner = (stat.st_uid, stat.st_gid)
        return Layout(
            app_dir=app_dir,
            state_dir=Path(env.get("UPDATE_STATE_DIR", "/var/lib/authenticav")),
            stage_dir=Path(env.get("UPDATE_STAGE_DIR", "/run/authenticav-update")),
            public_key_file=Path(env.get("UPDATE_PUBLIC_KEY_FILE", here / "update-public.key")),
            python=venv_python,
            owner=owner,
            controller_service=env.get("UPDATE_CONTROLLER_SERVICE", "authenticav-controller"),
            health_url=env.get("UPDATE_HEALTH_URL", "http://127.0.0.1:8000/health"),
        )

    def environment(self) -> dict[str, str]:
        """The UPDATE_* variables that make from_env() give this same layout in another process."""
        return {
            "UPDATE_APP_DIR": str(self.app_dir), "UPDATE_STATE_DIR": str(self.state_dir),
            "UPDATE_STAGE_DIR": str(self.stage_dir), "UPDATE_PUBLIC_KEY_FILE": str(self.public_key_file),
            "UPDATE_CONTROLLER_SERVICE": self.controller_service, "UPDATE_HEALTH_URL": self.health_url,
        }

    @property
    def marker(self) -> Path:
        return self.state_dir / MARKER_NAME

    @property
    def result_file(self) -> Path:
        return self.state_dir / RESULT_NAME

    @property
    def releases(self) -> Path:
        return self.app_dir / RELEASES_DIR

    @property
    def code(self) -> Path:
        return self.app_dir / CODE_DIR


def read_result(layout: Layout) -> Result | None:
    """The result of the last update, or None if there was none (or it is unreadable)."""
    try:
        return Result(**json.loads(layout.result_file.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None


def update_in_progress(layout: Layout) -> bool:
    return layout.marker.exists()


def installed_version_text(layout: Layout) -> str | None:
    try:
        return (layout.app_dir / "VERSION").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _version_word(text: str | None) -> str | None:
    """'1.1.0 abc1234 2026-11-30' -> '1.1.0'; the old '<commit> <date>' form has no version."""
    words = (text or "").split()
    if words:
        try:
            fp.parse_version(words[0])
            return words[0]
        except ValueError:
            pass
    return None


def _write_json(path: Path, data: dict) -> None:
    """Whole file or nothing: a power cut never leaves half a marker or half a result."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


class Installer:
    def __init__(
        self, layout: Layout, public_key, *, run: Runner = run_command,
        healthy: Callable[[str], object] = http_health, sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic, health_timeout: float = HEALTH_TIMEOUT_SECONDS,
        links: Links | None = None,
    ) -> None:
        self.layout = layout
        self.key = public_key
        self._run = run
        self._healthy = healthy
        self._sleep = sleep
        self._clock = clock
        self._health_timeout = health_timeout
        self.links = links or Links()

    # ------------------------------------------------------------------ install

    def install(self, package: Path) -> Result:
        layout = self.layout
        layout.state_dir.mkdir(parents=True, exist_ok=True)
        if layout.marker.exists():
            return self._record(Result("failed", error="busy", detail="an update is running or was interrupted"))
        current = installed_version_text(layout)
        try:
            manifest = fp.verify_package(package, self.key, current_version=current)
        except fp.PackageError as error:
            return self._record(Result("failed", version=_version_word(current), error=error.code, detail=error.detail))

        stage = layout.stage_dir / f"update-{int(time.time())}"
        created_env = False
        try:
            self._check_controller_ready()
            code = self._unpack(package, manifest, stage)
            self._check_space(code)
            self._install_wheels(stage)
            created_env = self._ensure_settings()
            self._check_new_code(code)
            release = self._make_release(code, manifest.version)
        except InstallError as error:
            if created_env:  # a refused update leaves the unit exactly as it was
                self._env_file.unlink(missing_ok=True)
            log.warning("update_refused", code=error.code, detail=error.detail)
            return self._record(Result("failed", target=manifest.version, version=_version_word(current),
                                       error=error.code, detail=error.detail))
        finally:
            shutil.rmtree(stage, ignore_errors=True)

        # From here the unit changes; the marker says how to go back.
        legacy = None
        previous = self.links.target(layout.code)
        if self._is_plain_folder(layout.code):
            legacy = f"legacy-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
            previous = f"{RELEASES_DIR}/{legacy}/{CODE_DIR}"
        today = datetime.now().strftime("%Y-%m-%d")
        marker = {
            "from": current, "to": manifest.version, "previous": previous, "env_created": created_env,
            "release": f"{RELEASES_DIR}/{release.name}/{CODE_DIR}",
            "version_text": f"{manifest.version} {manifest.commit or '-'} {today}",
            "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        _write_json(layout.marker, marker)
        error: str | None = None
        try:
            if legacy:
                self._keep_as_release(legacy)
            self._switch_to(marker["release"], marker["version_text"])
            self._restart()
            healthy = self._wait_healthy()
            if not healthy:
                error = "health_check_failed"
        except Exception as exc:  # a full disk, a refused restart: the same answer, go back
            log.warning("update_install_failed", error=repr(exc))
            error, healthy = "install_failed", False

        if healthy:
            return self._finish(marker)
        return self._roll_back(marker, error or "install_failed")

    # ------------------------------------------------------------------ recover

    def recover(self, *, installer_running: bool = False) -> Result | None:
        """After a power cut or a crash in the middle of an update: finish it, or go back."""
        layout = self.layout
        if installer_running or not layout.marker.exists():
            return None
        try:
            marker = json.loads(layout.marker.read_text(encoding="utf-8"))
            if not isinstance(marker, dict) or "previous" not in marker or "release" not in marker:
                raise ValueError("not an update marker")
        except (OSError, ValueError):
            layout.marker.unlink(missing_ok=True)
            return self._record(Result("failed", error="recovery_failed", detail="the marker was unreadable"))
        if self.links.target(layout.code) == marker["release"]:
            # The switch happened before the cut. If the new version answers, it is done.
            try:
                self._restart()
                if self._wait_healthy():
                    return self._finish(marker)
            except Exception as exc:
                log.warning("update_recovery_check_failed", error=repr(exc))
        return self._roll_back(marker, "interrupted")

    # ------------------------------------------------------------------ steps

    def _check_controller_ready(self) -> None:
        """What the controller needs that no package brings, before anything is changed.

        A package is only the controller's code. Its folder, its Python with the packages (.venv),
        data/ (the service may write only there, and does not start without it) and its systemd
        service belong to the unit: they come with the SD card image, or from deploy-sc1.sh on a unit
        that had a controller before. Without them the update would unpack, switch, fail to restart
        and roll back to nothing; this says so at once, and what is missing.
        """
        layout = self.layout
        missing = []
        if not layout.app_dir.is_dir():
            missing.append(f"the folder {layout.app_dir}")
        else:
            if not layout.python.is_file():
                missing.append(".venv (the controller's Python and packages)")
            if not (layout.app_dir / "data").is_dir():
                missing.append("data/")
        if self._run(["systemctl", "cat", layout.controller_service], timeout=20)[0] != 0:
            missing.append(f"the service {layout.controller_service}")
        if missing:
            raise InstallError("controller_not_prepared", "missing: " + ", ".join(missing))

    def _unpack(self, package: Path, manifest: fp.Manifest, stage: Path) -> Path:
        try:
            stage.mkdir(parents=True)
            with zipfile.ZipFile(package) as archive:
                for name, entry in manifest.files.items():
                    target = stage / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    digest = hashlib.sha256()
                    with archive.open(name) as source, open(target, "wb") as sink:
                        for chunk in iter(lambda: source.read(1 << 16), b""):
                            digest.update(chunk)
                            sink.write(chunk)
                    if digest.hexdigest() != entry.sha256:  # the file changed after it was verified
                        raise InstallError("hash_mismatch", name)
            code = stage / "code"
            self._extract_tar(stage / fp.PAYLOAD_NAME, code)
        except (OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
            raise InstallError("unpack_failed", f"{type(exc).__name__}: {str(exc)[:100]}") from exc
        if not (code / CODE_DIR).is_dir():
            raise InstallError("unpack_failed", f"the package has no {CODE_DIR}/")
        for name in RELEASE_FILES:
            if not (code / name).is_file():
                raise InstallError("unpack_failed", f"the package has no {name}")
        return code

    @staticmethod
    def _extract_tar(tarball: Path, destination: Path) -> None:
        """Plain files and folders only, no name that leaves the folder, bounded in size."""
        destination.mkdir(parents=True)
        with tarfile.open(tarball, "r:gz") as tree:
            members = tree.getmembers()
            if len(members) > MAX_TAR_MEMBERS:
                raise InstallError("unpack_failed", f"{len(members)} files")
            if sum(m.size for m in members if m.isreg()) > fp.MAX_UNPACKED_BYTES:
                raise InstallError("unpack_failed", "unpacks to too much")
            for member in members:
                parts = member.name.split("/")
                if (member.name.startswith("/") or "\\" in member.name or ":" in member.name
                        or ".." in parts or "\x00" in member.name):
                    raise InstallError("unpack_failed", f"unsafe name {member.name[:60]!r}")
                path = destination / member.name
                if member.isdir():
                    path.mkdir(parents=True, exist_ok=True)
                elif member.isreg():
                    data = tree.extractfile(member).read()
                    if member.name.endswith(TEXT_SUFFIXES):
                        data = data.replace(b"\r\n", b"\n")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                    path.chmod(member.mode & 0o755 | 0o644)
                else:
                    raise InstallError("unpack_failed", f"{member.name[:60]!r} is not a plain file")

    def _check_space(self, code: Path) -> None:
        needed = sum(p.stat().st_size for p in (code / CODE_DIR).rglob("*") if p.is_file())
        free = shutil.disk_usage(self.layout.app_dir).free
        if free < needed * 2 + (8 << 20):  # the new release, and some room
            raise InstallError("no_space", f"{free >> 20} MB free")

    def _install_wheels(self, stage: Path) -> None:
        wheels = sorted((stage / "wheels").glob("*.whl")) if (stage / "wheels").is_dir() else []
        if not wheels:
            return
        pins = []
        for wheel in wheels:
            name, _, rest = wheel.name.partition("-")
            pins.append(f"{name}>={rest.partition('-')[0]}")
        # --no-compile: pip would otherwise write .pyc files as root that nothing needs.
        code, output = self._run(
            [str(self.layout.python), "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
             "--no-compile", "--no-index", "--find-links", str(stage / "wheels"), *pins], timeout=300)
        if code != 0:
            raise InstallError("packages_failed", output.strip()[-200:])
        # Installed as root: hand them to the venv's owner, or deploy-sc1.sh's pip (run as that
        # user) could no longer upgrade them.
        venv = self.layout.python.parent.parent  # never resolve(): bin/python is a link out of the venv
        if venv.parent == self.layout.app_dir and venv.is_dir():
            self._own(venv)

    @property
    def _env_file(self) -> Path:
        return self.layout.app_dir / ".env"

    def _ensure_settings(self) -> bool:
        """A unit with no .env gets one, holding a JWT_SECRET that only this unit has. True if made.

        A package never carries a .env: its secrets belong to the unit, and nothing may be sent to it
        by hand. Every other setting has a default in app/config.py, which is in the package. The one
        default that must not stay is JWT_SECRET ("changeme", the same on every unit). The controller's
        service also refuses to start with no .env file (EnvironmentFile=). Site settings, like the
        switch's password, are added later on the unit (app.switches.adopt writes them).

        A .env that exists is never touched, empty or not. The file is private to the login user.
        """
        env_file = self._env_file
        if env_file.exists():
            return False
        text = (
            "# Made by the SC-1 updater when the controller was installed on a unit with no settings file.\n"
            "# Every other setting has a default; add what this site needs (Switch-Setup.md). Edit by hand.\n"
            f"JWT_SECRET={secrets.token_hex(32)}\n"
        )
        try:
            descriptor = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(text)
            self._own(env_file, deep=False)
        except OSError as exc:
            env_file.unlink(missing_ok=True)
            raise InstallError("settings_failed", f"{type(exc).__name__}: {str(exc)[:100]}") from exc
        log.info("settings_file_created")  # never what is in it
        return True

    def _check_new_code(self, code: Path) -> None:
        env_file = self._env_file
        copy = code / ".env"
        try:
            if env_file.is_file():
                shutil.copyfile(env_file, copy)
                copy.chmod(0o600)
            status, output = self._run([str(self.layout.python), "-c", _LOAD_CHECK], cwd=code,
                                       timeout=60, env={"PYTHONDONTWRITEBYTECODE": "1"})
        finally:
            copy.unlink(missing_ok=True)
        if status != 0:
            raise InstallError("new_code_rejected", output.strip()[-200:])

    def _make_release(self, code: Path, version: str) -> Path:
        """releases/<version>/ with the new code; the running release is never touched."""
        releases = self.layout.releases
        release = releases / version
        running = self.links.target(self.layout.code)
        if running and Path(running).parent.name == version:
            raise InstallError("install_failed", f"{version} is the release that runs")
        temporary = releases / f"{version}.tmp"
        try:
            releases.mkdir(exist_ok=True)
            self._own(releases, deep=False)
            _remove(temporary)
            _remove(release)  # what is left of an earlier try of this version that did not run
            temporary.mkdir()
            shutil.copytree(code / CODE_DIR, temporary / CODE_DIR)
            for name in RELEASE_FILES:
                shutil.copyfile(code / name, temporary / name)
            self._own(temporary)
            os.replace(temporary, release)
            # On the card the files may still be only in memory: a power cut a few seconds from now
            # could leave the new code as empty files while the marker and the link are on disk. So
            # everything is written out before the marker (and the switch) exist.
            self._sync()
        except OSError as exc:
            shutil.rmtree(temporary, ignore_errors=True)
            reason = "no_space" if exc.errno == errno.ENOSPC else "install_failed"
            raise InstallError(reason, f"{type(exc).__name__}: {str(exc)[:100]}") from exc
        return release

    def _is_plain_folder(self, path: Path) -> bool:
        return path.is_dir() and self.links.target(path) is None

    def _keep_as_release(self, name: str) -> None:
        """A unit from before releases: its app/ folder becomes releases/<name>/app."""
        legacy = self.layout.releases / name
        legacy.mkdir(parents=True)
        for file in RELEASE_FILES:
            if (self.layout.app_dir / file).is_file():
                shutil.copy2(self.layout.app_dir / file, legacy / file)
        os.replace(self.layout.code, legacy / CODE_DIR)
        self._own(legacy, deep=False)

    def _switch_to(self, target: str, version_text: str | None) -> None:
        """app links to target (releases/<x>/app); requirements.txt and VERSION follow it."""
        self.links.point(self.layout.code, target)
        self._own(self.layout.code, deep=False)
        release = self.layout.app_dir / Path(target).parent
        for name in RELEASE_FILES:
            if (release / name).is_file():
                shutil.copyfile(release / name, self.layout.app_dir / name)
                self._own(self.layout.app_dir / name)
        self._write_version(version_text)

    def _write_version(self, text: str | None) -> None:
        path = self.layout.app_dir / "VERSION"
        if text is None:
            path.unlink(missing_ok=True)  # the unit had none before
            return
        path.write_text(text.strip() + "\n", encoding="utf-8")
        self._own(path)

    def _restart(self) -> None:
        code, output = self._run(["systemctl", "restart", self.layout.controller_service],
                                 timeout=RESTART_TIMEOUT_SECONDS)
        if code != 0:
            raise RuntimeError(f"systemctl restart failed: {output.strip()[-100:]}")

    def _wait_healthy(self) -> bool:
        """Answers ok within the timeout, and the same process still answers ok a few seconds later."""
        deadline = self._clock() + self._health_timeout
        while True:
            first = self._healthy(self.layout.health_url)
            if first:
                self._sleep(HEALTH_CONFIRM_SECONDS)
                second = self._healthy(self.layout.health_url)
                # systemd starts a crashed controller again (Restart=always) and that one answers ok
                # too: another pid means it did not stay up, so this start was not healthy.
                return bool(second) and _process_of(first) == _process_of(second)
            if self._clock() >= deadline:
                return False
            self._sleep(HEALTH_POLL_SECONDS)

    @staticmethod
    def _sync() -> None:
        """Write everything out to the card now (no os.sync on Windows, where tests run)."""
        if hasattr(os, "sync"):
            os.sync()

    def _finish(self, marker: dict) -> Result:
        try:
            self._write_version(marker.get("version_text"))
        except OSError as exc:  # _switch_to wrote the same text already; a full disk must not leave the marker
            log.warning("update_version_not_rewritten", error=repr(exc))
        # The link, VERSION and the release must be on disk before the marker goes: once it is gone
        # nothing can tell that this update was ever in doubt.
        self._sync()
        self.layout.marker.unlink(missing_ok=True)
        self._prune_releases()
        log.info("update_done", version=marker.get("to"))
        return self._record(Result("done", target=marker.get("to"), version=marker.get("to")))

    def _roll_back(self, marker: dict, error: str) -> Result:
        layout = self.layout
        previous, target = marker.get("previous"), marker.get("to")
        log.warning("update_rolling_back", error=error, previous=previous)
        restored = False
        try:
            if previous is None:
                # Nothing ran before this update: go back to nothing.
                self.links.remove(layout.code)
                self._write_version(marker.get("from"))
                self._run(["systemctl", "stop", layout.controller_service], timeout=60)
            else:
                if self._is_plain_folder(layout.code):
                    self._write_version(marker.get("from"))  # app/ was never moved: it still is the old code
                else:
                    self._switch_to(previous, marker.get("from"))
                self._restart()
                restored = self._wait_healthy()
        except Exception as exc:
            log.error("update_rollback_failed", error=repr(exc))
        release = marker.get("release")
        if release and self.links.target(layout.code) != release:
            _remove(layout.app_dir / Path(release).parent)  # the release that did not run
        if marker.get("env_created"):  # the unit had none before this update: it has none again
            self._env_file.unlink(missing_ok=True)
        layout.marker.unlink(missing_ok=True)
        version = _version_word(installed_version_text(layout))
        if previous is None:
            return self._record(Result("failed", target=target, version=version, error=error,
                                       detail="this unit had no controller code before; it has none now"))
        if restored:
            return self._record(Result("rolled_back", target=target, version=version, error=error))
        return self._record(Result("failed", target=target, version=version, error="rollback_failed",
                                   detail=f"after {error}: the previous version does not answer either"))

    def _prune_releases(self) -> None:
        releases = self.layout.releases
        if not releases.is_dir():
            return
        running = self.links.target(self.layout.code)
        keep = {Path(running).parent.name} if running else set()
        for unfinished in releases.glob("*.tmp"):  # a release that a power cut stopped halfway
            _remove(unfinished)
        # Newest first by version, never by file time: an SC-1 that has no clock sets a wrong one.
        folders = sorted((p for p in releases.iterdir() if p.is_dir() and not p.is_symlink()),
                         key=_release_order, reverse=True)
        for old in folders[KEEP_RELEASES:]:
            if old.name not in keep:
                shutil.rmtree(old, ignore_errors=True)

    def _own(self, path: Path, *, deep: bool = True) -> None:
        """Give path (and, if deep, what is in it) to the code folder's owner. Never through a
        link: a link's target may be outside the folder, like the venv's bin/python."""
        owner = self.layout.owner
        if owner is None or not hasattr(os, "chown"):
            return
        os.chown(path, *owner, follow_symlinks=False)
        if deep and path.is_dir() and not path.is_symlink():
            for root, folders, files in os.walk(path):  # does not walk into linked folders
                for name in (*folders, *files):
                    os.chown(os.path.join(root, name), *owner, follow_symlinks=False)

    def _record(self, result: Result) -> Result:
        _write_json(self.layout.result_file, asdict(result))
        return result


# ---------------------------------------------------------------------- command line

def _trusted_key(layout: Layout):
    try:
        return fp.load_public_key(layout.public_key_file.read_text(encoding="ascii"))
    except (OSError, ValueError) as exc:
        raise InstallError("no_trusted_key", f"{layout.public_key_file}: {exc}") from exc


def main(
    argv: list[str] | None = None, *, layout: Layout | None = None, run: Runner = run_command,
    healthy: Callable[[str], bool] = http_health, sleep: Callable[[float], None] = time.sleep,
    links: Links | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="python -m sc1_updater.updater.installer")
    commands = parser.add_subparsers(dest="command", required=True)
    apply = commands.add_parser("apply", help="install a package")
    apply.add_argument("--package", required=True)
    commands.add_parser("recover", help="finish or undo an update a power cut interrupted")
    args = parser.parse_args(argv)

    layout = layout or Layout.from_env()
    layout.state_dir.mkdir(parents=True, exist_ok=True)
    if args.command == "recover":
        in_progress = run(["systemctl", "is-active", "--quiet", "authenticav-update"], timeout=10)[0] == 0
        installer = Installer(layout, None, run=run, healthy=healthy, sleep=sleep, links=links)
        result = installer.recover(installer_running=in_progress)
        print(json.dumps(asdict(result)) if result else "nothing to recover")
        return 0 if result is None or result.state in ("done", "rolled_back") else 1

    try:
        installer = Installer(layout, _trusted_key(layout), run=run, healthy=healthy, sleep=sleep, links=links)
    except InstallError as error:
        result = Result("failed", error=error.code, detail=error.detail)
        _write_json(layout.result_file, asdict(result))
        print(json.dumps(asdict(result)))
        return 1
    result = installer.install(Path(args.package))
    print(json.dumps(asdict(result)))
    return 0 if result.state == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
