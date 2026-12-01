"""The Bluetooth side of updates: the three characteristics, and Info saying a unit can update."""
import json

import pytest
from dbus_fast import DBusError, Variant

from sc1_updater.bluetooth import contract
from sc1_updater.bluetooth.gatt import Characteristic, build
from sc1_updater.onboarding.setup import NotAuthorized, SetupController
from tests.test_ble_setup import FakeWifi


def opts(offset=0, device="/org/bluez/hci0/dev_AA"):
    return {"offset": Variant("q", offset), "device": Variant("o", device)}


class FakeUpdate:
    """Stands in for UpdateReceiver: what gatt.py needs from it."""

    def __init__(self):
        self.on_status = None
        self.controls: list[tuple[bytes, str]] = []
        self.frames: list[tuple[bytes, str]] = []
        self.refuse: Exception | None = None

    def info(self):
        return {"supported": True, "version": "1.0.0", "max_bytes": 1000}

    def status_bytes(self):
        return b'{"state":"idle"}'

    def control(self, raw, device):
        if self.refuse:
            raise self.refuse
        self.controls.append((raw, device))

    def data(self, frame, device):
        if self.refuse:
            raise self.refuse
        self.frames.append((frame, device))


def controller(update=None):
    result = SetupController(FakeWifi(), name="SC1-2063")
    result.update = update
    return result


def test_the_update_uuids_are_added_to_the_contract_without_a_new_version():
    assert contract.CONTRACT_VERSION == "1.0"
    assert (contract.UPDATE_CONTROL_UUID, contract.UPDATE_DATA_UUID, contract.UPDATE_STATUS_UUID) == (
        "4a7f0010-1c2b-4d3e-8f5a-6b7c8d9e0f10", "4a7f0011-1c2b-4d3e-8f5a-6b7c8d9e0f10",
        "4a7f0012-1c2b-4d3e-8f5a-6b7c8d9e0f10")


def test_a_unit_with_updates_has_three_more_characteristics_with_the_right_properties():
    _, chars = build(controller(FakeUpdate()))

    by_uuid = {c._uuid: c for c in chars}
    assert len(chars) == 8
    assert by_uuid[contract.UPDATE_CONTROL_UUID]._flags == ["write"]
    assert by_uuid[contract.UPDATE_DATA_UUID]._flags == ["write-without-response"]
    assert by_uuid[contract.UPDATE_STATUS_UUID]._flags == ["read", "notify"]
    assert len({c.path for c in chars}) == 8  # no two share a path


def test_the_five_setup_characteristics_are_unchanged():
    _, chars = build(controller(FakeUpdate()))

    assert [c._uuid for c in chars[:5]] == [contract.INFO_UUID, contract.NETWORKS_UUID,
                                            contract.CREDENTIALS_UUID, contract.STATUS_UUID, contract.CODE_UUID]


def test_a_unit_that_cannot_update_looks_exactly_as_before():
    _, chars = build(controller(None))

    assert len(chars) == 5
    assert contract.UPDATE_CONTROL_UUID not in {c._uuid for c in chars}


@pytest.mark.asyncio
async def test_info_gains_one_field_and_keeps_the_rest():
    info = json.loads(await controller(FakeUpdate()).info_bytes())

    assert info["update"] == {"supported": True, "version": "1.0.0", "max_bytes": 1000}
    assert info["version"] == "1.0" and info["name"] == "SC1-2063"
    assert "update" not in json.loads(await controller(None).info_bytes())


@pytest.mark.asyncio
async def test_status_notifications_reach_subscribed_phones():
    update = FakeUpdate()
    _, chars = build(controller(update))
    status = next(c for c in chars if c._uuid == contract.UPDATE_STATUS_UUID)
    seen = []
    status.emit_properties_changed = lambda changed: seen.append(bytes(changed["Value"]))

    update.on_status(b'{"state":"receiving"}')
    assert seen == []  # nobody subscribed yet
    status.notifying = True
    update.on_status(b'{"state":"done"}')

    assert seen == [b'{"state":"done"}']
    assert await status.read_value(opts()) == b'{"state":"idle"}'


def test_a_control_write_is_reassembled_like_every_other_json_write():
    update = FakeUpdate()
    _, chars = build(controller(update))
    control = next(c for c in chars if c._uuid == contract.UPDATE_CONTROL_UUID)

    control.write_value(b'{"op":"cancel"', opts(0))
    assert update.controls == []  # not complete yet
    control.write_value(b"}", opts(14))

    assert update.controls == [(b'{"op":"cancel"}', "/org/bluez/hci0/dev_AA")]


def test_data_frames_are_binary_and_passed_on_as_they_arrive():
    update = FakeUpdate()
    _, chars = build(controller(update))
    data = next(c for c in chars if c._uuid == contract.UPDATE_DATA_UUID)
    binary = b"\x00\x00\x00\x00\xff\xfe\x00not json at all\x80"

    data.write_value(binary, opts(0))
    data.write_value(binary, opts(0))

    assert update.frames == [(binary, "/org/bluez/hci0/dev_AA")] * 2


def test_a_phone_without_the_setup_code_is_refused_on_both_writes():
    update = FakeUpdate()
    update.refuse = NotAuthorized("write the setup code first")
    _, chars = build(controller(update))

    for uuid, value in ((contract.UPDATE_CONTROL_UUID, b'{"op":"cancel"}'),
                        (contract.UPDATE_DATA_UUID, b"\x00\x00\x00\x00x")):
        chrc = next(c for c in chars if c._uuid == uuid)
        with pytest.raises(DBusError) as err:
            chrc.write_value(value, opts())
        assert err.value.type == "org.bluez.Error.NotAuthorized"


def test_a_raw_characteristic_that_crashes_still_answers_the_phone():
    def crash(value, device):
        raise RuntimeError("boom")

    chrc = Characteristic("/x/char6", contract.UPDATE_DATA_UUID, ["write-without-response"], write=crash, raw=True)

    with pytest.raises(DBusError) as err:
        chrc.write_value(b"\x00\x00\x00\x00x", opts())

    assert err.value.type == "org.bluez.Error.Failed"
