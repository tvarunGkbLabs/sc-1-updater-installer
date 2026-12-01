"""BlueZ GATT server and LE advertisement over D-Bus (dbus-fast).

BlueZ owns the radio. This module exports objects on the system bus that
describe the setup service, then asks BlueZ to serve them
(GattManager1.RegisterApplication) and to advertise them
(LEAdvertisingManager1.RegisterAdvertisement). BlueZ drops both by itself when
this process exits, so a crash or SIGTERM needs no cleanup.

If bluetoothd restarts, our registrations are gone but our bus connection is
not, so we would sit there serving nothing. `run` watches for that and returns,
and systemd starts the service again against the new bluetoothd.

D-Bus signatures are annotation strings ('s', 'ay', ...). Don't add
`from __future__ import annotations` here: that turns them into strings of
strings, which dbus-fast rejects. The D-Bus methods only delegate to plain
methods, so the behaviour can be tested without a bus.
"""
import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from functools import partial

import structlog
from dbus_fast import BusType, DBusError, Message, MessageType, PropertyAccess, Variant
from dbus_fast.service import ServiceInterface, dbus_method, dbus_property

from sc1_updater.bluetooth import contract, power
from sc1_updater.bluetooth.kernel_adv import KernelAdvertisement
from sc1_updater.onboarding.setup import (
    InvalidRequest, LockedOut, NotAuthorized, SetupBusy, SetupController,
)

log = structlog.get_logger()

BLUEZ = "org.bluez"
APP_PATH = "/com/authenticav/setup"
SERVICE_PATH = APP_PATH + "/service0"
ADV_PATH = APP_PATH + "/advertisement0"

_ERRORS = {
    NotAuthorized: "org.bluez.Error.NotAuthorized",
    LockedOut: "org.bluez.Error.NotPermitted",
    SetupBusy: "org.bluez.Error.InProgress",
    InvalidRequest: "org.bluez.Error.Failed",
}


def _option(options: dict, key: str, default):
    value = options.get(key)
    return value.value if value is not None else default


class ReadSnapshot:
    """One consistent value across a long read.

    A value longer than the link MTU is read in pieces: BlueZ calls ReadValue
    again with a growing offset. Producing the value per piece would stitch
    two different Wi-Fi scans together, so it is produced at offset 0 and
    sliced from then on.
    """

    def __init__(self, produce: Callable[[], Awaitable[bytes]]) -> None:
        self._produce = produce
        self._value: bytes | None = None

    async def read(self, offset: int) -> bytes:
        if offset == 0 or self._value is None:
            self._value = await self._produce()
        if offset > len(self._value):
            raise ValueError("offset past end of value")
        return self._value[offset:]


class WriteAssembler:
    """Reassemble a long write into the complete JSON document.

    A long write arrives as chunks with offsets. Each chunk is appended, and
    the document is handed over once it parses. A malformed write simply never
    completes, and the next write at offset 0 starts afresh.
    """

    def __init__(self, limit: int = contract.MAX_VALUE_LEN) -> None:
        self._limit = limit
        self._buf = bytearray()

    def feed(self, chunk: bytes, offset: int) -> bytes | None:
        if offset == 0:
            self._buf = bytearray()
        if offset != len(self._buf):
            self._buf = bytearray()
            raise ValueError("write chunk out of order")
        self._buf += chunk
        if len(self._buf) > self._limit:
            self._buf = bytearray()
            raise ValueError("value too long")
        try:
            json.loads(self._buf.decode())
        except (UnicodeDecodeError, ValueError):
            return None
        complete, self._buf = bytes(self._buf), bytearray()
        return complete


class Characteristic(ServiceInterface):
    def __init__(
        self,
        path: str,
        uuid: str,
        flags: list[str],
        read: Callable[[], Awaitable[bytes]] | None = None,
        write: Callable[[bytes, str], None] | None = None,
        raw: bool = False,
    ) -> None:
        super().__init__("org.bluez.GattCharacteristic1")
        self.path = path
        self._uuid = uuid
        self._flags = flags
        self._reader = ReadSnapshot(read) if read else None
        self._write = write
        self._raw = raw  # binary writes, handed over as they arrive: no JSON reassembly
        self._assemblers: dict[str, WriteAssembler] = {}  # one per phone
        self._value = b""
        self.notifying = False

    # --- D-Bus surface -------------------------------------------------------

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":
        return self._uuid

    @dbus_property(access=PropertyAccess.READ)
    def Service(self) -> "o":
        return SERVICE_PATH

    @dbus_property(access=PropertyAccess.READ)
    def Flags(self) -> "as":
        return self._flags

    @dbus_property(access=PropertyAccess.READ)
    def Value(self) -> "ay":
        return self._value

    @dbus_property(access=PropertyAccess.READ)
    def Notifying(self) -> "b":
        return self.notifying

    @dbus_method()
    async def ReadValue(self, options: "a{sv}") -> "ay":
        return await self.read_value(options)

    @dbus_method()
    def WriteValue(self, value: "ay", options: "a{sv}"):
        self.write_value(bytes(value), options)

    @dbus_method()
    def StartNotify(self):
        self.notifying = True

    @dbus_method()
    def StopNotify(self):
        self.notifying = False

    # --- behaviour -----------------------------------------------------------

    async def read_value(self, options: dict) -> bytes:
        if self._reader is None:
            raise DBusError("org.bluez.Error.NotSupported", "not readable")
        try:
            return await self._reader.read(int(_option(options, "offset", 0)))
        except ValueError as exc:
            raise DBusError("org.bluez.Error.InvalidOffset", str(exc)) from exc

    def write_value(self, value: bytes, options: dict) -> None:
        if self._write is None:
            raise DBusError("org.bluez.Error.NotSupported", "not writable")
        device = str(_option(options, "device", ""))
        if self._raw:
            complete = value
        else:
            assembler = self._assemblers.setdefault(device, WriteAssembler())
            try:
                complete = assembler.feed(value, int(_option(options, "offset", 0)))
            except ValueError as exc:
                self._log_rejected(device, exc)
                raise DBusError("org.bluez.Error.InvalidValueLength", str(exc)) from exc
            if complete is None:
                return
            self._assemblers.pop(device, None)
        try:
            self._write(complete, device)
        except tuple(_ERRORS) as exc:
            self._log_rejected(device, exc)
            raise DBusError(_ERRORS[type(exc)], str(exc) or type(exc).__name__) from exc
        except Exception as exc:  # a bug: still answer the phone, and leave a trace
            self._log_rejected(device, exc, event="ble_write_crashed")
            raise DBusError("org.bluez.Error.Failed", "internal error") from exc

    def _log_rejected(self, device: str, exc: Exception, event: str = "ble_write_rejected") -> None:
        # The reason only, never the value: a credentials write holds the Wi-Fi
        # password. Without this line a refused write leaves no trace at all.
        log.warning(event, characteristic=self._uuid, device=device,
                    error=type(exc).__name__, reason=str(exc))

    def notify(self, value: bytes) -> None:
        self._value = value
        if self.notifying:
            self.emit_properties_changed({"Value": value})


class GattService(ServiceInterface):
    def __init__(self, characteristic_paths: list[str]) -> None:
        super().__init__("org.bluez.GattService1")
        self._characteristics = characteristic_paths

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":
        return contract.SERVICE_UUID

    @dbus_property(access=PropertyAccess.READ)
    def Primary(self) -> "b":
        return True

    @dbus_property(access=PropertyAccess.READ)
    def Characteristics(self) -> "ao":
        return self._characteristics


class Advertisement(ServiceInterface):
    """Connectable advertisement carrying the setup service UUID.

    A legacy advertising packet is 31 bytes. Flags (3) plus the 128-bit
    service UUID (18) leave no room for "Authentic SC-1 2063" (21), so the name
    goes out through Includes "local-name", which carries the adapter's alias
    in the separate scan response packet that phones request while scanning.
    `run` sets that alias first.

    BlueZ 5.82 on the SC-1 image refuses every advertisement, this one
    included (see kernel_adv), and `advertise` then falls back to the kernel.
    """

    def __init__(self) -> None:
        super().__init__("org.bluez.LEAdvertisement1")

    @dbus_property(access=PropertyAccess.READ)
    def Type(self) -> "s":
        return "peripheral"

    @dbus_property(access=PropertyAccess.READ)
    def ServiceUUIDs(self) -> "as":
        return [contract.SERVICE_UUID]

    @dbus_property(access=PropertyAccess.READ)
    def Includes(self) -> "as":
        return ["local-name"]

    @dbus_property(access=PropertyAccess.READ)
    def Discoverable(self) -> "b":
        return True

    @dbus_method()
    def Release(self):
        log.info("ble_advertisement_released")


async def advertise(bus, advertising, local_name: str,
                    kernel: KernelAdvertisement) -> Callable[[], Awaitable[None]]:
    """Advertise through BlueZ, or through the kernel when BlueZ refuses.

    Returns the coroutine function that stops the advertisement.
    """
    bus.export(ADV_PATH, Advertisement())
    try:
        await advertising.call_register_advertisement(ADV_PATH, {})
    except DBusError as exc:
        bus.unexport(ADV_PATH)
        log.warning("ble_advertisement_refused_by_bluez", error=exc.text, fallback="kernel")
    else:
        log.info("ble_advertising", via="bluez")
        return partial(advertising.call_unregister_advertisement, ADV_PATH)
    await kernel.start(local_name)
    log.info("ble_advertising", via="kernel")
    return kernel.stop


def build(controller: SetupController):
    """Create the D-Bus objects and wire Status notifications to the controller."""

    async def status() -> bytes:
        return controller.status_bytes()

    def chrc(index: int, uuid: str, flags: list[str], **kw) -> Characteristic:
        return Characteristic(f"{SERVICE_PATH}/char{index}", uuid, flags, **kw)

    status_char = chrc(3, contract.STATUS_UUID, ["read", "notify"], read=status)
    chars = [
        chrc(0, contract.INFO_UUID, ["read"], read=controller.info_bytes),
        chrc(1, contract.NETWORKS_UUID, ["read"], read=controller.networks_bytes),
        chrc(2, contract.CREDENTIALS_UUID, ["write"], write=controller.submit),
        status_char,
        chrc(4, contract.CODE_UUID, ["write"], write=controller.authorize),
    ]
    status_char.notify(controller.status_bytes())
    controller.on_status = status_char.notify

    update = controller.update
    if update is not None:
        async def update_status() -> bytes:
            return update.status_bytes()

        update_status_char = chrc(7, contract.UPDATE_STATUS_UUID, ["read", "notify"], read=update_status)
        chars += [
            chrc(5, contract.UPDATE_CONTROL_UUID, ["write"], write=update.control),
            chrc(6, contract.UPDATE_DATA_UUID, ["write-without-response"], write=update.data, raw=True),
            update_status_char,
        ]
        update_status_char.notify(update.status_bytes())
        update.on_status = update_status_char.notify
    return GattService([c.path for c in chars]), chars


async def _watch_bluez(bus) -> None:
    """Drop the bus if bluetoothd restarts, so `run` returns and systemd restarts us."""
    rule = ("type='signal',sender='org.freedesktop.DBus',interface='org.freedesktop.DBus',"
            f"member='NameOwnerChanged',arg0='{BLUEZ}'")
    await bus.call(Message(destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
                           interface="org.freedesktop.DBus", member="AddMatch",
                           signature="s", body=[rule]))

    def on_message(msg: Message):
        if (msg.message_type == MessageType.SIGNAL and msg.member == "NameOwnerChanged"
                and msg.body and msg.body[0] == BLUEZ):
            log.warning("bluez_restarted", note="exiting so systemd re-registers against it")
            bus.disconnect()

    bus.add_message_handler(on_message)


async def run(controller: SetupController, local_name: str, adapter: str = "hci0") -> None:
    """Serve the setup service until the system bus connection drops."""
    # Imported here, not at module level: dbus_fast.aio needs Unix-only socket
    # features, and the rest of this module must stay importable on Windows dev
    # machines so its tests run there.
    from dbus_fast.aio import MessageBus

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    service, chars = build(controller)
    bus.export(SERVICE_PATH, service)
    for char in chars:
        bus.export(char.path, char)

    adapter_path = f"/org/bluez/{adapter}"
    proxy = bus.get_proxy_object(BLUEZ, adapter_path, await bus.introspect(BLUEZ, adapter_path))
    adapter_props = proxy.get_interface("org.freedesktop.DBus.Properties")
    await adapter_props.call_set("org.bluez.Adapter1", "Powered", Variant("b", True))
    # The name phones show comes from the adapter (see Advertisement).
    await adapter_props.call_set("org.bluez.Adapter1", "Alias", Variant("s", local_name))
    gatt = proxy.get_interface("org.bluez.GattManager1")
    advertising = proxy.get_interface("org.bluez.LEAdvertisingManager1")
    await gatt.call_register_application(APP_PATH, {})
    stop_advertising = await advertise(bus, advertising, local_name,
                                       KernelAdvertisement(adapter))
    await _watch_bluez(bus)
    # Someone (rfkill, `bluetoothctl power off`) switching Bluetooth off must not leave the SC-1
    # unable to receive its software: switch it back on, and restart so we advertise again.
    keeper = asyncio.create_task(power.keep_on(adapter_props, on_switched_on=bus.disconnect))
    log.info("ble_setup_advertising", name=local_name, service=contract.SERVICE_UUID,
             code_required=controller.code_required)

    try:
        await bus.wait_for_disconnect()
    finally:
        keeper.cancel()
        with suppress(asyncio.CancelledError):
            await keeper
        # A kernel advertisement outlives this process, so it must be removed
        # here, or phones keep finding a unit with no setup service behind it.
        with suppress(Exception):
            await stop_advertising()
        with suppress(Exception):
            await gatt.call_unregister_application(APP_PATH)
        bus.disconnect()
