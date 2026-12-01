"""Entry point: `python -m sc1_updater` (run by sc1-updater.service, as root).

Settings come from the environment (install/sc1-updater.service, /etc/sc1-updater.env):
- CONTROLLER_DIR: the controller's code folder, where updates are installed
- BLE_SETUP_ADAPTER: Bluetooth adapter (default hci0)
- BLE_SETUP_WIFI_IFACE: Wi-Fi interface (default wlan0)
- SETUP_CODE_FILE: file holding the unit's setup code, the one printed on its
  sticker (default /etc/authenticav/setup-code). If it's missing or empty,
  setup is open.

It switches Bluetooth on when it is off, and keeps it on (bluetooth/power.py).
"""
import asyncio
import os
import re
import signal
import socket
import sys
from pathlib import Path

import structlog

from sc1_updater.bluetooth import contract, power
from sc1_updater.bluetooth.gatt import run
from sc1_updater.onboarding.setup import SetupController
from sc1_updater.onboarding.wifi import Wifi
from sc1_updater.updater.installer import Layout
from sc1_updater.updater.receiver import UpdateReceiver

log = structlog.get_logger()

DEFAULT_CODE_FILE = "/etc/authenticav/setup-code"


def local_name(hostname: str) -> str:
    """'SC1-2063' -> 'Authentic SC-1 2063', so two units nearby are told apart."""
    match = re.search(r"(\d+)$", hostname)
    return f"{contract.NAME_PREFIX} {match.group(1) if match else hostname}"


def read_setup_code(path: str) -> str | None:
    try:
        code = Path(path).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        # Unreadable is not the same as absent: refuse to start open by accident.
        raise SystemExit(f"cannot read setup code file {path}: {exc}") from exc
    return code or None


async def main() -> int:
    # `systemctl stop` sends SIGTERM, which by default ends Python without
    # running `finally`. Cancelling instead lets `run` remove its advertisement.
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    adapter = os.environ.get("BLE_SETUP_ADAPTER", "hci0")
    if not power.adapter_present(adapter):
        # No chip (a Compute Module without the wireless part) or not there yet at boot.
        # systemd starts us again with a growing pause; the journal says why.
        log.error("no_bluetooth_adapter", adapter=adapter,
                  hint="this unit has no Bluetooth chip, or it is not ready yet; phone updates need one")
        return 1
    await power.unblock_radio()
    hostname = socket.gethostname()
    controller = SetupController(
        Wifi(iface=os.environ.get("BLE_SETUP_WIFI_IFACE", "wlan0")),
        name=hostname,
        setup_code=read_setup_code(os.environ.get("SETUP_CODE_FILE", DEFAULT_CODE_FILE)),
    )
    # Software updates over Bluetooth: the phone writes an update package, the installer applies it.
    controller.update = UpdateReceiver(Layout.from_env(), authorize=controller.require_authorized)
    await controller.update.startup()  # finish an update that a power cut interrupted
    await controller.load_initial_status()
    try:
        await run(controller, local_name(hostname), adapter=adapter)
    except asyncio.CancelledError:
        log.info("ble_setup_stopped", reason="SIGTERM")
        return 0
    log.warning("ble_setup_stopped", note="bus connection dropped")
    return 1  # systemd restarts us


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
