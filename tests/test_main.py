"""The service's entry point: what it does when the unit has no Bluetooth to work with."""
import asyncio

import pytest
from structlog.testing import capture_logs

from sc1_updater import __main__ as service


@pytest.mark.asyncio
async def test_a_unit_with_no_bluetooth_adapter_says_so_and_exits_for_systemd_to_retry(monkeypatch):
    monkeypatch.setattr(service.power, "adapter_present", lambda adapter: False)
    called = []

    async def unblock(*args, **kwargs):
        called.append("unblock")

    async def serve(*args, **kwargs):
        called.append("serve")

    monkeypatch.setattr(service.power, "unblock_radio", unblock)
    monkeypatch.setattr(service, "run", serve)
    # The signal handler is a Unix feature; this machine may not have it.
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda *a: None, raising=False)

    with capture_logs() as logs:
        code = await service.main()

    assert code == 1
    assert called == []  # nothing to unblock, nothing to serve
    (entry,) = [e for e in logs if e["event"] == "no_bluetooth_adapter"]
    assert entry["adapter"] == "hci0" and "Bluetooth chip" in entry["hint"]


def test_the_name_phones_show_ends_with_the_units_number():
    assert service.local_name("SC1-2063") == "Authentic SC-1 2063"
    assert service.local_name("authentic-001") == "Authentic SC-1 001"
    assert service.local_name("nodigits") == "Authentic SC-1 nodigits"
