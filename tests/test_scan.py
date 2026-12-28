import asyncio
from types import SimpleNamespace

import pytest

from bluepowmon.drivers import DeviceNotFound, DriverError, ScanFailed
from bluepowmon.drivers.renogy import RenogyCharger
from bluepowmon.drivers.scan import SharedScanner
from bluepowmon.drivers.wattcycle import WattcycleBattery

BAT, CHG = "AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"


class Radio:
    """Stands in for BleakScanner: like BlueZ, refuses a second scan."""

    def __init__(self):
        self.on_seen = None
        self.starts = self.stops = 0

    def __call__(self, on_seen):
        radio = self

        class Scanner:
            async def start(self):
                await asyncio.sleep(0)
                if radio.on_seen is not None:
                    raise RuntimeError("org.bluez.Error.InProgress")
                radio.on_seen, radio.starts = on_seen, radio.starts + 1

            async def stop(self):
                await asyncio.sleep(0)
                radio.on_seen, radio.stops = None, radio.stops + 1

        return Scanner()

    def advert(self, address):
        self.on_seen(SimpleNamespace(address=address), None)


async def test_a_missing_device_does_not_stop_the_other_being_found():
    radio = Radio()
    scan = SharedScanner(scanner_factory=radio, timeout=0.2)
    missing = asyncio.create_task(scan.find(BAT))
    await asyncio.sleep(0.01)
    for _ in range(3):
        found = asyncio.create_task(scan.find(CHG))
        await asyncio.sleep(0.01)
        radio.advert(CHG)
        assert (await found).address == CHG
    assert not missing.done()
    assert radio.starts == 1 and radio.stops == 0  # one scan served them all
    with pytest.raises(DeviceNotFound, match="^device not found in 0.2 s$"):
        await missing
    assert radio.stops == 1 and radio.on_seen is None


async def test_scan_restarts_after_it_ended_and_matches_any_case():
    radio = Radio()
    scan = SharedScanner(scanner_factory=radio, timeout=1)
    for _ in range(2):
        t = asyncio.create_task(scan.find(BAT.lower()))
        await asyncio.sleep(0.01)
        radio.advert(BAT)
        assert (await t).address == BAT
    assert radio.starts == radio.stops == 2


async def test_an_address_written_with_dashes_is_found():
    radio = Radio()
    scan = SharedScanner(scanner_factory=radio, timeout=1)
    t = asyncio.create_task(scan.find(BAT.replace(":", "-")))
    await asyncio.sleep(0.01)
    radio.advert(BAT)
    assert (await t).address == BAT


async def test_cancelled_find_stops_the_scan():
    radio = Radio()
    scan = SharedScanner(scanner_factory=radio, timeout=10)
    t = asyncio.create_task(scan.find(BAT))
    await asyncio.sleep(0.01)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert radio.on_seen is None


async def test_failed_start_raises_and_the_next_find_works():
    radio = Radio()
    scan = SharedScanner(scanner_factory=radio, timeout=1)
    radio.on_seen = lambda *a: None  # someone else is scanning
    with pytest.raises(ScanFailed, match="^scan failed: .*InProgress"):
        await scan.find(BAT)
    radio.on_seen = None
    t = asyncio.create_task(scan.find(BAT))
    await asyncio.sleep(0.01)
    radio.advert(BAT)
    assert (await t).address == BAT


@pytest.mark.parametrize("driver", [WattcycleBattery, RenogyCharger])
async def test_drivers_connect_to_the_found_device(driver):
    device, targets = object(), []

    def client(target):
        targets.append(target)
        raise_on_use = SimpleNamespace()  # any use fails: only the target matters
        return raise_on_use

    async def find(address):
        assert address == BAT
        return device

    with pytest.raises(DriverError):
        await driver(BAT, client_factory=client, find=find).read()
    assert targets == [device]


@pytest.mark.parametrize("driver", [WattcycleBattery, RenogyCharger])
async def test_drivers_report_a_failed_scan_as_driver_error(driver):
    async def find(address):
        raise RuntimeError("no adapter")

    with pytest.raises(DriverError, match="scan failed"):
        await driver(BAT, find=find).read()


async def test_a_scan_tells_of_devices_that_it_was_not_started_for():
    radio, heard = Radio(), []
    scan = SharedScanner(scanner_factory=radio, timeout=1)
    scan.on_heard = heard.append
    t = asyncio.create_task(scan.find(BAT))
    await asyncio.sleep(0.01)
    radio.advert(CHG)
    radio.advert(BAT)
    await t
    assert heard == [CHG]


async def test_a_fault_in_what_is_told_does_not_end_the_scan(caplog):
    def broken(_address):
        raise RuntimeError("boom")

    radio = Radio()
    scan = SharedScanner(scanner_factory=radio, timeout=1)
    scan.on_heard = broken
    t = asyncio.create_task(scan.find(BAT))
    await asyncio.sleep(0.01)
    radio.advert(CHG)
    radio.advert(BAT)
    assert (await t).address == BAT
    assert "boom" in caplog.text


async def test_scans_that_hear_nothing_at_all_are_a_sign_of_trouble():
    radio = Radio()
    scan = SharedScanner(scanner_factory=radio, timeout=0.02)

    async def once(heard=None):
        find = asyncio.create_task(scan.find(BAT))
        await asyncio.sleep(0.01)
        if heard:
            radio.advert(heard)
        with pytest.raises(DeviceNotFound):
            await find

    await once()
    await once()
    assert scan.trouble() is None
    await once()
    assert scan.trouble() == "no Bluetooth device at all is heard"
    await once("AA:BB:CC:DD:EE:09")  # a foreign one: the adapter works
    assert scan.trouble() is None
    await once()
    assert scan.trouble() is None


@pytest.mark.parametrize("hangs", [False, True])
async def test_scans_that_cannot_be_started_are_a_sign_of_trouble(hangs):
    class Broken:
        async def start(self):
            if hangs:
                await asyncio.Event().wait()
            raise RuntimeError("No powered Bluetooth adapters found")

        async def stop(self):
            pass

    scan = SharedScanner(scanner_factory=lambda _seen: Broken(), timeout=0.01)
    for _ in range(3):
        assert scan.trouble() is None
        with pytest.raises(DeviceNotFound if hangs else ScanFailed):
            await scan.find(BAT)
    assert scan.trouble() == "Bluetooth scans fail"
