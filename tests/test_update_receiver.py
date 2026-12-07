"""The SC-1's side of a Bluetooth update: what it accepts from the phone, and what it reports."""
import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from sc1_updater.updater import installer as inst
from sc1_updater.updater import receiver as ur
from sc1_updater.onboarding.setup import InvalidRequest, NotAuthorized
from sc1_updater.updater.receiver import UpdateReceiver

DATA = bytes(range(256)) * 20  # 5,120 bytes
SHA = hashlib.sha256(DATA).hexdigest()


def frame(offset: int, payload: bytes) -> bytes:
    return offset.to_bytes(4, "big") + payload


def begin(size=len(DATA), sha=SHA, version="1.1.0") -> bytes:
    return json.dumps({"op": "begin", "size": size, "sha256": sha, "version": version}).encode()


class Unit:
    def __init__(self, tmp_path: Path, **kwargs):
        self.app = tmp_path / "unit"
        self.app.mkdir()
        (self.app / "VERSION").write_text("1.0.0 abc1234 2026-11-01\n")
        key = tmp_path / "update-public.key"
        key.write_text("trusted key goes here\n")
        self.layout = inst.Layout(
            app_dir=self.app, state_dir=tmp_path / "state", stage_dir=tmp_path / "stage",
            public_key_file=key, python=Path("python"),
        )
        self.commands: list[list[str]] = []
        self.runner_answer = (0, "", "")
        self.run_raises: Exception | None = None  # a command that cannot run, or does not answer in time
        self.answers: dict[str, tuple[int, str, str]] = {}  # by a word of the command, else runner_answer
        self.devices: list[str] = []
        self.refuse_device: Exception | None = None
        self.notes: list[dict] = []
        self.clock = [100.0]
        self.receiver = UpdateReceiver(
            self.layout, authorize=self.authorize, run=self.run, clock=lambda: self.clock[0],
            poll_seconds=0.01, ack_every=1024, **kwargs,
        )
        self.receiver.on_status = lambda raw: self.notes.append(json.loads(raw))

    def authorize(self, device):
        self.devices.append(device)
        if self.refuse_device:
            raise self.refuse_device

    async def run(self, argv, timeout):
        self.commands.append(argv)
        if self.run_raises:
            raise self.run_raises
        for word, answer in self.answers.items():
            if word in argv:
                return answer
        return self.runner_answer

    @property
    def status(self) -> dict:
        return json.loads(self.receiver.status_bytes())

    def states(self) -> list[str]:
        return [n["state"] for n in self.notes]

    def send(self, offset: int, payload: bytes, device="phone") -> None:
        self.receiver.data(frame(offset, payload), device)

    def send_all(self, step=512, start=0) -> None:
        for at in range(start, len(DATA), step):
            self.send(at, DATA[at:at + step])

    def write_result(self, state: str, **fields) -> None:
        self.layout.state_dir.mkdir(parents=True, exist_ok=True)
        inst._write_json(self.layout.result_file, {"state": state, "finished": "2026-11-30T10:00:00+00:00", **fields})

    def start_marker(self) -> None:
        self.layout.state_dir.mkdir(parents=True, exist_ok=True)
        self.layout.marker.write_text("{}")


@pytest.fixture
def unit(tmp_path):
    return Unit(tmp_path)


async def until(predicate, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.005)


# --- what the phone reads --------------------------------------------------------------------

def test_info_says_the_unit_can_update_and_what_it_runs(unit):
    assert unit.receiver.info() == {"supported": True, "version": "1.0.0", "max_bytes": 32 * 1024 * 1024}


def test_a_unit_without_a_trusted_key_says_it_cannot(unit):
    unit.layout.public_key_file.unlink()

    assert unit.receiver.info()["supported"] is False


def test_a_unit_deployed_over_ssh_has_no_version_to_report(unit):
    (unit.app / "VERSION").write_text("c113330 2026-11-23\n")

    assert unit.receiver.info()["version"] is None
    assert unit.status["version"] is None


def test_the_status_of_a_unit_with_nothing_going_on(unit):
    assert unit.status == {"state": "idle", "received": 0, "size": 0, "version": "1.0.0",
                           "target": None, "error": None, "detail": None}


# --- begin -----------------------------------------------------------------------------------

def test_begin_starts_receiving_from_zero(unit):
    unit.receiver.control(begin(), "phone")

    assert unit.status["state"] == "receiving"
    assert (unit.status["received"], unit.status["size"], unit.status["target"]) == (0, len(DATA), "1.1.0")
    assert unit.states() == ["receiving"]


def test_the_setup_code_gate_applies_to_begin_and_to_data(unit):
    unit.refuse_device = NotAuthorized("write the setup code first")

    with pytest.raises(NotAuthorized):
        unit.receiver.control(begin(), "stranger")
    with pytest.raises(NotAuthorized):
        unit.receiver.data(frame(0, b"x"), "stranger")

    assert unit.status["state"] == "idle" and unit.devices == ["stranger", "stranger"]


def test_a_phone_that_loses_its_authorization_mid_transfer_is_told_so(unit):
    # Frames are written without a response, so a refused frame was silent: the phone waited for
    # "received" to move, five times, and then gave up with a timeout. It now reads the reason.
    unit.receiver.control(begin(), "phone")
    unit.send(0, DATA[:512])
    unit.refuse_device = NotAuthorized("write the setup code first")

    unit.send(512, DATA[512:1024])  # does not raise: nothing could catch it

    assert (unit.status["state"], unit.status["error"]) == ("failed", "not_authorized")
    assert not (unit.layout.stage_dir / "update.zip.part").exists()


@pytest.mark.parametrize("raw", [
    b"not json", b"[1]", b'{"op": "dance"}', b"{}",
    json.dumps({"op": "begin", "size": 0, "sha256": SHA}).encode(),
    json.dumps({"op": "begin", "size": -5, "sha256": SHA}).encode(),
    json.dumps({"op": "begin", "size": True, "sha256": SHA}).encode(),
    json.dumps({"op": "begin", "size": "10", "sha256": SHA}).encode(),
    json.dumps({"op": "begin", "size": 10, "sha256": "ABC"}).encode(),
    json.dumps({"op": "begin", "size": 10, "sha256": SHA.upper()}).encode(),
    json.dumps({"op": "begin", "size": 10, "sha256": SHA, "version": "1.4"}).encode(),
])
def test_a_malformed_command_is_refused_as_a_bad_request(unit, raw):
    with pytest.raises(InvalidRequest):
        unit.receiver.control(raw, "phone")

    assert unit.status["state"] == "idle"


def test_a_refusal_comes_back_as_a_status_the_phone_reads(unit):
    unit.receiver.control(begin(size=33 * 1024 * 1024), "phone")

    assert (unit.status["state"], unit.status["error"]) == ("failed", "too_large")
    assert unit.notes[-1]["error"] == "too_large"


def test_the_same_version_or_an_older_one_is_refused_before_any_data_is_sent(unit):
    unit.receiver.control(begin(version="1.0.0"), "phone")
    assert unit.status["error"] == "version_not_newer"

    unit.receiver.control(begin(version="0.9.0"), "phone")
    assert unit.status["error"] == "version_not_newer"

    unit.receiver.control(begin(version="1.0.1"), "phone")
    assert unit.status["state"] == "receiving"


def test_a_unit_without_a_trusted_key_refuses(unit):
    unit.layout.public_key_file.unlink()

    unit.receiver.control(begin(), "phone")

    assert unit.status["error"] == "no_trusted_key"


def test_an_update_already_running_is_not_started_twice(unit):
    unit.start_marker()

    unit.receiver.control(begin(), "phone")

    assert unit.status["error"] == "busy"


def test_not_enough_room_in_ram_is_refused(unit, monkeypatch):
    class Usage:
        free = 100

    monkeypatch.setattr(ur.shutil, "disk_usage", lambda path: Usage)

    unit.receiver.control(begin(), "phone")

    assert unit.status["error"] == "no_space"


def test_begin_forgets_the_result_of_the_last_update(unit):
    unit.write_result("done", target="1.0.5", version="1.0.5")

    unit.receiver.control(begin(), "phone")

    assert not unit.layout.result_file.exists()
    assert unit.status["state"] == "receiving"


# --- data ------------------------------------------------------------------------------------

def test_frames_in_order_are_kept_and_acknowledged_every_few_kb(unit):
    unit.receiver.control(begin(), "phone")
    unit.notes.clear()

    for at in range(0, 2048, 512):  # 4 frames, 2 KB: the ack is due at 1 KB and again at 2 KB
        unit.send(at, DATA[at:at + 512])

    assert [(n["state"], n["received"]) for n in unit.notes] == [("receiving", 1024), ("receiving", 2048)]


@pytest.mark.asyncio
async def test_a_complete_package_is_checked_and_handed_to_the_installer(unit):
    unit.receiver.control(begin(), "phone")

    unit.send_all()
    await until(lambda: unit.commands)

    assert unit.states()[-1] == "verifying"
    (argv,) = unit.commands
    assert argv[:4] == ["systemd-run", "--unit=authenticav-update", "--collect", "--working-directory"]
    assert "--setenv=PYTHONDONTWRITEBYTECODE=1" in argv  # no root-owned __pycache__ in the code
    # A transient unit does not inherit this service's environment: the layout goes with it.
    assert f"--setenv=UPDATE_APP_DIR={unit.app}" in argv
    assert f"--setenv=UPDATE_STATE_DIR={unit.layout.state_dir}" in argv
    assert argv[-5:] == ["-m", "sc1_updater.updater.installer", "apply", "--package",
                         str(unit.layout.stage_dir / "update.zip")]
    assert (unit.layout.stage_dir / "update.zip").read_bytes() == DATA
    assert not (unit.layout.stage_dir / "update.zip.part").exists()
    unit.write_result("done", target="1.1.0", version="1.1.0")  # let the watcher finish
    await until(lambda: unit.status["state"] == "done")


def test_a_frame_out_of_order_is_ignored_and_the_phone_is_told_where_to_resume(unit):
    unit.receiver.control(begin(), "phone")
    unit.send(0, DATA[:512])
    unit.notes.clear()

    unit.send(1024, DATA[1024:1536])  # 512..1023 never arrived

    assert unit.status["received"] == 512
    assert [n["received"] for n in unit.notes] == [512]
    unit.send(1536, DATA[1536:2048])  # another one straight away: not another notification
    assert len(unit.notes) == 1
    unit.clock[0] += 1
    unit.send(2048, DATA[2048:2560])
    assert [n["received"] for n in unit.notes] == [512, 512]
    unit.send(512, DATA[512:1024])  # the lost one, sent again from where the unit said
    assert unit.status["received"] == 1024


def test_a_duplicate_frame_is_ignored(unit):
    unit.receiver.control(begin(), "phone")
    unit.send(0, DATA[:512])
    unit.send(0, DATA[:512])

    assert unit.status["received"] == 512


def test_a_phone_that_comes_back_carries_on_from_what_the_unit_holds(unit):
    unit.receiver.control(begin(), "phone")
    unit.send(0, DATA[:1536])
    unit.notes.clear()

    unit.receiver.control(begin(), "phone")  # the link dropped, the phone asks again

    assert unit.notes[-1]["received"] == 1536
    unit.send(1536, DATA[1536:2048])
    assert unit.status["received"] == 2048


def test_another_package_starts_from_zero(unit):
    unit.receiver.control(begin(), "phone")
    unit.send(0, DATA[:1536])

    other = hashlib.sha256(b"another").hexdigest()
    unit.receiver.control(begin(sha=other, version="1.2.0"), "phone")

    assert unit.status["received"] == 0 and unit.status["target"] == "1.2.0"


def test_more_data_than_announced_is_refused_and_dropped(unit):
    unit.receiver.control(begin(size=1000), "phone")
    unit.send(0, bytes(600))

    unit.send(600, bytes(600))

    assert unit.status["error"] == "too_large"
    assert not (unit.layout.stage_dir / "update.zip.part").exists()


def test_a_package_that_is_not_the_one_announced_is_thrown_away(unit):
    unit.receiver.control(begin(), "phone")

    for at in range(0, len(DATA), 512):
        unit.send(at, bytes(len(DATA[at:at + 512])))  # the right size, the wrong bytes

    assert unit.status["error"] == "hash_mismatch"
    assert unit.commands == []
    assert not (unit.layout.stage_dir / "update.zip.part").exists()
    assert unit.status["received"] == 0


def test_data_without_a_begin_is_ignored(unit):
    unit.send(0, DATA[:512])

    assert unit.status["state"] == "idle" and unit.status["received"] == 0
    assert not (unit.layout.stage_dir / "update.zip.part").exists()


def test_a_frame_with_no_bytes_is_ignored(unit):
    unit.receiver.control(begin(), "phone")

    unit.receiver.data(b"\x00\x00", "phone")
    unit.receiver.data(frame(0, b""), "phone")

    assert unit.status["received"] == 0


def test_cancel_drops_what_was_received(unit):
    unit.receiver.control(begin(), "phone")
    unit.send(0, DATA[:1024])

    unit.receiver.control(b'{"op": "cancel"}', "phone")

    assert (unit.status["state"], unit.status["received"]) == ("idle", 0)
    assert not (unit.layout.stage_dir / "update.zip.part").exists()


# --- the installer's side --------------------------------------------------------------------

async def received_everything(unit):
    unit.receiver.control(begin(), "phone")
    unit.send_all()
    await until(lambda: unit.commands)


@pytest.mark.asyncio
async def test_while_the_installer_works_the_phone_is_told_installing(unit):
    await received_everything(unit)

    unit.start_marker()
    await until(lambda: unit.status["state"] == "installing")
    unit.layout.marker.unlink()
    unit.write_result("done", target="1.1.0", version="1.1.0")
    await until(lambda: unit.status["state"] == "done")

    assert unit.states()[-3:] == ["verifying", "installing", "done"]
    assert not (unit.layout.stage_dir / "update.zip").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("state, error", [("failed", "bad_signature"), ("rolled_back", "health_check_failed")])
async def test_how_the_update_failed_reaches_the_phone(unit, state, error):
    await received_everything(unit)

    unit.write_result(state, target="1.1.0", version="1.0.0", error=error, detail="why")
    await until(lambda: unit.status["state"] == state)

    assert (unit.status["error"], unit.status["detail"], unit.status["target"]) == (error, "why", "1.1.0")


@pytest.mark.asyncio
async def test_an_installer_that_cannot_be_started_is_reported(unit):
    unit.runner_answer = (1, "", "Failed to start transient service: Unit authenticav-update.service already exists")

    await received_everything(unit)
    await until(lambda: unit.status["state"] == "failed")

    assert unit.status["error"] == "busy"
    assert not (unit.layout.stage_dir / "update.zip").exists()


@pytest.mark.asyncio
async def test_any_other_start_failure_is_a_failed_install(unit):
    unit.runner_answer = (1, "", "systemd-run: command not found")

    await received_everything(unit)
    await until(lambda: unit.status["state"] == "failed")

    assert unit.status["error"] == "install_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [asyncio.TimeoutError(), FileNotFoundError("systemd-run")])
async def test_a_hand_over_that_raises_is_a_failure_and_not_a_receiver_stuck_on_busy(unit, error):
    # run_command raises when systemd-run takes over 30 s, or is not there. That used to end the
    # background task quietly: the state stayed "verifying", update.zip stayed in RAM, and every
    # later begin was answered "busy" until the service was restarted.
    unit.run_raises = error

    await received_everything(unit)
    await until(lambda: unit.status["state"] == "failed")

    assert unit.status["error"] == "install_failed"
    assert not (unit.layout.stage_dir / "update.zip").exists()
    unit.run_raises = None
    unit.receiver.control(begin(), "phone")  # a new try is allowed
    assert unit.status["state"] == "receiving"


@pytest.mark.asyncio
async def test_a_watcher_that_breaks_is_reported_and_logged(unit, monkeypatch):
    def broken(layout):
        raise RuntimeError("the result file is unreadable in a way nobody foresaw")
    monkeypatch.setattr(ur.inst, "read_result", broken)

    await received_everything(unit)
    await until(lambda: unit.status["state"] == "failed")

    assert unit.status["error"] == "install_failed"


@pytest.mark.asyncio
async def test_a_marker_that_nothing_works_on_is_recovered_when_a_phone_asks(unit):
    # The installer was killed (or its last write failed): the marker stays. The unit used to answer
    # "busy" to every begin until the Bluetooth service was restarted.
    unit.start_marker()
    unit.answers[IS_ACTIVE] = NOT_ACTIVE

    unit.receiver.control(begin(), "phone")

    assert (unit.status["state"], unit.status["error"]) == ("failed", "busy")  # this begin is still refused
    await until(lambda: any(c[:1] == ["systemd-run"] for c in unit.commands))
    assert unit.commands[-1][-1] == "recover"
    unit.layout.marker.unlink()  # what the recovery does
    unit.write_result("rolled_back", target="1.1.0", version="1.0.0", error="interrupted")
    await until(lambda: unit.status["state"] == "rolled_back")
    unit.receiver.control(begin(), "phone")  # and now the phone's second try goes through
    assert unit.status["state"] == "receiving"


@pytest.mark.asyncio
async def test_asking_again_does_not_start_a_second_recovery(unit):
    unit.start_marker()
    unit.answers[IS_ACTIVE] = NOT_ACTIVE

    for _ in range(3):
        unit.receiver.control(begin(), "phone")
    await until(lambda: any(c[:1] == ["systemd-run"] for c in unit.commands))
    await asyncio.sleep(0.05)

    assert sum(1 for c in unit.commands if c[:1] == ["systemd-run"]) == 1


@pytest.mark.asyncio
async def test_an_update_that_is_really_running_is_not_recovered_under_its_feet(unit):
    await received_everything(unit)  # the installer was started, its watcher is working
    unit.start_marker()
    commands_before = len(unit.commands)

    unit.receiver.control(begin(), "phone")
    await asyncio.sleep(0.05)

    assert unit.status["error"] == "busy"
    assert not any(c[:1] == ["systemd-run"] for c in unit.commands[commands_before:])


# --- what the phone can read of it -----------------------------------------------------------

@pytest.mark.parametrize("detail", ["x" * 200, 'a "quoted" \\ path ' * 12, "é" * 120, "line\nbreak\r\n" * 20])
def test_the_status_always_fits_one_notification(unit, detail):
    # A notification holds the MTU minus 3 bytes; an iPhone settles on 185. A longer status is cut
    # and the app cannot read the failure at all.
    unit.write_result("rolled_back", target="1.1.0", version="1.0.0", error="health_check_failed", detail=detail)
    raw = unit.receiver.status_bytes()

    status = json.loads(raw)
    assert len(raw) <= 180
    assert (status["state"], status["error"], status["target"]) == ("rolled_back", "health_check_failed", "1.1.0")
    assert "\n" not in (status["detail"] or "")


def test_a_short_detail_is_kept_as_it_is(unit):
    unit.write_result("failed", target="1.1.0", version="1.0.0", error="new_code_rejected", detail="missing: data/")

    assert unit.status["detail"] == "missing: data/"


@pytest.mark.asyncio
async def test_an_installer_that_never_reports_is_given_up_on(unit, monkeypatch):
    monkeypatch.setattr(ur, "INSTALLER_GIVES_UP_SECONDS", 5)
    await received_everything(unit)

    unit.clock[0] += 10
    await until(lambda: unit.status["state"] == "failed")

    assert unit.status["error"] == "timeout"


# --- after a restart -------------------------------------------------------------------------

def test_after_the_bluetooth_service_restarts_the_last_result_is_still_there(unit):
    unit.write_result("done", target="1.1.0", version="1.1.0")

    fresh = UpdateReceiver(unit.layout)

    assert json.loads(fresh.status_bytes())["state"] == "done"
    assert json.loads(fresh.status_bytes())["target"] == "1.1.0"


def test_after_a_restart_an_update_still_running_shows_as_installing(unit):
    unit.start_marker()

    assert json.loads(UpdateReceiver(unit.layout).status_bytes())["state"] == "installing"


IS_ACTIVE = "is-active"
NOT_ACTIVE = (3, "", "")


@pytest.mark.asyncio
async def test_a_start_after_a_power_cut_puts_the_old_version_back_in_a_unit_of_its_own(unit, monkeypatch):
    # Not in this process: authenticav-setup sees the home folder read-only (ProtectHome).
    unit.start_marker()
    unit.answers[IS_ACTIVE] = NOT_ACTIVE
    monkeypatch.setattr(ur.inst, "Installer", lambda *a, **k: pytest.fail("must not restore from this service"))

    await unit.receiver.startup()

    assert unit.commands[:2] == [["systemctl", "is-active", "--quiet", "authenticav-update"],
                                 ["systemctl", "is-active", "--quiet", "authenticav-update-recover"]]
    recover = unit.commands[2]
    assert recover[:2] == ["systemd-run", "--unit=authenticav-update-recover"]
    assert "--setenv=PYTHONDONTWRITEBYTECODE=1" in recover
    assert recover[-3:] == ["-m", "sc1_updater.updater.installer", "recover"]
    assert unit.status["state"] == "installing"

    unit.layout.marker.unlink()  # what the recovery does when it is finished
    unit.write_result("rolled_back", target="1.1.0", version="1.0.0", error="interrupted")
    await until(lambda: unit.status["state"] == "rolled_back")
    assert unit.status["error"] == "interrupted"


@pytest.mark.asyncio
async def test_a_recovery_that_cannot_be_started_is_reported(unit):
    unit.start_marker()
    unit.answers[IS_ACTIVE] = NOT_ACTIVE
    unit.answers["systemd-run"] = (1, "", "Failed to start transient service")

    await unit.receiver.startup()

    assert (unit.status["state"], unit.status["error"]) == ("failed", "recovery_failed")


@pytest.mark.asyncio
async def test_a_start_while_a_recovery_is_still_working_leaves_it_alone(unit):
    unit.start_marker()
    unit.answers["authenticav-update"] = NOT_ACTIVE  # the installer is not running, the recovery is

    await unit.receiver.startup()

    assert unit.status["state"] == "installing"
    assert not any(c[0] == "systemd-run" for c in unit.commands)
    unit.layout.marker.unlink()
    unit.write_result("rolled_back", target="1.1.0", version="1.0.0", error="interrupted")
    await until(lambda: unit.status["state"] == "rolled_back")


@pytest.mark.asyncio
async def test_a_start_while_the_installer_is_still_working_leaves_it_alone(unit, monkeypatch):
    unit.start_marker()
    unit.runner_answer = (0, "", "")  # is-active: active
    monkeypatch.setattr(ur.inst, "Installer", lambda *a, **k: pytest.fail("must not recover under a running installer"))

    await unit.receiver.startup()

    assert unit.status["state"] == "installing"
    unit.layout.marker.unlink()
    unit.write_result("done", target="1.1.0", version="1.1.0")
    await until(lambda: unit.status["state"] == "done")


@pytest.mark.asyncio
async def test_a_start_with_nothing_interrupted_does_nothing(unit):
    await unit.receiver.startup()

    assert unit.commands == [] and unit.status["state"] == "idle"
