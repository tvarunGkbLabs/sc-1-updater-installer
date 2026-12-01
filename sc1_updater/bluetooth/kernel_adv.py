"""Advertise through the kernel's Bluetooth management socket when BlueZ can't.

BlueZ 5.82, the version on the SC-1 image (Debian 13), sends the kernel's "Add
Extended Advertising Data" command sized for the legacy "Add Advertising"
struct, 8 bytes longer than the data it declares (`add_adv_params_callback` in
BlueZ's src/advertising.c). Kernel 6.18 refuses it with "Invalid Parameters
(0x0d)", so every advertisement registered through BlueZ fails, whatever it
holds. btmon on the office SC-1 showed this on 2026-10-13. The GATT service
BlueZ serves is not affected.

So this sends the legacy "Add Advertising" command, which the kernel accepts,
straight to the kernel's management socket, the interface bluetoothd itself
uses. A phone that connects to that advertisement reaches the same BlueZ GATT
service. `gatt.advertise` uses this only after BlueZ refuses, so on an image
with a fixed BlueZ the service goes back to the BlueZ path by itself.

`btmgmt add-adv` sends the same command, but run from the service, with no
terminal, it never answered (office SC-1, 2026-10-13), so it isn't used.
"""
import asyncio
import ctypes
import os
import socket
import struct
import uuid
from collections.abc import Callable
from typing import Protocol

from sc1_updater.bluetooth import contract

INSTANCE = 1
TIMEOUT = 5  # seconds; the kernel answers within its own 2 s HCI timeout
MAX_DATA_LEN = 31  # legacy advertising packet and scan response, each

AD_UUID128_COMPLETE = 0x07
AD_NAME_SHORT = 0x08
AD_NAME_COMPLETE = 0x09

# Linux Bluetooth management API (BlueZ doc/mgmt-api.txt)
AF_BLUETOOTH = 31
BTPROTO_HCI = 1
HCI_DEV_NONE = 0xFFFF
HCI_CHANNEL_CONTROL = 3
MGMT_OP_ADD_ADVERTISING = 0x003E
MGMT_OP_REMOVE_ADVERTISING = 0x003F
MGMT_EV_CMD_COMPLETE = 0x0001
MGMT_EV_CMD_STATUS = 0x0002
MGMT_ADV_FLAG_CONNECTABLE = 0x01
MGMT_ADV_FLAG_DISCOV = 0x02  # the kernel adds a Flags field: LE General Discoverable

HEADER = struct.Struct("<HHH")  # opcode or event code, controller index, parameter length


def advertising_data(service_uuid: str) -> bytes:
    """The complete list of 128-bit service UUIDs, holding only ours.

    No Flags field: MGMT_ADV_FLAG_DISCOV makes the kernel add it, and the
    kernel refuses data that carries its own Flags next to that.
    """
    value = uuid.UUID(service_uuid).bytes[::-1]  # little-endian on air
    return bytes([len(value) + 1, AD_UUID128_COMPLETE]) + value


def scan_response(name: str) -> bytes:
    """The unit's name, shortened only if it won't fit in 31 bytes.

    Sent as our own data rather than with the kernel's local-name flag,
    because the kernel cuts a name it manages to its first 10 characters.
    """
    raw = name.encode("utf-8")
    kind = AD_NAME_COMPLETE
    room = MAX_DATA_LEN - 2
    if len(raw) > room:
        raw = raw[:room].decode("utf-8", errors="ignore").encode("utf-8")  # whole characters only
        kind = AD_NAME_SHORT
    return bytes([len(raw) + 1, kind]) + raw


def adapter_index(adapter: str) -> int:
    """'hci0' -> 0"""
    return int(adapter.removeprefix("hci"))


def add_advertising(index: int, adv: bytes, scan: bytes) -> bytes:
    # instance, flags, duration and timeout (0: kernel default, no timeout), data lengths
    params = struct.pack("<BIHHBB", INSTANCE, MGMT_ADV_FLAG_CONNECTABLE | MGMT_ADV_FLAG_DISCOV,
                         0, 0, len(adv), len(scan)) + adv + scan
    return HEADER.pack(MGMT_OP_ADD_ADVERTISING, index, len(params)) + params


def remove_advertising(index: int) -> bytes:
    params = struct.pack("<B", INSTANCE)
    return HEADER.pack(MGMT_OP_REMOVE_ADVERTISING, index, len(params)) + params


def reply_status(packet: bytes, opcode: int, index: int) -> int | None:
    """The status if `packet` is the kernel's answer to `opcode`, else None."""
    if len(packet) < HEADER.size + 3:
        return None
    event, packet_index, _ = HEADER.unpack_from(packet)
    if event not in (MGMT_EV_CMD_COMPLETE, MGMT_EV_CMD_STATUS) or packet_index != index:
        return None
    replied_to, status = struct.unpack_from("<HB", packet, HEADER.size)
    return status if replied_to == opcode else None


class Control(Protocol):
    async def send(self, packet: bytes) -> None: ...
    async def recv(self) -> bytes: ...
    def close(self) -> None: ...


class ControlSocket:
    """The kernel's Bluetooth management socket. Linux only, and needs root."""

    def __init__(self) -> None:
        # Opened and bound through libc, so this doesn't depend on which HCI
        # address forms this Python's socket module understands.
        libc = ctypes.CDLL(None, use_errno=True)
        fd = libc.socket(AF_BLUETOOTH, socket.SOCK_RAW | socket.SOCK_CLOEXEC, BTPROTO_HCI)
        if fd < 0:
            raise _os_error("socket")
        addr = struct.pack("<HHH", AF_BLUETOOTH, HCI_DEV_NONE, HCI_CHANNEL_CONTROL)
        if libc.bind(fd, addr, len(addr)) < 0:
            error = _os_error("bind")
            os.close(fd)
            raise error
        self._sock = socket.socket(AF_BLUETOOTH, socket.SOCK_RAW, BTPROTO_HCI, fileno=fd)
        self._sock.setblocking(False)

    async def send(self, packet: bytes) -> None:
        await asyncio.get_running_loop().sock_sendall(self._sock, packet)

    async def recv(self) -> bytes:
        return await asyncio.get_running_loop().sock_recv(self._sock, 4096)

    def close(self) -> None:
        self._sock.close()


def _os_error(call: str) -> OSError:
    errno = ctypes.get_errno()
    return OSError(errno, f"{call}: {os.strerror(errno)}")


class KernelAdvertisement:
    def __init__(self, adapter: str = "hci0", connect: Callable[[], Control] = ControlSocket,
                 timeout: float = TIMEOUT) -> None:
        self._index = adapter_index(adapter)
        self._connect = connect
        self._timeout = timeout

    async def start(self, name: str) -> None:
        packet = add_advertising(self._index, advertising_data(contract.SERVICE_UUID),
                                 scan_response(name))
        status = await self._command(packet, MGMT_OP_ADD_ADVERTISING)
        if status != 0:
            raise RuntimeError(f"kernel refused Add Advertising: status 0x{status:02x}")

    async def stop(self) -> None:
        # A non-zero status means the instance is already gone, which is fine.
        await self._command(remove_advertising(self._index), MGMT_OP_REMOVE_ADVERTISING)

    async def _command(self, packet: bytes, opcode: int) -> int:
        control = self._connect()
        try:
            await control.send(packet)
            async with asyncio.timeout(self._timeout):
                while True:  # other management events can arrive first
                    status = reply_status(await control.recv(), opcode, self._index)
                    if status is not None:
                        return status
        except TimeoutError:
            raise RuntimeError(f"no reply from the kernel to command 0x{opcode:04x}") from None
        finally:
            control.close()
