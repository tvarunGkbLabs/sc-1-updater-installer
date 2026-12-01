"""Provisioning: every SC-1 gets its own hotspot name, password and setup code."""
import os
import random
import re

import pytest

from sc1_updater.onboarding.provision import (
    FACTORY_SSID,
    Credentials,
    Provisioner,
    label_text,
    new_psk,
    new_setup_code,
    save_qr,
    unit_number,
    wifi_qr_text,
)

PROFILE = "sc1-wifi-ap"


class Nmcli:
    """NetworkManager on a fresh unit: the image's shared hotspot, running."""

    def __init__(self, ssid=FACTORY_SSID, psk="shared-factory-psk", active=True, exists=True, modify_fails=False):
        self.ssid, self.psk, self.active = ssid, psk, active
        self.exists, self.modify_fails = exists, modify_fails
        self.calls: list[list[str]] = []

    async def __call__(self, argv, timeout):
        self.calls.append(argv)
        if argv[:3] == ["nmcli", "-s", "-g"]:
            if not self.exists:
                return 10, "", f"Error: {PROFILE} - no such connection profile."
            return 0, f"{self.ssid}\n{self.psk}\n", ""
        if argv[1:3] == ["connection", "modify"]:
            if self.modify_fails:
                return 2, "", "Error: invalid psk"
            settings = dict(zip(argv[4::2], argv[5::2]))
            self.ssid = settings["802-11-wireless.ssid"]
            self.psk = settings["802-11-wireless-security.psk"]
            return 0, "", ""
        if argv[:5] == ["nmcli", "-t", "-f", "NAME", "connection"]:
            return 0, (PROFILE + "\n") if self.active else "", ""
        if argv[1:3] == ["connection", "up"]:
            return 0, "Connection successfully activated", ""
        if argv[0] == "systemctl":
            return 0, "", ""
        raise AssertionError(f"unexpected command {argv}")

    def ran(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]


@pytest.fixture
def code_file(tmp_path):
    return tmp_path / "authenticav" / "setup-code"


def provisioner(nmcli, code_file, hostname="SC1-2063"):
    return Provisioner(run=nmcli, code_file=str(code_file), profile=PROFILE,
                       hostname=hostname, rng=random.Random(7))


# --- the values --------------------------------------------------------------------------


def test_the_unit_number_matches_the_bluetooth_name():
    assert unit_number("SC1-2063") == "2063"
    assert unit_number("SC1-8872") == "8872"
    assert unit_number("SC1-273e385e") == "273e385e"  # Jones's unit
    # Two units must never share a hotspot name, even when their ids end in digits.
    assert unit_number("SC1-273e385e5") == "273e385e5"
    assert unit_number("SC1-a12") != unit_number("SC1-b12")
    assert unit_number("raspberrypi-42") == "42"  # not an SC1 name: its trailing digits
    assert unit_number("raspberrypi") == "raspberrypi"


def test_passwords_avoid_characters_people_misread():
    for seed in range(50):
        psk = new_psk(random.Random(seed))
        assert re.fullmatch(r"[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}", psk)
        assert not set(psk) & set("01OIL")
    assert re.fullmatch(r"\d{8}", new_setup_code(random.Random(1)))


def test_the_wifi_qr_is_the_format_phone_cameras_join_from():
    assert wifi_qr_text("Authentic-SC1-2063", "K7QM-9XTE-4WPA") == \
        "WIFI:T:WPA;S:Authentic-SC1-2063;P:K7QM-9XTE-4WPA;;"
    assert wifi_qr_text('a;b,c:d"e\\', "p") == 'WIFI:T:WPA;S:a\\;b\\,c\\:d\\"e\\\\;P:p;;'


# --- provisioning a unit ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_factory_unit_gets_its_own_hotspot_and_code(code_file):
    nmcli = Nmcli()

    creds, changed = await provisioner(nmcli, code_file).provision()

    assert changed
    assert creds.ssid == "Authentic-SC1-2063" and creds.psk != "shared-factory-psk"
    assert (nmcli.ssid, nmcli.psk) == (creds.ssid, creds.psk)
    modify = nmcli.ran("nmcli", "connection", "modify")[0]
    assert ["802-11-wireless-security.proto", "rsn"] == modify[modify.index("802-11-wireless-security.proto"):][:2]
    assert code_file.read_text().strip() == creds.setup_code
    if os.name == "posix":
        assert code_file.stat().st_mode & 0o777 == 0o600
    # The running hotspot restarts under its new name; Bluetooth setup re-reads the code.
    assert nmcli.ran("nmcli", "connection", "up", PROFILE)
    assert nmcli.ran("systemctl", "try-restart", "sc1-updater")


@pytest.mark.asyncio
async def test_running_it_again_changes_nothing(code_file):
    nmcli = Nmcli()
    first, _ = await provisioner(nmcli, code_file).provision()
    nmcli.calls.clear()

    again, changed = await provisioner(nmcli, code_file).provision()

    assert not changed and again == first
    assert nmcli.ran("nmcli", "connection", "modify") == []


@pytest.mark.asyncio
async def test_rotate_replaces_everything(code_file):
    nmcli = Nmcli()
    first, _ = await provisioner(nmcli, code_file).provision()

    rotated, changed = await Provisioner(run=nmcli, code_file=str(code_file), profile=PROFILE,
                                         hostname="SC1-2063", rng=random.Random(99)).provision(rotate=True)

    assert changed and rotated.psk != first.psk and rotated.setup_code != first.setup_code
    assert code_file.read_text().strip() == rotated.setup_code


@pytest.mark.asyncio
async def test_a_stopped_hotspot_is_not_started(code_file):
    nmcli = Nmcli(active=False)

    await provisioner(nmcli, code_file).provision()

    assert nmcli.ran("nmcli", "connection", "up") == []


@pytest.mark.asyncio
async def test_no_hotspot_profile_changes_nothing(code_file):
    nmcli = Nmcli(exists=False)

    with pytest.raises(RuntimeError, match="not found"):
        await provisioner(nmcli, code_file).provision()
    assert not code_file.exists()


@pytest.mark.asyncio
async def test_a_hotspot_change_that_fails_writes_no_code(code_file):
    """Otherwise Bluetooth setup would ask for a code no label shows."""
    nmcli = Nmcli(modify_fails=True)

    with pytest.raises(RuntimeError, match="could not change the hotspot"):
        await provisioner(nmcli, code_file).provision()
    assert not code_file.exists()
    assert not code_file.with_name(code_file.name + ".new").exists()  # no staged file left behind


@pytest.mark.asyncio
async def test_a_disk_that_cannot_be_written_stops_before_the_hotspot_is_touched(tmp_path):
    """Otherwise every phone on the hotspot is dropped and no label shows the new password."""
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the code's folder should be")
    nmcli = Nmcli()

    with pytest.raises(RuntimeError, match="nothing was changed"):
        await provisioner(nmcli, blocker / "setup-code").provision()

    assert nmcli.ran("nmcli", "connection", "modify") == []
    assert nmcli.ssid == FACTORY_SSID


@pytest.mark.asyncio
async def test_a_code_that_cannot_be_put_in_place_puts_the_hotspot_back(code_file, monkeypatch):
    nmcli = Nmcli()

    def disk_full(self, staged):
        raise OSError("no space left on device")

    monkeypatch.setattr(Provisioner, "_commit_code", disk_full)

    with pytest.raises(RuntimeError, match="hotspot was put back"):
        await provisioner(nmcli, code_file).provision()

    assert (nmcli.ssid, nmcli.psk) == (FACTORY_SSID, "shared-factory-psk")  # label and unit agree
    assert not code_file.exists()
    assert not code_file.with_name(code_file.name + ".new").exists()


# --- the label ---------------------------------------------------------------------------


def test_label_and_qr(tmp_path):
    creds = Credentials(ssid="Authentic-SC1-2063", psk="K7QM-9XTE-4WPA", setup_code="48291375")

    text = label_text("SC1-2063", creds)
    saved = save_qr(creds, tmp_path, "2063")

    assert "Authentic-SC1-2063" in text and "48291375" in text
    assert "SSH" not in text  # only with --new-ssh-password
    assert saved.name == "sc1-2063-wifi.svg" and "<svg" in saved.read_text()
    if os.name == "posix":  # the QR encodes the Wi-Fi password
        assert saved.stat().st_mode & 0o777 == 0o600
