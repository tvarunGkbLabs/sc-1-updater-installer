"""Receives an update package over Bluetooth and hands it to the installer.

The phone's side of this is the app's lib/services/sc1_update.dart; the protocol is described
in contract.py. This module is the SC-1's side, independent of Bluetooth so it can be tested
on any machine: gatt.py only moves bytes in and out.

    begin  -> the package is staged in RAM (/run), named by its size and SHA-256. A phone that
              lost the link carries on from what is already there.
    data   -> frames are accepted in order only; "received" is notified every few KB
    full   -> the SHA-256 is checked, then the installer is started as its own systemd unit
              (installer.py, `systemd-run`), so it keeps going whatever happens to this
              service. This module then watches the installer's marker and result file and
              reports installing, then done, failed or rolled_back, on the same connection.
    start  -> a marker left by a power cut: `installer recover` finishes or undoes it, also as
              its own systemd unit. Never in this process: this service sees the controller's
              folder read-only (ProtectHome in sc1-updater.service), so it could not restore it.

Both units run this updater's own Python from its own folder, get the layout in UPDATE_*
variables (a transient unit does not inherit this service's environment), and get
PYTHONDONTWRITEBYTECODE: Python run as root would otherwise leave root-owned __pycache__
folders behind that the login user cannot delete.

The unit refuses all of it unless it holds our public key (update-public.key next to this
file): without a key nothing could be verified, so it says "not supported" in Info.

Nothing is written to the SD card here. The package is in RAM; the installer, which runs
only when a person updates the unit, writes the new release.
"""
import asyncio
import hashlib
import os
import shutil
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import structlog

from sc1_updater.updater import firmware_package as fp
from sc1_updater.updater import installer as inst
from sc1_updater.onboarding.setup import InvalidRequest, NotAuthorized, _dump, _load_object
from sc1_updater.onboarding.wifi import run_command

UPDATER_ROOT = Path(__file__).resolve().parents[2]  # the folder that holds sc1_updater/

log = structlog.get_logger()

ACK_EVERY_BYTES = 8 * 1024  # the phone's flow control: how often "received" is notified
RESYNC_NOTIFY_SECONDS = 0.5  # at most this often, a notification for frames that arrived out of order
POLL_SECONDS = 1.0
INSTALLER_GIVES_UP_SECONDS = 600  # no marker and no result for this long: it did not start
INSTALLER_UNIT = "authenticav-update"
RECOVERY_UNIT = "authenticav-update-recover"
PART_NAME = "update.zip.part"
PACKAGE_NAME = "update.zip"
# A notification holds at most the connection's MTU minus 3 bytes, and an iPhone settles on an MTU of
# 185: a status longer than this would be cut, and the app could not read it.
MAX_STATUS_BYTES = 180

AsyncRunner = Callable[[list[str], int], Awaitable[tuple[int, str, str]]]


class UpdateReceiver:
    def __init__(
        self,
        layout: inst.Layout,
        *,
        authorize: Callable[[str], None] = lambda device: None,
        run: AsyncRunner = run_command,
        clock: Callable[[], float] = time.monotonic,
        poll_seconds: float = POLL_SECONDS,
        ack_every: int = ACK_EVERY_BYTES,
        max_bytes: int = fp.MAX_PACKAGE_BYTES,
    ) -> None:
        self.layout = layout
        self._authorize = authorize  # raises NotAuthorized when the setup code is needed and not given
        self._run = run
        self._clock = clock
        self._poll = poll_seconds
        self._ack_every = ack_every
        self._max_bytes = max_bytes
        self.on_status: Callable[[bytes], None] | None = None

        self._state = "idle"
        self._received = 0
        self._size = 0
        self._sha: str | None = None
        self._target: str | None = None
        self._error: str | None = None
        self._detail: str | None = None
        self._file = None
        self._last_ack = 0
        self._last_resync = -1e9
        self._watcher: asyncio.Task | None = None
        self._recovery: asyncio.Task | None = None

    # ------------------------------------------------------------------ what the phone reads

    @property
    def supported(self) -> bool:
        return self.layout.public_key_file.is_file()

    def info(self) -> dict:
        return {"supported": self.supported, "version": self._installed(), "max_bytes": self._max_bytes}

    def status_bytes(self) -> bytes:
        if self._state == "idle":
            self._load_from_disk()
        status = {
            "state": self._state, "received": self._received, "size": self._size,
            "version": self._installed(), "target": self._target, "error": self._error,
            "detail": " ".join((self._detail or "").split()).encode("ascii", "replace").decode() or None,
        }
        data = _dump(status)
        # The detail is only a hint (the error code says what happened): shorten it until the whole
        # status fits one notification.
        while len(data) > MAX_STATUS_BYTES and status["detail"]:
            status["detail"] = status["detail"][:-10].rstrip() or None
            data = _dump(status)
        return data

    def _installed(self) -> str | None:
        return inst._version_word(inst.installed_version_text(self.layout))

    def _load_from_disk(self) -> None:
        """After a restart: an update in progress, or how the last one ended."""
        if inst.update_in_progress(self.layout):
            self._state = "installing"
            return
        result = inst.read_result(self.layout)
        if result is not None:
            self._state, self._target = result.state, result.target
            self._error, self._detail = result.error, result.detail

    def _notify(self) -> None:
        if self.on_status is not None:
            self.on_status(self.status_bytes())

    # ------------------------------------------------------------------ what the phone writes

    def control(self, raw: bytes, device: str) -> None:
        self._authorize(device)
        command = _load_object(raw)
        op = command.get("op")
        if op == "begin":
            self._begin(command)
        elif op == "cancel":
            self._cancel()
        else:
            raise InvalidRequest("unknown op")

    def _begin(self, command: dict) -> None:
        size, sha, version = command.get("size"), command.get("sha256"), command.get("version")
        if not (isinstance(size, int) and not isinstance(size, bool) and size > 0):
            raise InvalidRequest("size must be a whole number of bytes")
        if not (isinstance(sha, str) and len(sha) == 64 and all(c in "0123456789abcdef" for c in sha)):
            raise InvalidRequest("sha256 must be 64 lowercase hex")
        if version is not None:
            try:
                fp.parse_version(version)
            except ValueError as exc:
                raise InvalidRequest(str(exc)) from exc

        if self._state in ("verifying", "installing", "restarting") or inst.update_in_progress(self.layout):
            self._recover_stale_marker()
            return self._refuse("busy", version)
        if not self.supported:
            return self._refuse("no_trusted_key", version)
        if size > self._max_bytes:
            return self._refuse("too_large", version)
        installed = self._installed()
        if version is not None and installed is not None and fp.parse_version(version) <= fp.parse_version(installed):
            return self._refuse("version_not_newer", version)  # saves the transfer; the installer decides for real
        stage = self.layout.stage_dir
        stage.mkdir(parents=True, exist_ok=True)
        stage.chmod(0o700)
        if shutil.disk_usage(stage).free < size * 2:
            return self._refuse("no_space", version)

        part = stage / PART_NAME
        self._close_file()  # flushed, so the size below is what is really held
        resume = self._sha == sha and self._size == size and part.is_file() and 0 < part.stat().st_size < size
        if resume:
            self._received = part.stat().st_size
            self._file = open(part, "ab")
        else:
            self._received = 0
            self._file = open(part, "wb")
        self._sha, self._size, self._target = sha, size, version
        self._error = self._detail = None
        self._last_ack = self._received
        self.layout.result_file.unlink(missing_ok=True)  # the last update's result is no longer the news
        self._state = "receiving"
        log.info("update_receiving", size=size, version=version, resumed_at=self._received)
        self._notify()

    def _refuse(self, code: str, version: str | None) -> None:
        log.info("update_refused_at_begin", error=code, version=version)
        self._close_file()
        self._state, self._error, self._detail, self._target = "failed", code, None, version
        self._notify()

    def _cancel(self) -> None:
        if self._state != "receiving":
            return
        log.info("update_cancelled", received=self._received)
        self._drop_partial()
        self._state, self._received, self._size, self._sha, self._error = "idle", 0, 0, None, None
        self._notify()

    def data(self, frame: bytes, device: str) -> None:
        try:
            self._authorize(device)
        except NotAuthorized:
            if self._state == "receiving":
                # Frames are written without a response: the phone is never told one was refused and
                # would wait for "received" to move until it timed out. Say so on the status.
                self._drop_partial()
                self._refuse("not_authorized", self._target)
                return
            raise
        if self._state != "receiving" or self._file is None or len(frame) <= 4:
            return
        offset, payload = int.from_bytes(frame[:4], "big"), frame[4:]
        if offset != self._received:
            now = self._clock()
            if now - self._last_resync >= RESYNC_NOTIFY_SECONDS:
                self._last_resync = now
                self._notify()  # tells the phone what is held, so it sends again from there
            return
        if self._received + len(payload) > self._size:
            self._drop_partial()
            return self._refuse("too_large", self._target)
        self._file.write(payload)
        self._received += len(payload)
        if self._received >= self._size:
            self._complete()
        elif self._received - self._last_ack >= self._ack_every:
            self._last_ack = self._received
            self._notify()

    # ------------------------------------------------------------------ everything is here

    def _complete(self) -> None:
        self._close_file()
        part, package = self.layout.stage_dir / PART_NAME, self.layout.stage_dir / PACKAGE_NAME
        digest = hashlib.sha256()
        with open(part, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 16), b""):
                digest.update(chunk)
        if digest.hexdigest() != self._sha:
            self._drop_partial()
            self._received = 0
            return self._refuse("hash_mismatch", self._target)
        os.replace(part, package)
        self._state = "verifying"
        self._notify()
        self._spawn(self._install(package))

    def _spawn(self, coroutine) -> None:
        """Watch the installer in the background. Whatever goes wrong there is reported to the phone
        and logged: a task that fails quietly would leave this receiver "busy" until a restart."""
        task = asyncio.get_running_loop().create_task(coroutine)
        task.add_done_callback(self._task_ended)
        self._watcher = task

    def _task_ended(self, task: asyncio.Task) -> None:
        if task.cancelled() or task.exception() is None:
            return
        log.error("update_watcher_failed", error=repr(task.exception()))
        self._close_file()
        self._state, self._error, self._detail = "failed", "install_failed", None
        self._notify()

    async def _run_command(self, argv: list[str], timeout: int) -> tuple[int, str, str]:
        """The runner, with a command that cannot run or does not answer in time as a failure (-1)."""
        try:
            return await self._run(argv, timeout)
        except (asyncio.TimeoutError, OSError) as exc:
            return -1, "", f"{type(exc).__name__}: {exc}"

    def _recover_stale_marker(self) -> None:
        """A marker that nothing is working on (the installer was killed, a write failed): finish or
        undo that update as a start of this service does. Without it the unit would answer "busy"
        until it is restarted. This begin is still refused: the phone tries again."""
        working = (self._watcher is not None and not self._watcher.done()) or \
                  (self._recovery is not None and not self._recovery.done())
        if working:
            return
        try:
            task = asyncio.get_running_loop().create_task(self.startup())
        except RuntimeError:  # not inside the event loop
            return
        task.add_done_callback(self._task_ended)
        self._recovery = task

    def _installer_command(self, unit: str, *args: str) -> list[str]:
        """`python -m sc1_updater.updater.installer ...` as a transient systemd unit of its own,
        with this updater's Python and folder, and this receiver's layout."""
        settings = [f"--setenv={key}={value}" for key, value in self.layout.environment().items()]
        return ["systemd-run", f"--unit={unit}", "--collect", "--working-directory", str(UPDATER_ROOT),
                "--setenv=PYTHONDONTWRITEBYTECODE=1", *settings, "--description=AuthenticAV SC-1 update",
                sys.executable, "-m", "sc1_updater.updater.installer", *args]

    async def _install(self, package: Path) -> None:
        code, out, err = await self._run_command(
            self._installer_command(INSTALLER_UNIT, "apply", "--package", str(package)), 30)
        if code != 0:
            log.error("update_installer_not_started", output=(out + err).strip()[-200:])
            package.unlink(missing_ok=True)
            self._state = "failed"
            self._error = "busy" if "already" in (out + err) else "install_failed"
            self._detail = (out + err).strip()[-120:] or None
            self._notify()
            return
        await self._watch(package)

    async def _watch(self, package: Path) -> None:
        """Report the installer's progress until it has a result, which is kept for the phone."""
        started = self._clock()
        while True:
            await asyncio.sleep(self._poll)
            result = inst.read_result(self.layout)
            if result is not None:
                self._state, self._target = result.state, result.target
                self._error, self._detail = result.error, result.detail
                package.unlink(missing_ok=True)
                log.info("update_finished", state=result.state, error=result.error)
                self._notify()
                return
            if inst.update_in_progress(self.layout):
                if self._state != "installing":
                    self._state = "installing"
                    self._notify()
            elif self._clock() - started > INSTALLER_GIVES_UP_SECONDS:
                package.unlink(missing_ok=True)
                self._state, self._error = "failed", "timeout"
                self._detail = "the installer reported nothing"
                self._notify()
                return

    async def startup(self) -> None:
        """When the Bluetooth service starts: finish what a power cut or a crash interrupted."""
        layout = self.layout
        if not inst.update_in_progress(layout):
            return
        package = layout.stage_dir / PACKAGE_NAME
        for unit in (INSTALLER_UNIT, RECOVERY_UNIT):
            if (await self._run_command(["systemctl", "is-active", "--quiet", unit], 10))[0] == 0:
                # This service restarted on its own while the installer (or a recovery) was working.
                self._state = "installing"
                self._spawn(self._watch(package))
                return
        log.warning("update_interrupted", note="putting the previous version back")
        code, out, err = await self._run_command(self._installer_command(RECOVERY_UNIT, "recover"), 30)
        if code != 0:
            log.error("update_recovery_not_started", output=(out + err).strip()[-200:])
            self._state, self._error = "failed", "recovery_failed"
            self._detail = (out + err).strip()[-120:] or None
            return
        self._state = "installing"
        self._spawn(self._watch(package))

    # ------------------------------------------------------------------ housekeeping

    def _close_file(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None

    def _drop_partial(self) -> None:
        self._close_file()
        (self.layout.stage_dir / PART_NAME).unlink(missing_ok=True)
