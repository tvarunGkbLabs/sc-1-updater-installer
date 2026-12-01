"""The hotspot keeper: the SC-1's own Wi-Fi comes back after a power cut."""
import asyncio

import pytest
from structlog.testing import capture_logs

from sc1_updater.config import Settings
from sc1_updater.onboarding.hotspot import HotspotKeeper, parse_state

PROFILE = "sc1-wifi-ap"


class Nmcli:
    """NetworkManager as nmcli shows it on the office SC-1."""

    def __init__(self, autoconnect="no", priority="0", state="30 (disconnected)", connection="",
                 profile_exists=True, up_fails=False):
        self.autoconnect, self.priority = autoconnect, priority
        self.state, self.connection = state, connection
        self.profile_exists = profile_exists
        self.up_fails = up_fails
        self.calls: list[list[str]] = []

    async def __call__(self, argv, timeout):
        self.calls.append(argv)
        if argv[:2] == ["nmcli", "-g"] and argv[3:5] == ["connection", "show"]:
            if not self.profile_exists:
                return 10, "", f"Error: {argv[5]} - no such connection profile."
            return 0, f"{self.autoconnect}\n{self.priority}\n", ""
        if argv[1:3] == ["connection", "modify"]:
            self.autoconnect, self.priority = argv[5], argv[7]
            return 0, "", ""
        if argv[:2] == ["nmcli", "-g"] and argv[3:5] == ["device", "show"]:
            return 0, f"{self.state}\n{self.connection}\n", ""
        if argv[1:3] == ["connection", "up"]:
            if self.up_fails:
                return 4, "", "Error: Connection activation failed: No suitable device found."
            self.state, self.connection = "100 (connected)", PROFILE
            return 0, "Connection successfully activated", ""
        if argv[1:3] == ["radio", "wifi"]:
            return 0, "", ""
        raise AssertionError(f"unexpected command {argv}")

    def writes(self):
        return [c for c in self.calls if c[1:3] in (["connection", "modify"], ["connection", "up"])]


def keeper(nmcli, mode="always"):
    return HotspotKeeper(run=nmcli, mode=mode, profile=PROFILE)


def test_parse_state():
    assert parse_state("100 (connected)") == 100
    assert parse_state("30 (disconnected)") == 30
    assert parse_state("") is None


# --- power-on -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_autostart_is_turned_on_the_way_the_office_sc1_needed():
    """The image shipped autoconnect=no: a power cut left no hotspot."""
    nmcli = Nmcli(autoconnect="no", priority="0")

    with capture_logs() as logs:
        assert await keeper(nmcli).ensure_autostart() is True

    assert (nmcli.autoconnect, nmcli.priority) == ("yes", "100")
    assert logs[-1]["event"] == "hotspot_autostart_set" and logs[-1]["was"] == ["no", "0"]


@pytest.mark.asyncio
async def test_a_profile_already_right_is_not_rewritten():
    """Rewriting it every boot would be an SD write every boot."""
    nmcli = Nmcli(autoconnect="yes", priority="100")

    assert await keeper(nmcli).ensure_autostart() is True
    assert nmcli.writes() == []


@pytest.mark.asyncio
async def test_fallback_lets_a_saved_wifi_win_at_power_on():
    nmcli = Nmcli(autoconnect="yes", priority="100")

    assert await keeper(nmcli, mode="fallback").ensure_autostart() is True
    assert nmcli.priority == "-10"  # below setup's profiles (0)


@pytest.mark.asyncio
async def test_a_missing_profile_is_reported_once():
    nmcli = Nmcli(profile_exists=False)
    hotspot = keeper(nmcli)

    with capture_logs() as logs:
        assert await hotspot.ensure_autostart() is False
        assert await hotspot.ensure_autostart() is False

    assert [e["event"] for e in logs] == ["hotspot_profile_missing"]


# --- the watchdog ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idle_wifi_gets_the_hotspot_after_two_checks():
    nmcli = Nmcli(state="30 (disconnected)")
    hotspot = keeper(nmcli)

    assert await hotspot.check_once() is False  # one idle reading is not enough
    assert await hotspot.check_once() is True
    assert nmcli.writes() == [["nmcli", "connection", "up", PROFILE]]


@pytest.mark.asyncio
async def test_a_working_wifi_is_never_taken_down():
    """A Wi-Fi joined through Bluetooth setup stays until it drops."""
    nmcli = Nmcli(state="100 (connected)", connection="AuthenticAV D-Link_DIR-600M-Hathaway")
    hotspot = keeper(nmcli)

    for _ in range(5):
        assert await hotspot.check_once() is False
    assert nmcli.writes() == []


@pytest.mark.asyncio
async def test_a_join_in_progress_resets_the_count():
    """Between Bluetooth join attempts wlan0 is briefly disconnected."""
    nmcli = Nmcli(state="30 (disconnected)")
    hotspot = keeper(nmcli)

    await hotspot.check_once()
    nmcli.state = "50 (connecting (configuring))"
    await hotspot.check_once()
    nmcli.state = "30 (disconnected)"
    assert await hotspot.check_once() is False
    assert nmcli.writes() == []


@pytest.mark.asyncio
async def test_a_radio_that_is_off_is_turned_on_first():
    nmcli = Nmcli(state="20 (unavailable)")
    hotspot = keeper(nmcli)

    await hotspot.check_once()
    assert await hotspot.check_once() is True
    assert ["nmcli", "radio", "wifi", "on"] in nmcli.calls


@pytest.mark.asyncio
async def test_a_failed_start_is_logged_and_tried_again_later():
    nmcli = Nmcli(state="30 (disconnected)", up_fails=True)
    hotspot = keeper(nmcli)

    with capture_logs() as logs:
        await hotspot.check_once()
        assert await hotspot.check_once() is False
    assert logs[-1]["event"] == "hotspot_start_failed"

    nmcli.up_fails = False
    await hotspot.check_once()
    assert await hotspot.check_once() is True


# --- the service loop -------------------------------------------------------------------


class Stop(Exception):
    pass


def _rounds(n):
    count = {"n": 0}

    async def sleep(_):
        count["n"] += 1
        if count["n"] >= n:
            raise Stop()

    return sleep


@pytest.mark.asyncio
async def test_the_service_sets_autostart_then_watches():
    nmcli = Nmcli(autoconnect="no", priority="0", state="30 (disconnected)")
    hotspot = HotspotKeeper(run=nmcli, sleep=_rounds(3), mode="always", profile=PROFILE)

    with pytest.raises(Stop):
        await hotspot.run_forever()

    assert (nmcli.autoconnect, nmcli.priority) == ("yes", "100")
    assert ["nmcli", "connection", "up", PROFILE] in nmcli.calls


@pytest.mark.asyncio
async def test_a_round_that_crashes_does_not_end_the_watch():
    calls = {"n": 0}
    nmcli = Nmcli(autoconnect="yes", priority="100")

    async def flaky(argv, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            raise asyncio.TimeoutError()
        return await nmcli(argv, timeout)

    hotspot = HotspotKeeper(run=flaky, sleep=_rounds(3), mode="always", profile=PROFILE)
    with capture_logs() as logs, pytest.raises(Stop):
        await hotspot.run_forever()

    assert logs[1]["event"] == "hotspot_check_failed"
    assert calls["n"] > 1


@pytest.mark.asyncio
async def test_mode_off_touches_nothing():
    nmcli = Nmcli()
    await HotspotKeeper(run=nmcli, mode="off", profile=PROFILE).run_forever()
    assert nmcli.calls == []


# --- settings ---------------------------------------------------------------------------


def test_the_hotspot_settings_come_from_the_environment():
    settings = Settings.from_env({"HOTSPOT_MODE": "Fallback", "HOTSPOT_CONNECTION": "'sc1-wifi-ap'"})

    assert (settings.hotspot_mode, settings.hotspot_connection) == ("fallback", "sc1-wifi-ap")


def test_without_settings_the_hotspot_is_always_on():
    settings = Settings.from_env({})

    assert (settings.hotspot_mode, settings.hotspot_connection) == ("always", "sc1-wifi-ap")


def test_a_hotspot_mode_that_does_not_exist_stops_the_service():
    with pytest.raises(ValueError, match="HOTSPOT_MODE"):
        Settings.from_env({"HOTSPOT_MODE": "sometimes"})


def test_the_controller_folder_is_a_setting():
    assert Settings.from_env({"CONTROLLER_DIR": "/home/admin/authenticav-controller"}).controller_dir.as_posix() \
        == "/home/admin/authenticav-controller"
