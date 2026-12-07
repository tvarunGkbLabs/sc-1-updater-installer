import asyncio
import json

import pytest
from dbus_fast import DBusError, Variant

from sc1_updater.bluetooth import contract
from sc1_updater.__main__ import local_name, read_setup_code
from sc1_updater.bluetooth.gatt import Characteristic, ReadSnapshot, WriteAssembler, build
from sc1_updater.onboarding.setup import (
    MAX_CODE_ATTEMPTS, InvalidRequest, LockedOut, NotAuthorized, SetupBusy,
    SetupController, fit_networks, parse_credentials,
)
from sc1_updater.onboarding.wifi import Wifi, ScanFailed, classify_error, parse_networks, split_terse

# `nmcli -t -f SSID,SIGNAL,SECURITY device wifi list` as the office SC-1 prints it.
SCAN = (
    "GKB_D-Link_4G_EXT:100:WPA2\n"
    "GKB_D-Link_5G_EXT:100:WPA2\n"
    ":60:WPA2\n"                      # hidden network
    "GKB_JIO_5G:50:WPA2\n"
    "GKB_JIO_5G:72:WPA2\n"            # same SSID on the other band, stronger
    "Cafe\\:Guest:40:\n"              # ':' in an SSID, open network
)


# --- wifi.py ----------------------------------------------------------------

class FakeNmcli:
    """Answers nmcli calls by matching words in argv; records every call."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.rules: list[tuple[tuple[str, ...], list]] = []

    def on(self, *words, results):
        self.rules.append((words, list(results)))

    async def __call__(self, argv, timeout):
        self.calls.append(argv)
        for words, results in self.rules:
            if all(w in argv for w in words):
                result = results.pop(0) if len(results) > 1 else results[0]
                if isinstance(result, BaseException):
                    raise result
                return result
        return 0, "", ""


async def _no_sleep(_):
    return None


def test_split_terse_unescapes_colons_and_backslashes():
    assert split_terse("My\\:Net:80:WPA2") == ["My:Net", "80", "WPA2"]
    assert split_terse("A\\\\B:1:") == ["A\\B", "1", ""]


def test_parse_networks_hides_hidden_merges_bands_and_sorts_by_signal():
    assert parse_networks(SCAN) == [
        {"ssid": "GKB_D-Link_4G_EXT", "signal": 100, "secure": True},
        {"ssid": "GKB_D-Link_5G_EXT", "signal": 100, "secure": True},
        {"ssid": "GKB_JIO_5G", "signal": 72, "secure": True},
        {"ssid": "Cafe:Guest", "signal": 40, "secure": False},
    ]


@pytest.mark.parametrize("text, code", [
    ("Error: Connection activation failed: (7) Secrets were required, but not provided.",
     contract.ERROR_WRONG_PASSWORD),
    ("Error: 802-11-wireless-security.psk: property is invalid.", contract.ERROR_WRONG_PASSWORD),
    ("Error: No network with SSID 'Office' found.", contract.ERROR_NOT_FOUND),
    ("Error: Timeout expired (40 seconds)", contract.ERROR_TIMEOUT),
    ("Error: something else entirely", contract.ERROR_UNKNOWN),
])
def test_classify_error(text, code):
    assert classify_error(text) == code


@pytest.mark.asyncio
async def test_scan_falls_back_to_cached_list_when_rescan_is_refused():
    nmcli = FakeNmcli()
    nmcli.on("--rescan", "yes", results=[(1, "", "Error: Scanning not allowed immediately")])
    nmcli.on("--rescan", "no", results=[(0, SCAN, "")])

    networks = await Wifi(runner=nmcli).scan()

    assert [n["ssid"] for n in networks][:2] == ["GKB_D-Link_4G_EXT", "GKB_D-Link_5G_EXT"]


@pytest.mark.asyncio
async def test_scan_raises_when_nmcli_cannot_list_at_all():
    nmcli = FakeNmcli()
    nmcli.on("--rescan", "yes", results=[(1, "", "Error: Scanning not allowed while activating")])
    nmcli.on("--rescan", "no", results=[(1, "", "Error: NetworkManager is not running")])

    with pytest.raises(ScanFailed):
        await Wifi(runner=nmcli).scan()


@pytest.mark.asyncio
async def test_scan_survives_a_rescan_that_times_out():
    nmcli = FakeNmcli()
    nmcli.on("--rescan", "yes", results=[asyncio.TimeoutError()])
    nmcli.on("--rescan", "no", results=[(0, SCAN, "")])

    networks = await Wifi(runner=nmcli).scan()

    assert networks[0]["ssid"] == "GKB_D-Link_4G_EXT"


@pytest.mark.asyncio
async def test_scan_asks_the_cache_again_when_it_comes_back_empty():
    nmcli = FakeNmcli()
    nmcli.on("--rescan", "yes", results=[(0, "", "")])
    nmcli.on("--rescan", "no", results=[(0, SCAN, "")])

    networks = await Wifi(runner=nmcli, sleep=_no_sleep).scan()

    assert len(networks) == 4


@pytest.mark.asyncio
async def test_empty_scan_does_not_turn_a_known_network_into_a_hidden_one():
    nmcli = FakeNmcli()
    nmcli.on("--rescan", "yes", results=[(0, "Office:90:WPA2\n", ""), (0, "", "")])
    nmcli.on("--rescan", "no", results=[(0, "", "")])
    nmcli.on("device", "show", results=[(0, "100 (connected)\nOffice\n10.0.0.9/24\n", "")])
    wifi = Wifi(runner=nmcli, sleep=_no_sleep)
    await wifi.scan()
    assert await wifi.scan() == []  # radio busy: nothing found this time

    await wifi.connect("Office", "password1")

    join = next(c for c in nmcli.calls if "connect" in c)
    assert "hidden" not in join


@pytest.mark.asyncio
async def test_join_is_retried_when_the_network_was_not_found_yet():
    nmcli = FakeNmcli()
    nmcli.on("wifi", "connect", results=[
        (10, "", "Error: No network with SSID 'Office' found."),
        (0, "", ""),
    ])
    nmcli.on("device", "show", results=[(0, "100 (connected)\nAuthenticAV Office\n10.0.0.9/24\n", "")])
    wifi = Wifi(runner=nmcli, sleep=_no_sleep)

    ok, ip, error = await wifi.connect("Office", "password1")

    assert (ok, ip, error) == (True, "10.0.0.9", None)
    assert sum(1 for c in nmcli.calls if c[:4] == ["nmcli", "--wait", "40", "device"]) == 2


@pytest.mark.asyncio
async def test_join_gives_up_after_the_attempts_and_reports_the_last_error():
    nmcli = FakeNmcli()
    nmcli.on("wifi", "connect", results=[(10, "", "Error: No network with SSID 'Office' found.")])
    wifi = Wifi(runner=nmcli, sleep=_no_sleep)

    assert await wifi.connect("Office", "password1") == (False, None, contract.ERROR_NOT_FOUND)
    assert sum(1 for c in nmcli.calls if c[:4] == ["nmcli", "--wait", "40", "device"]) == 3


@pytest.mark.asyncio
async def test_wrong_password_is_not_retried():
    nmcli = FakeNmcli()
    nmcli.on("wifi", "connect", results=[(10, "", "Error: Connection activation failed: "
                                          "(7) Secrets were required, but not provided.")])
    wifi = Wifi(runner=nmcli, sleep=_no_sleep)

    assert await wifi.connect("Office", "wrong") == (False, None, contract.ERROR_WRONG_PASSWORD)
    assert sum(1 for c in nmcli.calls if c[:4] == ["nmcli", "--wait", "40", "device"]) == 1


@pytest.mark.asyncio
async def test_connect_passes_password_as_its_own_argument_and_waits_for_ip():
    nmcli = FakeNmcli()
    nmcli.on("--rescan", "yes", results=[(0, "Office:90:WPA2\n", "")])
    nmcli.on("device", "show", results=[(0, "30 (connecting)\n\n\n", ""),
                                         (0, "100 (connected)\nOffice\n192.168.1.50/24\n", "")])
    wifi = Wifi(runner=nmcli, sleep=_no_sleep)
    await wifi.scan()

    ok, ip, error = await wifi.connect("Office", 'p@ss "word" $HOME')

    assert (ok, ip, error) == (True, "192.168.1.50", None)
    join = next(c for c in nmcli.calls if "connect" in c)
    assert join[join.index("password") + 1] == 'p@ss "word" $HOME'  # no shell, no quoting
    assert join[join.index("name") + 1] == "AuthenticAV Office"
    assert "hidden" not in join
    stale = ["nmcli", "connection", "delete", "id", "AuthenticAV Office"]
    assert nmcli.calls.index(join) > nmcli.calls.index(stale)


def _deleted(nmcli):
    return [c[-1] for c in nmcli.calls if c[:3] == ["nmcli", "connection", "delete"]]


@pytest.mark.asyncio
async def test_successful_join_deletes_only_profiles_earlier_setups_saved():
    nmcli = FakeNmcli()
    nmcli.on("connection", "show", results=[(0, (
        "AuthenticAV Installer hotspot:802-11-wireless\n"
        "AuthenticAV Office:802-11-wireless\n"        # the one just joined
        "Jones lab:802-11-wireless\n"                 # not made by setup
        "Wired connection 1:802-3-ethernet\n"
        "AuthenticAV My\\:Net:802-11-wireless\n"      # ':' escaped by -t
    ), "")])
    wifi = Wifi(runner=nmcli, sleep=_no_sleep)

    ok, _, _ = await wifi.connect("Office", "password1")

    assert ok
    assert _deleted(nmcli) == ["AuthenticAV Office",  # stale copy, before joining
                               "AuthenticAV Installer hotspot", "AuthenticAV My:Net"]


@pytest.mark.asyncio
async def test_wrong_password_reports_and_forgets_the_bad_profile():
    nmcli = FakeNmcli()
    nmcli.on("wifi", "connect", results=[(10, "", "Error: Connection activation failed: "
                                          "(7) Secrets were required, but not provided.")])
    nmcli.on("connection", "show", results=[(0, "AuthenticAV Home:802-11-wireless\n", "")])
    wifi = Wifi(runner=nmcli, sleep=_no_sleep)

    assert await wifi.connect("Office", "wrong-pass") == (False, None, contract.ERROR_WRONG_PASSWORD)
    # Before the attempt, and the failed profile after it. The Wi-Fi that was
    # working (Home) is kept, so NetworkManager goes back to it.
    assert _deleted(nmcli) == ["AuthenticAV Office", "AuthenticAV Office"]


@pytest.mark.asyncio
async def test_network_typed_by_hand_is_joined_as_hidden():
    nmcli = FakeNmcli()
    nmcli.on("device", "show", results=[(0, "100 (connected)\nSecretNet\n10.0.0.9/24\n", "")])
    wifi = Wifi(runner=nmcli, sleep=_no_sleep)

    await wifi.connect("SecretNet", "password1")

    join = next(c for c in nmcli.calls if "connect" in c)
    assert join[-2:] == ["hidden", "yes"]


@pytest.mark.asyncio
async def test_connect_timeout_is_reported():
    nmcli = FakeNmcli()
    nmcli.on("wifi", "connect", results=[asyncio.TimeoutError()])

    assert await Wifi(runner=nmcli).connect("Office", "password1") == (
        False, None, contract.ERROR_TIMEOUT)


@pytest.mark.asyncio
async def test_current_unescapes_name_and_takes_first_address():
    nmcli = FakeNmcli()
    nmcli.on("device", "show", results=[(0, "100 (connected)\nMy\\:Net\n192.168.1.50/24 | 10.0.0.2/8\n", "")])
    assert await Wifi(runner=nmcli).current() == {"ssid": "My:Net", "ip": "192.168.1.50"}

    from_setup = FakeNmcli()  # a profile setup saved: the prefix isn't part of the SSID
    from_setup.on("device", "show", results=[(0, "100 (connected)\nAuthenticAV Office\n10.0.0.2/8\n", "")])
    assert await Wifi(runner=from_setup).current() == {"ssid": "Office", "ip": "10.0.0.2"}

    disconnected = FakeNmcli()
    disconnected.on("device", "show", results=[(0, "30 (disconnected)\n\n\n", "")])
    assert await Wifi(runner=disconnected).current() == {"ssid": None, "ip": None}


# --- setup.py ---------------------------------------------------------------

class FakeWifi:
    def __init__(self, result=(True, "192.168.1.50", None), current=None):
        self.result = result
        self.current_value = current or {"ssid": None, "ip": None}
        self.networks = [{"ssid": "Office", "signal": 90, "secure": True}]
        self.scans = 0
        self.scan_error = None
        self.gate: asyncio.Event | None = None

    async def scan(self):
        self.scans += 1
        if self.scan_error:
            raise self.scan_error
        return self.networks

    async def connect(self, ssid, password):
        if self.gate:
            await self.gate.wait()
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result

    async def current(self):
        return self.current_value


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _controller(wifi=None, code=None, clock=None):
    notes: list[dict] = []
    controller = SetupController(wifi or FakeWifi(), name="SC1-2063", setup_code=code,
                                 on_status=lambda b: notes.append(json.loads(b)),
                                 clock=clock or Clock())
    return controller, notes


CREDS = b'{"ssid":"Office","password":"password1"}'


def test_fit_networks_keeps_the_strongest_within_one_attribute():
    networks = [{"ssid": f"Network-number-{i:02d}-with-a-long-name", "signal": 100 - i, "secure": True}
                for i in range(30)]
    payload = fit_networks(networks)

    assert len(payload) <= contract.MAX_VALUE_LEN
    kept = json.loads(payload)
    assert kept == networks[:len(kept)] and len(kept) > 0


@pytest.mark.parametrize("raw", [
    b"not json", b"[1,2]", b'{"password":"x"}', b'{"ssid":""}',
    ('{"ssid":"' + "é" * 17 + '"}').encode(),  # 34 bytes > 32
    b'{"ssid":"Office","password":5}', ('{"ssid":"a","password":"' + "x" * 65 + '"}').encode(),
])
def test_bad_credentials_are_rejected(raw):
    with pytest.raises(InvalidRequest):
        parse_credentials(raw)


def test_open_network_needs_no_password():
    assert parse_credentials(b'{"ssid":"Cafe"}') == ("Cafe", "")


@pytest.mark.asyncio
async def test_join_reports_connecting_then_connected():
    controller, notes = _controller()

    controller.submit(CREDS)
    await controller._task

    assert [n["state"] for n in notes] == ["connecting", "connected"]
    assert notes[-1] == {"state": "connected", "ssid": "Office", "ip": "192.168.1.50", "error": None}


@pytest.mark.asyncio
async def test_failed_join_reports_the_reason():
    controller, notes = _controller(FakeWifi(result=(False, None, contract.ERROR_WRONG_PASSWORD)))

    controller.submit(CREDS)
    await controller._task

    assert notes[-1]["state"] == "failed" and notes[-1]["error"] == "wrong_password"


@pytest.mark.asyncio
async def test_crash_during_join_still_ends_in_a_status():
    controller, notes = _controller(FakeWifi(result=RuntimeError("nmcli vanished")))

    controller.submit(CREDS)
    await controller._task

    assert notes[-1]["state"] == "failed" and notes[-1]["error"] == "unknown"


@pytest.mark.asyncio
async def test_second_join_while_one_runs_is_refused_and_scans_wait():
    wifi = FakeWifi()
    wifi.gate = asyncio.Event()
    controller, _ = _controller(wifi)
    first_list = await controller.networks_bytes()

    controller.submit(CREDS)
    with pytest.raises(SetupBusy):
        controller.submit(CREDS)
    assert await controller.networks_bytes() == first_list
    assert wifi.scans == 1  # no rescan while associating

    wifi.gate.set()
    await controller._task


@pytest.mark.asyncio
async def test_failed_scan_serves_the_last_list():
    wifi = FakeWifi()
    controller, _ = _controller(wifi)
    good = await controller.networks_bytes()

    wifi.scan_error = asyncio.TimeoutError()
    assert await controller.networks_bytes() == good


@pytest.mark.asyncio
async def test_empty_scan_after_a_good_one_keeps_the_last_list():
    wifi = FakeWifi()
    controller, _ = _controller(wifi)
    good = await controller.networks_bytes()

    wifi.networks = []  # the radio was busy; nothing really vanished
    assert await controller.networks_bytes() == good

    wifi.networks = [{"ssid": "Home", "signal": 80, "secure": True}]
    assert b"Home" in await controller.networks_bytes()  # a later real list replaces it


@pytest.mark.asyncio
async def test_first_ever_empty_scan_is_reported_as_empty():
    wifi = FakeWifi()
    wifi.networks = []
    controller, _ = _controller(wifi)
    assert await controller.networks_bytes() == b"[]"


@pytest.mark.asyncio
async def test_info_and_initial_status_reflect_existing_wifi():
    wifi = FakeWifi(current={"ssid": "Office", "ip": "192.168.1.50"})
    controller, _ = _controller(wifi, code="123456")
    await controller.load_initial_status()

    info = json.loads(await controller.info_bytes())
    assert info == {"name": "SC1-2063", "version": contract.CONTRACT_VERSION, "configured": True,
                    "wifi_ssid": "Office", "ip": "192.168.1.50", "code_required": True}
    assert json.loads(controller.status_bytes())["state"] == "connected"


@pytest.mark.asyncio
async def test_setup_code_gates_credentials_per_phone_and_expires():
    clock = Clock()
    controller, _ = _controller(code="123456", clock=clock)
    phone, stranger = "/org/bluez/hci0/dev_AA", "/org/bluez/hci0/dev_BB"

    with pytest.raises(NotAuthorized):
        controller.submit(CREDS, phone)
    with pytest.raises(NotAuthorized):
        controller.authorize(b'{"code":"000000"}', phone)

    controller.authorize(b'{"code":"123456"}', phone)
    with pytest.raises(NotAuthorized):
        controller.submit(CREDS, stranger)  # the code was given by another phone
    controller.submit(CREDS, phone)
    await controller._task

    clock.now += 601
    with pytest.raises(NotAuthorized):
        controller.submit(CREDS, phone)  # authorization lapsed


def test_a_phone_that_keeps_writing_stays_authorized_for_as_long_as_it_does():
    # An update over a slow link takes longer than 10 minutes: the code's window runs from the phone's
    # last write, not from the moment the code was given.
    clock = Clock()
    controller, _ = _controller(code="123456", clock=clock)
    phone = "/org/bluez/hci0/dev_AA"
    controller.authorize(b'{"code":"123456"}', phone)

    for _ in range(4):  # 4 x 400 s: 1600 s in all, never 600 s without a write
        clock.now += 400
        controller.require_authorized(phone)

    clock.now += 601  # then it goes quiet
    with pytest.raises(NotAuthorized):
        controller.require_authorized(phone)


def test_wrong_codes_lock_setup_out():
    clock = Clock()
    controller, _ = _controller(code="123456", clock=clock)

    for _ in range(MAX_CODE_ATTEMPTS - 1):
        with pytest.raises(NotAuthorized):
            controller.authorize(b'{"code":"111111"}', "dev")
    with pytest.raises(LockedOut):
        controller.authorize(b'{"code":"111111"}', "dev")
    with pytest.raises(LockedOut):
        controller.authorize(b'{"code":"123456"}', "dev")  # even the right code, for now

    clock.now += 301
    controller.authorize(b'{"code":"123456"}', "dev")


@pytest.mark.asyncio
async def test_without_a_code_setup_is_open():
    controller, _ = _controller()
    controller.authorize(b'{"code":"anything"}', "dev")  # no-op
    controller.submit(CREDS, "dev")
    await controller._task


# --- gatt.py ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_long_read_slices_one_snapshot():
    produced = []

    async def produce():
        produced.append(1)
        return f"value-{len(produced)}".encode()

    snap = ReadSnapshot(produce)
    assert await snap.read(0) == b"value-1"
    assert await snap.read(3) == b"ue-1"  # same snapshot, no new scan
    assert len(produced) == 1
    assert await snap.read(0) == b"value-2"
    with pytest.raises(ValueError):
        await snap.read(99)


def test_long_write_is_reassembled_and_restarts_at_offset_zero():
    asm = WriteAssembler()
    doc = b'{"ssid":"Office","password":"pass}word"}'

    assert asm.feed(doc[:20], 0) is None
    assert asm.feed(doc[20:], 20) == doc
    assert asm.feed(b'{"ss', 0) is None
    assert asm.feed(b'{"a":1}', 0) == b'{"a":1}'  # offset 0 drops the stale partial
    with pytest.raises(ValueError):
        asm.feed(b"xx", 5)  # out of order
    with pytest.raises(ValueError):
        asm.feed(b"{" + b"x" * contract.MAX_VALUE_LEN, 0)


def _opts(offset=0, device="/org/bluez/hci0/dev_AA"):
    return {"offset": Variant("q", offset), "device": Variant("o", device)}


@pytest.mark.parametrize("exc, dbus_name", [
    (NotAuthorized("x"), "org.bluez.Error.NotAuthorized"),
    (LockedOut("x"), "org.bluez.Error.NotPermitted"),
    (SetupBusy(), "org.bluez.Error.InProgress"),
    (InvalidRequest("x"), "org.bluez.Error.Failed"),
])
def test_write_errors_reach_the_phone_as_bluez_errors(exc, dbus_name):
    def write(value, device):
        raise exc

    chrc = Characteristic("/x/char2", contract.CREDENTIALS_UUID, ["write"], write=write)
    with pytest.raises(DBusError) as err:
        chrc.write_value(CREDS, _opts())
    assert err.value.type == dbus_name


def test_refused_writes_are_logged_with_the_reason_but_never_the_value():
    """Regression: on the office SC-1 the app said "Could not send Wi-Fi
    details" and the journal had nothing to say why."""
    from structlog.testing import capture_logs

    def refuse(value, device):
        raise InvalidRequest("ssid must be 1-32 bytes")

    chrc = Characteristic("/x/char2", contract.CREDENTIALS_UUID, ["write"], write=refuse)
    with capture_logs() as logs, pytest.raises(DBusError):
        chrc.write_value(b'{"ssid":"","password":"hunter22"}', _opts())

    assert logs == [{
        "event": "ble_write_rejected", "log_level": "warning",
        "characteristic": contract.CREDENTIALS_UUID, "device": "/org/bluez/hci0/dev_AA",
        "error": "InvalidRequest", "reason": "ssid must be 1-32 bytes",
    }]
    assert "hunter22" not in str(logs)


def test_a_crash_in_a_write_still_answers_the_phone_and_is_logged():
    from structlog.testing import capture_logs

    def crash(value, device):
        raise RuntimeError("boom")

    chrc = Characteristic("/x/char2", contract.CREDENTIALS_UUID, ["write"], write=crash)
    with capture_logs() as logs, pytest.raises(DBusError) as err:
        chrc.write_value(CREDS, _opts())

    assert err.value.type == "org.bluez.Error.Failed"
    assert [(e["event"], e["error"]) for e in logs] == [("ble_write_crashed", "RuntimeError")]


def test_write_passes_the_phone_identity():
    seen = []
    chrc = Characteristic("/x/char2", contract.CREDENTIALS_UUID, ["write"],
                          write=lambda value, device: seen.append((value, device)))
    chrc.write_value(CREDS, _opts(device="/org/bluez/hci0/dev_CC"))
    assert seen == [(CREDS, "/org/bluez/hci0/dev_CC")]


@pytest.mark.asyncio
async def test_read_past_the_end_is_an_invalid_offset():
    async def produce():
        return b"short"

    chrc = Characteristic("/x/char0", contract.INFO_UUID, ["read"], read=produce)
    with pytest.raises(DBusError) as err:
        await chrc.read_value(_opts(offset=99))
    assert err.value.type == "org.bluez.Error.InvalidOffset"


@pytest.mark.asyncio
async def test_status_changes_notify_only_subscribed_phones():
    controller, _ = _controller()
    service, chars = build(controller)
    status = next(c for c in chars if c._uuid == contract.STATUS_UUID)
    emitted = []
    status.emit_properties_changed = lambda changed: emitted.append(json.loads(changed["Value"]))

    controller._set(state="connecting")
    assert emitted == []  # nobody subscribed yet

    status.notifying = True
    controller.submit(CREDS)
    await controller._task
    assert [e["state"] for e in emitted] == ["connecting", "connected"]
    assert len(chars) == 5 and all(c.path.startswith("/com/authenticav/setup/service0/") for c in chars)


def test_advertisement_keeps_the_name_out_of_the_31_byte_packet():
    """Regression: LocalName next to a 128-bit UUID overflowed the packet and the
    kernel refused it ("Failed to register advertisement" on the office SC-1)."""
    from dbus_fast.service import ServiceInterface
    from sc1_updater.bluetooth.gatt import Advertisement

    adv = Advertisement()
    names = {p.name for p in ServiceInterface._get_properties(adv)}
    assert "LocalName" not in names
    assert adv.Includes == ["local-name"]  # the kernel sends it in the scan response
    assert adv.ServiceUUIDs == [contract.SERVICE_UUID]


class FakeBus:
    def __init__(self):
        self.exported = {}

    def export(self, path, obj):
        self.exported[path] = obj

    def unexport(self, path):
        del self.exported[path]


class FakeAdvertising:
    """BlueZ's LEAdvertisingManager1. `refuse` makes it fail as BlueZ 5.82 does."""

    def __init__(self, refuse):
        self.refuse = refuse
        self.registered = []
        self.unregistered = []

    async def call_register_advertisement(self, path, options):
        if self.refuse:
            raise DBusError("org.bluez.Error.Failed", "Failed to register advertisement")
        self.registered.append(path)

    async def call_unregister_advertisement(self, path):
        self.unregistered.append(path)


class FakeControl:
    """The kernel's management socket: records commands, plays back replies."""

    def __init__(self, *replies):
        self.sent = []
        self.replies = list(replies)
        self.closed = 0

    async def send(self, packet):
        self.sent.append(packet)

    async def recv(self):
        if not self.replies:
            await asyncio.sleep(3600)  # the kernel never answers
        return self.replies.pop(0)

    def close(self):
        self.closed += 1


def _reply(opcode, status=0, event=0x0001, index=0):
    """A Command Complete (0x0001) or Command Status (0x0002) event."""
    import struct
    body = struct.pack("<HB", opcode, status) + (b"\x01" if event == 0x0001 else b"")
    return struct.pack("<HHH", event, index, len(body)) + body


def _kernel(*replies, timeout=1):
    from sc1_updater.bluetooth.kernel_adv import KernelAdvertisement

    control = FakeControl(*replies)
    return KernelAdvertisement("hci0", connect=lambda: control, timeout=timeout), control


@pytest.mark.asyncio
async def test_advertise_uses_bluez_when_it_accepts():
    from sc1_updater.bluetooth.gatt import ADV_PATH, advertise

    bus, advertising = FakeBus(), FakeAdvertising(refuse=False)
    kernel, control = _kernel()
    stop = await advertise(bus, advertising, "Authentic SC-1 2063", kernel)

    assert advertising.registered == [ADV_PATH] and list(bus.exported) == [ADV_PATH]
    assert control.sent == []  # the kernel is left alone
    await stop()
    assert advertising.unregistered == [ADV_PATH]


@pytest.mark.asyncio
async def test_advertise_falls_back_to_the_kernel_when_bluez_refuses():
    """Regression: BlueZ 5.82 + kernel 6.18 refuse every advertisement (0x0d)."""
    from sc1_updater.bluetooth.gatt import advertise
    from sc1_updater.bluetooth.kernel_adv import MGMT_OP_ADD_ADVERTISING, MGMT_OP_REMOVE_ADVERTISING

    bus, advertising = FakeBus(), FakeAdvertising(refuse=True)
    kernel, control = _kernel(_reply(MGMT_OP_ADD_ADVERTISING),
                              _reply(MGMT_OP_REMOVE_ADVERTISING))
    stop = await advertise(bus, advertising, "Authentic SC-1 2063", kernel)

    assert bus.exported == {}  # the refused object is unexported
    assert [p[0] for p in control.sent] == [MGMT_OP_ADD_ADVERTISING]
    await stop()
    assert [p[0] for p in control.sent] == [MGMT_OP_ADD_ADVERTISING, MGMT_OP_REMOVE_ADVERTISING]
    assert control.closed == 2  # one socket per command, always closed


# --- kernel_adv.py ------------------------------------------------------------

def test_advertising_data_is_the_service_uuid_little_endian():
    from sc1_updater.bluetooth.kernel_adv import advertising_data

    data = advertising_data(contract.SERVICE_UUID)
    assert data[:2] == bytes([0x11, 0x07])  # 17 bytes follow: type + 128-bit UUID list
    assert data[2:] == bytes.fromhex("100f9e8d7c6b5a8f3e4d2b1c00007f4a")
    assert len(data) <= 31 - 3  # room for the Flags field the kernel adds


def test_scan_response_carries_the_whole_name():
    from sc1_updater.bluetooth.kernel_adv import scan_response

    assert scan_response("Authentic SC-1 2063") == b"\x14\x09Authentic SC-1 2063"


def test_scan_response_shortens_a_name_that_does_not_fit():
    from sc1_updater.bluetooth.kernel_adv import scan_response

    data = scan_response("Authentic SC-1 " + "9" * 40)
    assert len(data) == 31 and data[1] == 0x08  # shortened local name
    assert data[2:] == ("Authentic SC-1 " + "9" * 40).encode()[:29]


def test_add_advertising_command_is_sized_exactly():
    """The kernel checks the length against the declared data lengths. Getting
    this wrong is BlueZ 5.82's bug, so pin every byte."""
    from sc1_updater.bluetooth.kernel_adv import add_advertising, advertising_data, scan_response

    adv = advertising_data(contract.SERVICE_UUID)
    scan = scan_response("Authentic SC-1 2063")
    packet = add_advertising(0, adv, scan)

    params = bytes([1]) + bytes.fromhex("03000000") + bytes(4) + bytes([18, 21]) + adv + scan
    assert packet == bytes.fromhex("3e00") + bytes.fromhex("0000") + len(params).to_bytes(2, "little") + params
    assert len(params) == 11 + 18 + 21  # struct mgmt_cp_add_advertising + data, nothing more


def test_remove_advertising_command():
    from sc1_updater.bluetooth.kernel_adv import remove_advertising

    assert remove_advertising(1) == bytes.fromhex("3f00" "0100" "0100" "01")


def test_reply_status_matches_only_the_answer_to_our_command():
    from sc1_updater.bluetooth.kernel_adv import MGMT_OP_ADD_ADVERTISING as ADD, reply_status

    assert reply_status(_reply(ADD), ADD, 0) == 0
    assert reply_status(_reply(ADD, 0x0D, event=0x0002), ADD, 0) == 0x0D
    assert reply_status(_reply(0x0010), ADD, 0) is None           # another command's answer
    assert reply_status(_reply(ADD, index=1), ADD, 0) is None      # another adapter
    assert reply_status(bytes.fromhex("2300" "0000" "0100" "01"), ADD, 0) is None  # Advertising Added event
    assert reply_status(b"\x01\x00", ADD, 0) is None


def test_adapter_index():
    from sc1_updater.bluetooth.kernel_adv import adapter_index

    assert adapter_index("hci0") == 0 and adapter_index("hci1") == 1


@pytest.mark.asyncio
async def test_kernel_advertisement_skips_other_events_until_its_reply():
    from sc1_updater.bluetooth.kernel_adv import MGMT_OP_ADD_ADVERTISING as ADD

    kernel, control = _kernel(bytes.fromhex("2300" "0000" "0100" "01"), _reply(0x0010), _reply(ADD))
    await kernel.start("Authentic SC-1 2063")
    assert control.replies == [] and control.closed == 1


@pytest.mark.asyncio
async def test_kernel_advertisement_raises_when_the_kernel_refuses():
    from sc1_updater.bluetooth.kernel_adv import MGMT_OP_ADD_ADVERTISING as ADD

    kernel, control = _kernel(_reply(ADD, 0x0D, event=0x0002))
    with pytest.raises(RuntimeError, match="status 0x0d"):
        await kernel.start("Authentic SC-1 2063")
    assert control.closed == 1


@pytest.mark.asyncio
async def test_kernel_advertisement_gives_up_when_the_kernel_never_answers():
    kernel, control = _kernel(timeout=0.05)
    with pytest.raises(RuntimeError, match="no reply from the kernel"):
        await kernel.start("Authentic SC-1 2063")
    assert control.closed == 1


def test_local_name_uses_the_unit_number():
    assert local_name("SC1-2063") == "Authentic SC-1 2063"
    assert local_name("raspberrypi") == "Authentic SC-1 raspberrypi"


def test_setup_code_file(tmp_path):
    assert read_setup_code(str(tmp_path / "missing")) is None
    (tmp_path / "empty").write_text("\n")
    assert read_setup_code(str(tmp_path / "empty")) is None
    (tmp_path / "code").write_text("123456\n")
    assert read_setup_code(str(tmp_path / "code")) == "123456"
