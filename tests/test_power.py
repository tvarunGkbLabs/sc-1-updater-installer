"""The updater switches Bluetooth back on when something switched it off."""
import asyncio

import pytest
from structlog.testing import capture_logs

from sc1_updater.bluetooth import power


class Value:
    def __init__(self, value):
        self.value = value


class FakeProps:
    """The adapter's Properties interface: Powered can be read and set."""

    def __init__(self, powered=True):
        self.powered = powered
        self.sets = []
        self.fail_get = None

    async def call_get(self, interface, name):
        assert (interface, name) == ("org.bluez.Adapter1", "Powered")
        if self.fail_get:
            raise self.fail_get
        return Value(self.powered)

    async def call_set(self, interface, name, variant):
        assert (interface, name) == ("org.bluez.Adapter1", "Powered")
        self.sets.append(variant.value)
        self.powered = variant.value


class Rounds:
    """A sleep that lets the loop go round a set number of times, then cancels it."""

    def __init__(self, rounds):
        self.left = rounds
        self.waits = []

    async def __call__(self, seconds):
        self.waits.append(seconds)
        if self.left == 0:
            raise asyncio.CancelledError
        self.left -= 1


class Commands:
    def __init__(self, answer=(0, "", "")):
        self.calls, self.answer = [], answer

    async def __call__(self, argv, timeout):
        self.calls.append(argv)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


async def keep_on(props, rounds=1, run=None, on=None):
    run = run or Commands()
    with pytest.raises(asyncio.CancelledError):
        await power.keep_on(props, run=run, sleep=Rounds(rounds), on_switched_on=on, interval=7)
    return run


@pytest.mark.asyncio
async def test_bluetooth_that_is_on_is_left_alone():
    props, switched = FakeProps(powered=True), []

    run = await keep_on(props, rounds=3, on=lambda: switched.append(1))

    assert props.sets == [] and run.calls == [] and switched == []


@pytest.mark.asyncio
async def test_bluetooth_that_was_switched_off_is_unblocked_and_powered_on():
    props, switched = FakeProps(powered=False), []

    with capture_logs() as logs:
        run = await keep_on(props, on=lambda: switched.append(1))

    assert run.calls == [["rfkill", "unblock", "bluetooth"]]
    assert props.sets == [True] and props.powered is True
    assert switched == [1]  # the service restarts so the advertisement is made again
    assert any(entry["event"] == "bluetooth_was_off" for entry in logs)


@pytest.mark.asyncio
async def test_the_check_repeats_at_the_interval():
    sleeps = Rounds(2)
    with pytest.raises(asyncio.CancelledError):
        await power.keep_on(FakeProps(), run=Commands(), sleep=sleeps, interval=7)

    assert sleeps.waits == [7, 7, 7]


@pytest.mark.asyncio
async def test_a_failed_check_does_not_end_the_watch():
    props = FakeProps(powered=False)
    props.fail_get = RuntimeError("bluetoothd is restarting")
    switched = []

    with capture_logs() as logs:
        await keep_on(props, rounds=3, on=lambda: switched.append(1))

    assert switched == [] and props.sets == []
    # Three rounds, three failed checks, and the watch was still there for every one of them.
    assert sum(entry["event"] == "bluetooth_power_check_failed" for entry in logs) == 3


@pytest.mark.asyncio
async def test_unblocking_still_powers_on_when_rfkill_is_missing():
    props = FakeProps(powered=False)

    await keep_on(props, run=Commands(FileNotFoundError("rfkill")))

    assert props.powered is True


@pytest.mark.asyncio
async def test_unblock_says_whether_the_command_ran():
    assert await power.unblock_radio(Commands((0, "", ""))) is True
    assert await power.unblock_radio(Commands((1, "", "Operation not permitted"))) is False
    assert await power.unblock_radio(Commands(FileNotFoundError("rfkill"))) is False
    assert await power.unblock_radio(Commands(asyncio.TimeoutError())) is False


def test_an_adapter_is_present_when_the_kernel_lists_it(tmp_path):
    assert power.adapter_present("hci0", root=tmp_path) is False  # e.g. a Compute Module with no wireless
    (tmp_path / "hci0").mkdir()
    assert power.adapter_present("hci0", root=tmp_path) is True
    assert power.adapter_present("hci1", root=tmp_path) is False
