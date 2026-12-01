"""Wi-Fi on the SC-1 through NetworkManager's `nmcli`.

On the SC-1, Ethernet (eth0) is managed by systemd-networkd and is "unmanaged"
as far as NetworkManager is concerned, so joining Wi-Fi never touches the cable
carrying the AV network and the SSH session.

Commands run without a shell, so an SSID or password containing quotes, `$` or
spaces reaches nmcli exactly as typed. nmcli picks the security type (WPA2,
WPA3, transition mode) from the scan, which is why it's used rather than
building NetworkManager settings by hand. The password does appear in nmcli's
argv for the few seconds of the join. On the SC-1 only root and admin can see
other processes, so this is accepted.

Each join saves a NetworkManager profile named "AuthenticAV <SSID>". Once a join
succeeds, the profiles earlier setups saved are deleted, so the unit keeps only
the Wi-Fi it was last given and can't drift back to an old one (an installer's
hotspot, a previous building). A failed join deletes only its own profile, so
the Wi-Fi that was working stays. Profiles not made by setup are left alone.
"""
import asyncio
from collections.abc import Awaitable, Callable

from sc1_updater.bluetooth import contract

# (argv, timeout seconds) -> (returncode, stdout, stderr)
Runner = Callable[[list[str], float], Awaitable[tuple[int, str, str]]]
Sleep = Callable[[float], Awaitable[None]]

# The app gives up on the network-list read after 25 s, so the worst case here
# (RESCAN + CACHED + the pause below) must stay well under that.
RESCAN_TIMEOUT = 12
CACHED_TIMEOUT = 5
EMPTY_RETRY_DELAY = 2  # NetworkManager's cache can be empty for a moment after a Wi-Fi change
CONNECT_WAIT = 40  # nmcli --wait: how long NetworkManager may take to associate and get an IP
IP_WAIT = 10  # after "connected", how long to wait for the DHCP address to show up
# A join can fail because the radio was busy (it was still trying an old network),
# not because anything is wrong with the network or password. Try a few times
# before telling the person.
JOIN_ATTEMPTS = 3
JOIN_RETRY_DELAY = 3
CONNECTION_PREFIX = "AuthenticAV "  # names the NetworkManager profiles setup saves
WIFI_TYPE = "802-11-wireless"


def connection_name(ssid: str) -> str:
    return CONNECTION_PREFIX + ssid


async def run_command(argv: list[str], timeout: float) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


def split_terse(line: str) -> list[str]:
    """Split one line of `nmcli -t` output. Values escape ':' as '\\:' and '\\' as '\\\\'."""
    fields, current, escaped = [], [], False
    for ch in line:
        if escaped:
            current.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            fields.append("".join(current))
            current = []
        else:
            current.append(ch)
    fields.append("".join(current))
    return fields


def parse_networks(output: str) -> list[dict]:
    """`nmcli -t -f SSID,SIGNAL,SECURITY device wifi list` -> what the app shows.

    Hidden networks (empty SSID) are dropped. An SSID broadcast on both 2.4 GHz
    and 5 GHz appears once, with its best signal. Strongest first.
    """
    best: dict[str, dict] = {}
    for line in output.splitlines():
        if not line.strip():
            continue
        parts = split_terse(line)
        if len(parts) < 3:
            continue
        ssid, signal, security = parts[0], parts[1], parts[2]
        if not ssid:
            continue
        try:
            strength = int(signal)
        except ValueError:
            strength = 0
        secure = security.strip() not in ("", "--")
        if ssid not in best or strength > best[ssid]["signal"]:
            best[ssid] = {"ssid": ssid, "signal": strength, "secure": secure}
    return sorted(best.values(), key=lambda n: (-n["signal"], n["ssid"]))


def classify_error(text: str) -> str:
    lowered = text.lower()
    if "secrets were required" in lowered or "psk: property is invalid" in lowered:
        return contract.ERROR_WRONG_PASSWORD
    if "no network with ssid" in lowered:
        return contract.ERROR_NOT_FOUND
    if "timeout" in lowered or "timed out" in lowered:
        return contract.ERROR_TIMEOUT
    return contract.ERROR_UNKNOWN


class ScanFailed(Exception):
    """nmcli could not list networks at all. Not the same as "none in range"."""


_RETRYABLE_JOIN_ERRORS = (contract.ERROR_NOT_FOUND, contract.ERROR_UNKNOWN)


class Wifi:
    def __init__(self, iface: str = "wlan0", runner: Runner = run_command,
                 sleep: Sleep = asyncio.sleep) -> None:
        self.iface = iface
        self._run = runner
        self._sleep = sleep
        self._last_seen: set[str] = set()

    async def scan(self) -> list[dict]:
        """Networks in range, strongest first. Raises ScanFailed when nmcli itself
        fails, so the caller can keep showing the last good list instead of an
        empty one."""
        base = ["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list",
                "ifname", self.iface, "--rescan"]
        try:
            code, out, err = await self._run(base + ["yes"], RESCAN_TIMEOUT)
        except asyncio.TimeoutError:
            code, out, err = 1, "", "rescan timed out"
        if code != 0:
            # NetworkManager refuses back-to-back rescans, and rescans while it is
            # busy joining; its cached list is still good.
            code, out, err = await self._run(base + ["no"], CACHED_TIMEOUT)
        if code != 0:
            raise ScanFailed(err.strip() or f"nmcli exited {code}")
        networks = parse_networks(out)
        if not networks:
            await self._sleep(EMPTY_RETRY_DELAY)
            code, out, _ = await self._run(base + ["no"], CACHED_TIMEOUT)
            if code == 0:
                networks = parse_networks(out)
        if networks:  # an empty answer must not make every join look like a hidden network
            self._last_seen = {n["ssid"] for n in networks}
        return networks

    async def connect(self, ssid: str, password: str) -> tuple[bool, str | None, str | None]:
        """Join `ssid`. Returns (ok, ip, error code)."""
        name = connection_name(ssid)
        for attempt in range(1, JOIN_ATTEMPTS + 1):
            result = await self._join_once(ssid, password, name)
            if result[0] or result[2] not in _RETRYABLE_JOIN_ERRORS or attempt == JOIN_ATTEMPTS:
                return result
            await self._sleep(JOIN_RETRY_DELAY)
        return result  # not reached

    async def _join_once(self, ssid: str, password: str, name: str) -> tuple[bool, str | None, str | None]:
        # An earlier attempt may have left a profile with an old password behind.
        await self._forget(name)
        argv = ["nmcli", "--wait", str(CONNECT_WAIT), "device", "wifi", "connect", ssid,
                "ifname", self.iface, "name", name]
        if password:
            argv += ["password", password]
        if ssid not in self._last_seen:
            argv += ["hidden", "yes"]  # typed by hand, not in the last scan
        try:
            code, out, err = await self._run(argv, CONNECT_WAIT + 10)
        except asyncio.TimeoutError:
            await self._forget(name)
            return False, None, contract.ERROR_TIMEOUT
        if code != 0:
            # Leave no profile with a bad password, or NetworkManager keeps retrying it.
            await self._forget(name)
            return False, None, classify_error(err + out)
        await self._forget_other_setups(keep=name)
        return True, await self._wait_for_ip(), None

    async def current(self) -> dict:
        """What the Wi-Fi interface is joined to right now."""
        _, out, _ = await self._run(
            ["nmcli", "-g", "GENERAL.STATE,GENERAL.CONNECTION,IP4.ADDRESS",
             "device", "show", self.iface],
            10,
        )
        lines = out.splitlines() + ["", "", ""]
        state, connection, addresses = lines[0], lines[1], lines[2]
        if not state.startswith("100"):  # 100 = connected
            return {"ssid": None, "ip": None}
        first = addresses.split("|")[0].strip()
        name = connection.replace("\\:", ":").replace("\\\\", "\\")  # -g escapes like -t
        # Profiles setup saved carry a prefix. Others are usually named after the SSID.
        ssid = name.removeprefix(CONNECTION_PREFIX)
        return {"ssid": ssid or None, "ip": first.split("/")[0] or None}

    async def _wait_for_ip(self) -> str | None:
        for _ in range(IP_WAIT):
            ip = (await self.current())["ip"]
            if ip:
                return ip
            await self._sleep(1)
        return None

    async def saved_setups(self) -> list[str] | None:
        """Names of the Wi-Fi profiles setup saved, or None if NetworkManager can't be asked."""
        try:
            code, out, _ = await self._run(["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show"], 10)
        except (asyncio.TimeoutError, OSError):
            return None
        if code != 0:
            return None
        names = []
        for line in out.splitlines():
            fields = split_terse(line)
            if len(fields) >= 2 and fields[1] == WIFI_TYPE and fields[0].startswith(CONNECTION_PREFIX):
                names.append(fields[0])
        return names

    async def can_modify_profiles(self) -> bool:
        """Whether this process may delete NetworkManager profiles. A service that
        isn't root needs a polkit rule for it; asking first beats failing halfway."""
        try:
            code, out, _ = await self._run(["nmcli", "-t", "-f", "PERMISSION,VALUE", "general", "permissions"], 10)
        except (asyncio.TimeoutError, OSError):
            return False
        wanted = ["org.freedesktop.NetworkManager.settings.modify.system", "yes"]
        return code == 0 and any(split_terse(line)[:2] == wanted for line in out.splitlines())

    async def forget_all_setups(self) -> int:
        """Delete every profile setup saved (factory reset). Returns how many are gone."""
        names = await self.saved_setups() or []
        return sum([await self._forget(name) for name in names])

    async def _forget(self, name: str) -> bool:
        try:
            code, _, _ = await self._run(["nmcli", "connection", "delete", "id", name], 10)
        except asyncio.TimeoutError:
            return False
        return code == 0

    async def _forget_other_setups(self, keep: str) -> None:
        # Stale profiles are untidy, not harmful; the next join retries.
        for name in await self.saved_setups() or []:
            if name != keep:
                await self._forget(name)
