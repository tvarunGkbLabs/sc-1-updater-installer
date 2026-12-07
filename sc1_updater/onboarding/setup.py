"""Setup logic, independent of Bluetooth so it can be tested on any machine.

The GATT layer (gatt.py) only moves bytes. This module decides what those
bytes say, who may change the Wi-Fi, and runs the Wi-Fi join.

Setup code: when the unit has a code (printed on its sticker, stored in
SETUP_CODE_FILE), a phone must write the right code before its credentials are
accepted. That stops anyone in Bluetooth range from moving the SC-1 onto their
own network. Without a code file, setup is open, which suits the lab.
"""
import asyncio
import hmac
import json
import time
from collections.abc import Callable

import structlog

from sc1_updater.bluetooth import contract
from sc1_updater.onboarding.wifi import Wifi

log = structlog.get_logger()

MAX_CODE_ATTEMPTS = 5
LOCKOUT_SECONDS = 300
AUTHORIZATION_SECONDS = 600  # how long a correct code lets that phone write credentials


class SetupBusy(Exception):
    """A Wi-Fi join is already running."""


class InvalidRequest(Exception):
    """The write can't be acted on (bad JSON or fields)."""


class NotAuthorized(Exception):
    """A setup code is required and this phone hasn't given the right one."""


class LockedOut(Exception):
    """Too many wrong codes; setup is locked for a while."""


def _dump(value) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


def _load_object(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidRequest("not JSON") from exc
    if not isinstance(data, dict):
        raise InvalidRequest("expected a JSON object")
    return data


def fit_networks(networks: list[dict], limit: int = contract.MAX_VALUE_LEN) -> bytes:
    """Encode the list, dropping the weakest networks until it fits one attribute."""
    kept = list(networks)
    payload = _dump(kept)
    while len(payload) > limit and kept:
        kept.pop()
        payload = _dump(kept)
    return payload


def parse_credentials(raw: bytes) -> tuple[str, str]:
    data = _load_object(raw)
    ssid, password = data.get("ssid"), data.get("password", "")
    if not isinstance(ssid, str) or not ssid or len(ssid.encode()) > 32:
        raise InvalidRequest("ssid must be 1-32 bytes")
    if not isinstance(password, str) or len(password) > 64:
        raise InvalidRequest("password must be a string of at most 64 characters")
    return ssid, password


class SetupController:
    def __init__(
        self,
        wifi: Wifi,
        name: str,
        setup_code: str | None = None,
        on_status: Callable[[bytes], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        update=None,
    ) -> None:
        self.wifi = wifi
        self.name = name
        self.on_status = on_status
        self.update = update  # an UpdateReceiver, or None for a unit that cannot take updates
        self._code = setup_code or None
        self._clock = clock
        self._status = {"state": contract.STATE_IDLE, "ssid": None, "ip": None, "error": None}
        self._task: asyncio.Task | None = None
        self._networks = b"[]"
        self._have_networks = False  # whether _networks came from a scan that found something
        self._authorized: dict[str, float] = {}  # BLE device path -> expiry
        self._failed_codes = 0
        self._locked_until = 0.0

    @property
    def code_required(self) -> bool:
        return self._code is not None

    @property
    def joining(self) -> bool:
        return self._task is not None and not self._task.done()

    async def load_initial_status(self) -> None:
        """After a restart, report the Wi-Fi the unit is already on."""
        try:
            current = await self.wifi.current()
        except Exception as exc:
            log.warning("wifi_status_unavailable", error=repr(exc))
            return
        if current["ip"]:
            self._set(state=contract.STATE_CONNECTED, ssid=current["ssid"], ip=current["ip"])

    # --- reads ---------------------------------------------------------------

    def status_bytes(self) -> bytes:
        return _dump(self._status)

    async def info_bytes(self) -> bytes:
        try:
            current = await self.wifi.current()
        except Exception as exc:
            log.warning("wifi_status_unavailable", error=repr(exc))
            current = {"ssid": None, "ip": None}
        info = {
            "name": self.name,
            "version": contract.CONTRACT_VERSION,
            "configured": current["ip"] is not None,
            "wifi_ssid": current["ssid"],
            "ip": current["ip"],
            "code_required": self.code_required,
        }
        if self.update is not None:
            info["update"] = self.update.info()
        return _dump(info)

    async def networks_bytes(self) -> bytes:
        # Scanning while associating can derail the join; serve the last list.
        if self.joining:
            return self._networks
        try:
            found = await self.wifi.scan()
        except Exception as exc:
            log.warning("wifi_scan_failed", error=repr(exc))
            return self._networks
        if found or not self._have_networks:
            self._networks = fit_networks(found)
            self._have_networks = bool(found)
        else:
            # An empty scan right after a good one is the radio being busy, not the
            # networks vanishing. Showing "no networks" would strand the person.
            log.warning("wifi_scan_empty_kept_last_list")
        return self._networks

    # --- writes --------------------------------------------------------------

    def authorize(self, raw: bytes, device: str) -> None:
        """Check a setup code written by `device`. Raises unless it's right."""
        now = self._clock()
        if now < self._locked_until:
            raise LockedOut(f"try again in {int(self._locked_until - now) + 1} s")
        if self._code is None:
            return
        code = _load_object(raw).get("code")
        if isinstance(code, str) and hmac.compare_digest(code.encode(), self._code.encode()):
            self._failed_codes = 0
            self._authorized[device] = now + AUTHORIZATION_SECONDS
            log.info("setup_code_accepted", device=device)
            return
        self._failed_codes += 1
        log.warning("setup_code_rejected", device=device, attempt=self._failed_codes)
        if self._failed_codes >= MAX_CODE_ATTEMPTS:
            self._failed_codes = 0
            self._locked_until = now + LOCKOUT_SECONDS
            raise LockedOut(f"too many wrong codes, locked for {LOCKOUT_SECONDS} s")
        raise NotAuthorized("wrong setup code")

    def require_authorized(self, device: str) -> None:
        """Raise NotAuthorized unless no code is needed or `device` gave the right one lately."""
        if self._code is None:
            return
        now = self._clock()
        expiry = self._authorized.get(device)
        if expiry is None or now >= expiry:
            self._authorized.pop(device, None)
            raise NotAuthorized("write the setup code first")
        # 10 minutes since this phone was last heard, not since it gave the code: an update sent over
        # a slow link takes longer than that, and must not be cut off in the middle of its transfer.
        self._authorized[device] = now + AUTHORIZATION_SECONDS

    def submit(self, raw: bytes, device: str = "") -> None:
        """Start joining the Wi-Fi in `raw`. Returns at once; progress arrives via Status."""
        self.require_authorized(device)
        ssid, password = parse_credentials(raw)
        if self.joining:
            raise SetupBusy()
        self._set(state=contract.STATE_CONNECTING, ssid=ssid, ip=None, error=None)
        log.info("wifi_join_started", ssid=ssid)  # never log the password
        self._task = asyncio.create_task(self._join(ssid, password))

    async def _join(self, ssid: str, password: str) -> None:
        try:
            ok, ip, error = await self.wifi.connect(ssid, password)
        except Exception as exc:  # a crash must still end in a status the app can show
            log.warning("wifi_join_crashed", ssid=ssid, error=repr(exc))
            ok, ip, error = False, None, contract.ERROR_UNKNOWN
        if ok:
            self._set(state=contract.STATE_CONNECTED, ip=ip, error=None)
            log.info("wifi_join_succeeded", ssid=ssid, ip=ip)
        else:
            self._set(state=contract.STATE_FAILED, ip=None, error=error)
            log.warning("wifi_join_failed", ssid=ssid, error=error)

    def _set(self, **changes) -> None:
        self._status.update(changes)
        if self.on_status:
            self.on_status(self.status_bytes())
