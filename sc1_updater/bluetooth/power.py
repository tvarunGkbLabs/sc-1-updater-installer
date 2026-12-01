"""Keeps the Bluetooth radio on.

The updater is how the SC-1 receives its software, so a unit whose Bluetooth got switched off
must not stay deaf. Three things can switch it off, and all three are undone here:

- rfkill: the SC-1 image ships with the radios soft-blocked, and `rfkill block` does it later
- BlueZ: the adapter's Powered property is false (`bluetoothctl power off`, a radio reset)
- the adapter is not there yet at boot (a USB dongle, the kernel still loading): the service
  then exits with a clear message and systemd tries again with a growing pause

Nothing can be done for a unit with no Bluetooth chip at all (a Compute Module without the
wireless part): adapter_present() says so, and the service logs it instead of looping silently.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

import structlog
from dbus_fast import Variant

from sc1_updater.onboarding.wifi import Runner, run_command

log = structlog.get_logger()

ADAPTER_INTERFACE = "org.bluez.Adapter1"
CHECK_INTERVAL_SECONDS = 30.0
SYSFS_BLUETOOTH = Path("/sys/class/bluetooth")


def adapter_present(adapter: str = "hci0", root: Path = SYSFS_BLUETOOTH) -> bool:
    """Does the kernel know a Bluetooth adapter of this name?"""
    return (root / adapter).exists()


async def unblock_radio(run: Runner = run_command) -> bool:
    """`rfkill unblock bluetooth`. True when the command ran (not a promise that a radio exists)."""
    try:
        code, _out, err = await run(["rfkill", "unblock", "bluetooth"], 5)
    except (OSError, asyncio.TimeoutError) as exc:
        log.warning("bluetooth_unblock_failed", error=type(exc).__name__)
        return False
    if code != 0:
        log.warning("bluetooth_unblock_failed", code=code, error=err.strip()[:100])
    return code == 0


async def keep_on(
    adapter_props,
    *,
    on_switched_on: Callable[[], object] | None = None,
    run: Runner = run_command,
    interval: float = CHECK_INTERVAL_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Forever: when the adapter is found switched off, switch it on again.

    A radio that was off lost the advertisement and the registered service with it, so
    `on_switched_on` is called afterwards: the service passes the bus's disconnect, which ends
    it cleanly and lets systemd start it again with everything registered anew.

    `adapter_props` is the adapter's org.freedesktop.DBus.Properties interface.
    """
    while True:
        await sleep(interval)
        try:
            powered = await adapter_props.call_get(ADAPTER_INTERFACE, "Powered")
            if powered.value:
                continue
            log.warning("bluetooth_was_off", note="switching it on")
            await unblock_radio(run)
            await adapter_props.call_set(ADAPTER_INTERFACE, "Powered", Variant("b", True))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # bluetoothd restarting: the service restarts with it
            log.warning("bluetooth_power_check_failed", error=type(exc).__name__)
            continue
        if on_switched_on is not None:
            on_switched_on()
