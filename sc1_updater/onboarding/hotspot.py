"""Keep the SC-1 reachable from a phone when there is no other Wi-Fi.

On a single-switch site there is no router, and often no Wi-Fi the phone and
the SC-1 share. The SC-1 image has its own hotspot: NetworkManager profile
"sc1-wifi-ap", SSID Authentic-SC1, the SC-1 at 192.168.50.1. Its autoconnect
was off, so it ran only after someone typed `sc1-wifi-mode ap`, and a power cut
left the site with no way in. Office, 2026-11-17: the SC-1 restarted with the
boxes and the phone found no hotspot.

This runs as root (authenticav-hotspot.service) and does two things:

1. Makes NetworkManager start the hotspot at power-on: autoconnect on, with a
   priority set by HOTSPOT_MODE that decides whether a Wi-Fi saved by Bluetooth
   setup wins instead. The profile is rewritten only when it differs, so the SD
   card is written once, not at every boot.
2. Watches wlan0. When it has had no connection for IDLE_CHECKS checks in a row
   (a failed join, a router switched off, the hotspot taken down by hand) it
   starts the hotspot. It never takes down a connection that is up, so a Wi-Fi
   joined through Bluetooth setup stays until it drops.

The radio is shared: while the hotspot runs the SC-1 is on no other Wi-Fi.

    python -m sc1_updater.onboarding.hotspot
"""
import asyncio
import sys

import structlog

from sc1_updater.config import settings
from sc1_updater.onboarding.wifi import Runner, Sleep, run_command

log = structlog.get_logger()

INTERFACE = "wlan0"
CHECK_SECONDS = 30.0
# Idle this many checks in a row (about a minute) before the hotspot starts.
# A Bluetooth join passes through "disconnected" for a few seconds between
# attempts; one idle reading must not cut it short.
IDLE_CHECKS = 2
UP_TIMEOUT = 40
# NetworkManager starts the highest-priority profile it can at power-on.
# Profiles saved by Bluetooth setup have the default priority, 0.
PRIORITY = {"always": 100, "fallback": -10}
# NetworkManager device states with no connection: unavailable (radio off),
# disconnected, failed.
_IDLE_STATES = {20, 30, 120}


def parse_state(text: str) -> int | None:
    """'30 (disconnected)' -> 30."""
    first = (text or "").strip().split(" ", 1)[0]
    return int(first) if first.isdigit() else None


class HotspotKeeper:
    def __init__(self, run: Runner = run_command, sleep: Sleep = asyncio.sleep,
                 mode: str | None = None, profile: str | None = None,
                 interface: str = INTERFACE) -> None:
        self._run = run
        self._sleep = sleep
        self.mode = mode or settings.hotspot_mode
        self.profile = profile or settings.hotspot_connection
        self.interface = interface
        self._idle = 0
        self._missing_logged = False

    async def ensure_autostart(self) -> bool:
        """Turn the hotspot's autoconnect on at the mode's priority. False if it can't."""
        code, out, err = await self._run(
            ["nmcli", "-g", "connection.autoconnect,connection.autoconnect-priority",
             "connection", "show", self.profile], 10)
        if code != 0:
            if not self._missing_logged:  # retried every round; said once
                log.error("hotspot_profile_missing", profile=self.profile, error=err.strip())
                self._missing_logged = True
            return False
        self._missing_logged = False
        current = [line.strip() for line in out.splitlines()][:2]
        wanted = str(PRIORITY[self.mode])
        if current == ["yes", wanted]:
            return True
        code, _, err = await self._run(
            ["nmcli", "connection", "modify", self.profile,
             "connection.autoconnect", "yes", "connection.autoconnect-priority", wanted], 15)
        if code != 0:
            log.error("hotspot_autostart_not_set", profile=self.profile, error=err.strip())
            return False
        log.info("hotspot_autostart_set", profile=self.profile, priority=wanted, was=current)
        return True

    async def wifi_state(self) -> tuple[int | None, str]:
        """(NetworkManager state of wlan0, name of its connection or '')."""
        code, out, _ = await self._run(
            ["nmcli", "-g", "GENERAL.STATE,GENERAL.CONNECTION", "device", "show", self.interface], 10)
        if code != 0:
            return None, ""
        lines = out.splitlines() + ["", ""]
        return parse_state(lines[0]), lines[1].strip()

    async def check_once(self) -> bool:
        """One watchdog round. True when it started the hotspot."""
        state, _ = await self.wifi_state()
        if state not in _IDLE_STATES:  # connected, joining, or unreadable: hands off
            self._idle = 0
            return False
        self._idle += 1
        if self._idle < IDLE_CHECKS:
            return False
        self._idle = 0
        if state == 20:  # the radio is off
            await self._run(["nmcli", "radio", "wifi", "on"], 10)
        code, _, err = await self._run(["nmcli", "connection", "up", self.profile], UP_TIMEOUT)
        if code != 0:
            log.warning("hotspot_start_failed", profile=self.profile, error=err.strip())
            return False
        log.info("hotspot_started", profile=self.profile, reason="wifi idle")
        return True

    async def run_forever(self) -> None:
        if self.mode == "off":
            log.info("hotspot_keeper_off")
            return
        log.info("hotspot_keeper_started", mode=self.mode, profile=self.profile)
        autostart = False
        while True:
            try:
                autostart = autostart or await self.ensure_autostart()
                if autostart:
                    await self.check_once()
            except Exception as exc:  # one bad round must not end the watch
                log.warning("hotspot_check_failed", error=repr(exc))
            await self._sleep(CHECK_SECONDS)


def main() -> int:
    asyncio.run(HotspotKeeper().run_forever())
    return 0


if __name__ == "__main__":
    sys.exit(main())
