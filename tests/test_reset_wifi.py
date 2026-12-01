"""The root helper that forgets the Wi-Fi networks setup saved, when the controller does a factory reset.

The controller (non-root) drops data/wifi-reset.request; authenticav-wifi-reset.path starts
`python -m sc1_updater.onboarding.reset_wifi <request>` as root.
"""
import pytest

from sc1_updater.onboarding import reset_wifi
from sc1_updater.onboarding.wifi import Wifi
from tests.test_ble_setup import FakeNmcli, _deleted

MODIFY = "org.freedesktop.NetworkManager.settings.modify.system"


def _nmcli(can_modify: bool = True):
    nmcli = FakeNmcli()
    nmcli.on("general", "permissions", results=[(0, f"{MODIFY}:{'yes' if can_modify else 'auth'}\n", "")])
    nmcli.on("connection", "show", results=[(0, (
        "AuthenticAV Office:802-11-wireless\n"
        "AuthenticAV Old hotspot:802-11-wireless\n"
        "Jones lab:802-11-wireless\n"                  # not made by setup
        "Wired connection 1:802-3-ethernet\n"
    ), "")])
    return nmcli


@pytest.mark.asyncio
async def test_the_root_job_forgets_setup_networks_and_clears_the_request(tmp_path):
    request = tmp_path / "wifi-reset.request"
    request.touch()
    nmcli = _nmcli()

    assert await reset_wifi.run(request, Wifi(runner=nmcli)) == 0

    assert _deleted(nmcli) == ["AuthenticAV Office", "AuthenticAV Old hotspot"]
    assert not request.exists()  # or the path unit would start the job again at once


@pytest.mark.asyncio
async def test_the_root_job_clears_the_request_even_if_it_fails(tmp_path):
    class Broken:
        async def forget_all_setups(self):
            raise RuntimeError("nmcli exploded")

    request = tmp_path / "wifi-reset.request"
    request.touch()

    with pytest.raises(RuntimeError):
        await reset_wifi.run(request, Broken())

    assert not request.exists()


def test_the_root_job_needs_exactly_one_argument(capsys):
    assert reset_wifi.main(["reset_wifi"]) == 2
    assert "usage" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_forgetting_counts_only_deletions_that_worked():
    nmcli = _nmcli()
    nmcli.on("connection", "delete", results=[(0, "", ""), (1, "", "Error: not authorized")])

    assert await Wifi(runner=nmcli).forget_all_setups() == 1


@pytest.mark.asyncio
async def test_forgetting_does_nothing_when_networkmanager_cannot_be_asked():
    nmcli = FakeNmcli()
    nmcli.on("connection", "show", results=[FileNotFoundError("nmcli")])  # e.g. a dev PC

    assert await Wifi(runner=nmcli).forget_all_setups() == 0
    assert _deleted(nmcli) == []


@pytest.mark.asyncio
async def test_permission_check_reads_the_modify_rule():
    assert await Wifi(runner=_nmcli(True)).can_modify_profiles() is True
    assert await Wifi(runner=_nmcli(False)).can_modify_profiles() is False

    broken = FakeNmcli()
    broken.on("general", results=[FileNotFoundError("nmcli")])
    assert await Wifi(runner=broken).can_modify_profiles() is False
