import asyncio
import dataclasses
import re
import struct
from types import SimpleNamespace

import pytest
from wattcycle_ble.models import AnalogQuantity, WarningInfo
from wattcycle_ble.protocol import AUTH_KEY, AUTH_UUID, NOTIFY_UUID, WRITE_UUID, modbus_crc16

from bluepowmon.drivers.wattcycle import (
    CHARGE_MOS_OFF,
    CHARGE_MOS_ON,
    WRITE_ACK,
    DriverError,
    WattcycleBattery,
    WriteRejected,
    build_write,
    parse_cold_limits,
    to_reading,
    write_ack,
)
from bluepowmon.readings import ColdLimits

DP1 = bytes.fromhex(
    "0cd0 0d66 0bd6 0c9e 0c9e 0b72  0aaa 0adc 0a46 0abe 0b0e 0adc  0d02 0d98 0c3a 0cd0 0cd0 0b72"
    "  09e2 0a46 091a 0a14 0b0e 0a14  0e60 0e92 0d02 0e2e 0e2e 0b72"
)
ERROR_FRAME = bytes.fromhex("7e 00 01 86 00 82 00 00 00 00 0d")


def frame(func: int, start: int, payload: bytes, head: int = 0x7E) -> bytes:
    body = bytes([head, 0, 1, func]) + struct.pack(">HH", start, len(payload)) + payload
    return body + struct.pack(">H", modbus_crc16(body)) + b"\x0d"


def deci_k(c: float) -> int:
    return round(c * 10 + 2730)


def analog_payload(cell_temps=(25.0, 24.0), mos=30.0, pcb=28.0, soc=50,
                   cells=(3300, 3301, 3302, 3303)) -> bytes:
    p = bytes([len(cells)]) + b"".join(struct.pack(">H", v) for v in cells)
    temps = [mos, pcb, *cell_temps]
    p += bytes([len(temps)]) + b"".join(struct.pack(">H", deci_k(t)) for t in temps)
    p += bytes([0x40, 25])  # +2.5 A in the library's convention
    p += struct.pack(">HHHHHH", 1321, 500, 1000, 12, 1000, soc)
    return p


def warning_payload(reg3: int, ncell_temps: int = 2) -> bytes:
    p = bytes([4, 0, 0, 0, 0])
    p += bytes([2 + ncell_temps]) + bytes(2 + ncell_temps)
    p += bytes([0, 0, 0, 0])  # charge i, voltage, discharge i, mode
    p += bytes([0, 0, reg3, 0, 0, 0, 0, 0, 0])  # sr1 sr2 sr3 rsv sr5 rsv rsv w1 w2
    p += bytes([0])  # balance
    return p


class StubClient:
    def __init__(self, replies):
        self.replies = replies  # dp/address -> reply bytes or None, or a callable
        self.sent: list[bytes] = []
        self.frame_head = None
        self.connected = False
        self.disconnects = 0
        self.fail_connect = False

    async def connect(self):
        if self.fail_connect:
            raise OSError("no device")
        self.connected = True

    async def disconnect(self):
        self.disconnects += 1

    async def send_command(self, cmd, timeout=5.0):
        self.sent.append(cmd)
        if isinstance(self.replies, bytes) or self.replies is None:
            return self.replies
        return self.replies.get(struct.unpack(">H", cmd[4:6])[0])


def make(replies, clock=lambda: 1234.5):
    stub = StubClient(replies)
    return WattcycleBattery("AA:BB:CC:DD:EE:01", clock, client_factory=lambda addr: stub), stub


def good_replies(reg3=6, **kw):
    return {
        140: frame(3, 140, analog_payload(**kw)),
        141: frame(3, 141, warning_payload(reg3)),
    }


def test_frames_are_the_captured_bytes():
    assert CHARGE_MOS_OFF.hex(" ") == "1e 00 01 06 00 82 00 01 00 1e b2 0d"
    assert CHARGE_MOS_ON.hex(" ") == "1e 00 01 06 00 82 00 01 01 de 73 0d"
    assert WRITE_ACK.hex(" ") == "7e 00 01 06 00 82 00 00 5a ef 0d"


def test_status_bits():
    aq = AnalogQuantity(cell_temperatures=[20.0])
    both = to_reading(aq, WarningInfo(status_register_3=6), 1.0)
    assert both.charge_mos_on and both.discharge_mos_on
    dis_only = to_reading(aq, WarningInfo(status_register_3=4), 1.0)
    assert not dis_only.charge_mos_on and dis_only.discharge_mos_on


def test_implausible_temp_is_none():
    aq = AnalogQuantity(cell_temperatures=[-273.0], mos_temperature=-273.0, pcb_temperature=150.0)
    r = to_reading(aq, WarningInfo(), 1.0)
    assert r.cell_temp_c is None and r.mos_temp_c is None and r.pcb_temp_c is None


def test_lowest_cell_temp_used():
    aq = AnalogQuantity(cell_temperatures=[12.0, 3.5, 9.0, -273.0])
    assert to_reading(aq, WarningInfo(), 1.0).cell_temp_c == 3.5


def test_parse_cold_limits():
    assert parse_cold_limits(DP1) == ColdLimits(0.0, 2.0)


def test_parse_cold_limits_short_payload_raises():
    with pytest.raises(DriverError):
        parse_cold_limits(DP1[:20])


def with_item1(trip_c: float, recover_c: float) -> bytes:
    item = struct.pack(">6H", deci_k(trip_c), 0, 0, deci_k(recover_c), 0, 0)
    return DP1[:12] + item + DP1[24:]


@pytest.mark.parametrize(
    "payload",
    [
        bytes(len(DP1)),  # all-zero item: -273 C would disable the cold rule
        with_item1(2.0, 0.0),  # trip and recover swapped
        with_item1(-31.0, -25.0),  # trip below -30 C
        with_item1(11.0, 12.0),  # trip above 10 C
        with_item1(0.0, 10.5),  # recover more than 10 C above trip
    ],
    ids=["zero", "swapped", "trip_too_low", "trip_too_high", "recover_too_far"],
)
def test_parse_cold_limits_rejects_implausible_values(payload):
    with pytest.raises(DriverError):
        parse_cold_limits(payload)


def test_parse_cold_limits_accepts_edges():
    assert parse_cold_limits(with_item1(-30.0, -20.0)) == ColdLimits(-30.0, -20.0)
    assert parse_cold_limits(with_item1(10.0, 10.0)) == ColdLimits(10.0, 10.0)


async def test_read_good_frames():
    drv, stub = make(good_replies(reg3=6))
    r = await drv.read()
    assert r.ts == 1234.5 and r.soc == 50 and r.voltage == 13.21
    assert r.cell_temp_c == 24.0 and r.charge_mos_on and r.discharge_mos_on
    assert r.current == 2.5 and r.cycles == 12
    assert stub.frame_head == 0x1E and stub.disconnects == 1
    assert all(c[0] == 0x1E for c in stub.sent)


@pytest.mark.parametrize("nonsense,what", [
    ({"soc": 101}, "state of charge 101%"),
    ({"soc": 65535}, "state of charge 65535%"),
    ({"cells": ()}, "no cells"),
    ({"cells": (3300, 1499, 3300, 3300)}, "cell 2 at 1.499 V"),
    ({"cells": (3300, 3300, 3300, 4501)}, "cell 4 at 4.501 V"),
    ({"cells": (0, 0, 0, 0)}, "cell 1 at 0.000 V"),
])
async def test_read_refuses_a_nonsense_reading(nonsense, what):
    drv, stub = make(good_replies(**nonsense))
    with pytest.raises(DriverError, match=f"^implausible reading: {re.escape(what)}"):
        await drv.read()
    assert stub.disconnects == 1


@pytest.mark.parametrize("edge", [
    {"soc": 0}, {"soc": 100}, {"cells": (1500, 4500, 3300, 3300)}])
async def test_read_accepts_the_limits_of_what_is_plausible(edge):
    drv, _ = make(good_replies(**edge))
    r = await drv.read()
    assert r.soc == edge.get("soc", 50) and len(r.cell_voltages) == 4


async def test_read_rejects_missing_warning_info():
    drv, stub = make({140: good_replies()[140], 141: None})
    with pytest.raises(DriverError):
        await drv.read()
    assert stub.disconnects == 1


async def test_read_rejects_missing_analog():
    drv, _ = make({140: None, 141: good_replies()[141]})
    with pytest.raises(DriverError):
        await drv.read()


@pytest.mark.parametrize(
    "mangle",
    [
        lambda f: f[:-5] + f[-3:],  # truncated payload
        lambda f: f[:10],  # short frame
        lambda f: f[:20] + bytes([f[20] ^ 0xFF]) + f[21:],  # corrupted data, CRC now wrong
        lambda f: f[:3] + b"\x04" + f[4:],  # wrong function byte
        lambda f: f[:-1] + b"\x00",  # bad tail
        lambda f: b"\x55" + f[1:],  # bad head
        lambda f: ERROR_FRAME,
    ],
)
async def test_read_discards_bad_replies(mangle):
    for dp in (140, 141):
        replies = good_replies()
        replies[dp] = mangle(replies[dp])
        drv, stub = make(replies)
        with pytest.raises(DriverError):
            await drv.read()
        assert stub.disconnects == 1


async def test_read_rejects_length_mismatch_even_with_valid_crc():
    p = analog_payload()
    body = bytes([0x7E, 0, 1, 3]) + struct.pack(">HH", 140, len(p) + 4) + p
    bad = body + struct.pack(">H", modbus_crc16(body)) + b"\x0d"
    replies = good_replies()
    replies[140] = bad
    drv, _ = make(replies)
    with pytest.raises(DriverError):
        await drv.read()


async def test_connect_failure_is_driver_error_and_disconnects():
    drv, stub = make(good_replies())
    stub.fail_connect = True
    with pytest.raises(DriverError) as ei:
        await drv.read()
    assert isinstance(ei.value.__cause__, OSError)
    assert stub.disconnects == 1


class FakeBleak:
    """Stands in for BleakClient underneath the library's client."""

    def __init__(self, replies=None, connect_error=None, drops=False):
        self.replies = replies or {}
        self.connect_error = connect_error
        self.drops = drops  # the link is lost during the first command
        self.is_connected = False
        self.built_with = None
        self.connects = 0
        self.disconnects = 0
        self.calls = []

    def __call__(self, target, **kw):  # patched in for the class itself
        self.built_with = (target, kw)
        return self

    async def connect(self):
        self.connects += 1
        if self.connect_error is not None:
            raise self.connect_error
        self.is_connected = True

    async def disconnect(self):
        self.disconnects += 1
        self.is_connected = False

    async def start_notify(self, char, handler):
        self.calls.append(("notify", char))
        self.handler = handler

    async def stop_notify(self, char):
        self.calls.append(("stop", char))

    async def write_gatt_char(self, char, data, response=True):
        assert response is False
        self.calls.append((char, bytes(data)))
        if char != WRITE_UUID:
            return
        if self.drops:
            self.is_connected = False
            raise OSError("not connected")
        self.handler(None, bytearray(self.replies[struct.unpack(">H", data[4:6])[0]]))


def on_bleak(monkeypatch, bleak):
    """A battery with its default client, on a fake Bluetooth stack."""
    async def no_wait(_seconds):
        pass

    monkeypatch.setattr("bluepowmon.drivers.wattcycle.BleakClient", bleak)
    monkeypatch.setattr("wattcycle_ble.client.BleakClient", bleak)  # never the real one
    monkeypatch.setattr(asyncio, "sleep", no_wait)
    return WattcycleBattery("AA:BB:CC:DD:EE:01")


async def test_a_link_that_drops_mid_session_is_still_disconnected(monkeypatch):
    bleak = FakeBleak(drops=True)
    with pytest.raises(DriverError):
        await on_bleak(monkeypatch, bleak).read()
    assert bleak.connects == 1
    assert bleak.disconnects >= 1


async def test_a_failed_connect_is_disconnected(monkeypatch):
    bleak = FakeBleak(connect_error=TimeoutError())
    with pytest.raises(DriverError) as ei:
        await on_bleak(monkeypatch, bleak).read()
    assert isinstance(ei.value.__cause__, TimeoutError)
    assert bleak.disconnects >= 1


async def test_the_connect_limit_is_passed_on(monkeypatch):
    bleak = FakeBleak(good_replies())
    assert (await on_bleak(monkeypatch, bleak).read()).soc == 50
    assert bleak.built_with == ("AA:BB:CC:DD:EE:01", {"timeout": 10.0})
    # the same opening as the library's own connect
    assert bleak.calls[:2] == [("notify", NOTIFY_UUID), (AUTH_UUID, AUTH_KEY)]
    assert not bleak.is_connected


@pytest.mark.parametrize("error", [OSError("bus gone"), asyncio.CancelledError()])
async def test_a_failing_library_disconnect_does_not_skip_the_inner_one(error):
    drv, stub = make(good_replies())
    stub._client = FakeBleak()

    async def disconnect():
        raise error

    stub.disconnect = disconnect
    if isinstance(error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await drv.read()
    else:
        await drv.read()
    assert stub._client.disconnects == 1


async def test_a_failing_inner_disconnect_does_not_spoil_the_reading():
    drv, stub = make(good_replies())
    stub._client = FakeBleak()

    async def disconnect():
        raise OSError("bus gone")

    stub._client.disconnect = disconnect
    assert (await drv.read()).soc == 50
    assert stub.disconnects == 1


async def test_read_cold_limits():
    drv, stub = make({1: frame(3, 1, DP1)})
    assert await drv.read_cold_limits() == ColdLimits(0.0, 2.0)
    assert stub.sent == [bytes.fromhex("1e 00 01 03 00 01 00 00 9a d4 0d")]


async def test_read_cold_limits_rejects_bad_crc_and_short():
    good = frame(3, 1, DP1)
    for bad in (good[:-3] + b"\x00\x00\x0d", frame(3, 1, DP1[:20]), None):
        drv, _ = make({1: bad})
        with pytest.raises(DriverError):
            await drv.read_cold_limits()


async def test_set_charge_mos_sends_exact_frame_and_accepts_ack():
    drv, stub = make(WRITE_ACK)
    await drv.set_charge_mos(True)
    await drv.set_charge_mos(False)
    assert stub.sent == [CHARGE_MOS_ON, CHARGE_MOS_OFF]


async def test_set_charge_mos_requires_ack():
    drv, stub = make(None)
    with pytest.raises(DriverError):
        await drv.set_charge_mos(True)
    assert stub.disconnects == 1


async def test_set_charge_mos_rejects_bad_ack():
    drv, _ = make(ERROR_FRAME)
    with pytest.raises(DriverError):
        await drv.set_charge_mos(False)


@pytest.mark.parametrize("dp", [140, 141])
async def test_read_rejects_reply_for_wrong_data_point(dp):
    # T2: CRC-valid, well-formed, but the start address is not the DP we asked for
    replies = good_replies()
    other = 141 if dp == 140 else 140
    payload = analog_payload() if dp == 140 else warning_payload(6)
    replies[dp] = frame(3, other, payload)
    drv, _ = make(replies)
    with pytest.raises(DriverError, match=f"expected data point {dp}, got {other}"):
        await drv.read()


async def test_read_cold_limits_rejects_reply_for_wrong_data_point():
    drv, _ = make({1: frame(3, 2, DP1)})
    with pytest.raises(DriverError, match="expected data point 1, got 2"):
        await drv.read_cold_limits()


# --- fix round 2: a well-formed reply that is not the ack is a rejection -------

REJECT_FRAME = frame(0x86, 0x82, b"")  # CRC-valid 0x86 error frame


async def test_set_charge_mos_error_frame_is_write_rejected():
    drv, stub = make(REJECT_FRAME)
    with pytest.raises(WriteRejected):
        await drv.set_charge_mos(True)
    assert stub.disconnects == 1


@pytest.mark.parametrize("reply", [None, ERROR_FRAME, REJECT_FRAME[:-3] + b"\x00\x00\x0d"],
                         ids=["none", "crc_zero", "crc_bad"])
async def test_set_charge_mos_missing_or_bad_reply_is_not_write_rejected(reply):
    drv, _ = make(reply)
    with pytest.raises(DriverError) as ei:
        await drv.set_charge_mos(False)
    assert not isinstance(ei.value, WriteRejected)


async def test_set_charge_mos_connect_failure_is_not_write_rejected():
    drv, stub = make(WRITE_ACK)
    stub.fail_connect = True
    with pytest.raises(DriverError) as ei:
        await drv.set_charge_mos(True)
    assert not isinstance(ei.value, WriteRejected)


def test_to_reading_details_keep_every_library_field():
    aq = AnalogQuantity(cell_temperatures=[23.6], mos_temperature=23.7, pcb_temperature=24.2)
    wi = WarningInfo(
        balance_states=[False, True, False, False], battery_mode=2,
        status_register_1=1, status_register_3=6, warning_register_2=4,
    )
    r = to_reading(aq, wi, 1.0)
    assert r.details["analog"]["pcb_temperature"] == 24.2
    assert r.details["analog"]["cell_temperatures"] == [23.6]
    assert r.details["warning"]["balance_states"] == [False, True, False, False]
    assert r.details["warning"]["battery_mode"] == 2
    assert r.details["warning"]["status_register_1"] == 1
    assert r.details["warning"]["warning_register_2"] == 4


async def test_read_records_raw_frames():
    replies = good_replies()
    drv, _ = make(replies)
    r = await drv.read()
    assert r.details["raw"] == {"140": replies[140].hex(), "141": replies[141].hex()}
    assert "analog" in r.details and "warning" in r.details


# --- settings snapshot --------------------------------------------------------

SETTINGS_DPS = (1, 30, 50, 70, 146)


def settings_replies(skip=()):
    return {dp: frame(3, dp, bytes([dp, 0, 1, 2])) for dp in SETTINGS_DPS if dp not in skip}


def test_dp_read_frame_reproduces_the_cold_limits_frame():
    from bluepowmon.drivers.wattcycle import _COLD_LIMITS_READ, BATTERY_SETTINGS_DPS, dp_read_frame

    assert BATTERY_SETTINGS_DPS == SETTINGS_DPS
    assert dp_read_frame(1) == _COLD_LIMITS_READ
    assert dp_read_frame(146) == frame(3, 146, b"", head=0x1E)


async def test_battery_read_settings_reads_each_dp():
    drv, stub = make(settings_replies())
    got = await drv.read_settings()
    assert stub.sent == [frame(3, dp, b"", head=0x1E) for dp in SETTINGS_DPS]
    assert got == {dp: bytes([dp, 0, 1, 2]) for dp in SETTINGS_DPS}
    assert stub.disconnects == 1


async def test_battery_read_settings_skips_a_silent_dp(caplog):
    drv, _ = make(settings_replies(skip=(30,)))
    got = await drv.read_settings()
    assert set(got) == {1, 50, 70, 146}
    assert any("30" in r.getMessage() and r.levelname == "WARNING" for r in caplog.records)


async def test_battery_read_settings_skips_a_corrupt_dp():
    replies = settings_replies()
    replies[70] = replies[70][:-3] + b"\x00\x00\x0d"  # bad CRC
    drv, _ = make(replies)
    assert set(await drv.read_settings()) == {1, 30, 50, 146}


async def test_battery_read_settings_all_silent_raises():
    drv, stub = make({})
    with pytest.raises(DriverError):
        await drv.read_settings()
    assert stub.disconnects == 1


async def test_battery_read_settings_writes_only_read_frames():
    drv, stub = make(settings_replies(skip=(50,)))
    await drv.read_settings()
    assert stub.sent and all(c[3] == 0x03 for c in stub.sent)
    assert CHARGE_MOS_OFF not in stub.sent and CHARGE_MOS_ON not in stub.sent


# --- setting writes -------------------------------------------------------------

# Exact frames from the 2026-12-26 capture. Never change these to suit the code.
CAPTURED_WRITES = [
    ("charge_voltage_limit", 14.5, ["1e 00 01 06 00 4d 00 02 05 aa 4a b9 0d"]),
    ("charge_current_limit", 209, ["1e 00 01 06 00 54 00 02 40 d1 3b d6 0d"]),
    ("charge_high_temp", 55, ["1e 00 01 06 00 02 00 02 0c d0 37 6b 0d"]),
    ("charge_low_temp", 0, ["1e 00 01 06 00 04 00 02 0a aa 74 61 0d"]),
    ("discharge_cutoff_voltage", 11, ["1e 00 01 06 00 50 00 02 04 4c 52 d5 0d"]),
    ("discharge_current_limit", 209, ["1e 00 01 06 00 56 00 02 c0 d1 3b ce 0d"]),
    ("discharge_high_temp", 60, ["1e 00 01 06 00 06 00 02 0d 02 3a 1b 0d"]),
    ("discharge_low_temp", -20, ["1e 00 01 06 00 08 00 02 09 e2 b3 71 0d"]),
    ("sleep_timeout", 15, ["1e 00 01 06 00 38 00 02 00 0f aa f7 0d"]),
    ("discharge", False, ["1e 00 01 06 00 83 00 01 00 e2 b3 0d"]),
    ("discharge", True, ["1e 00 01 06 00 83 00 01 01 22 72 0d"]),
    ("parallel_mode", True, [
        "1e 00 01 06 00 47 00 02 0e 42 35 26 0d",
        "1e 00 01 06 00 48 00 02 0d d4 aa f2 0d",
        "1e 00 01 06 00 4d 00 02 05 b4 42 39 0d",
    ]),
    ("parallel_mode", False, [
        "1e 00 01 06 00 47 00 02 0e 42 35 26 0d",
        "1e 00 01 06 00 48 00 02 0d 16 3b 73 0d",
        "1e 00 01 06 00 4d 00 02 05 b4 42 39 0d",
        "1e 00 01 06 00 4e 00 02 05 3c 24 7d 0d",
    ]),
]


def acks(skip=()):
    dps = (2, 4, 6, 8, 56, 71, 72, 77, 78, 80, 84, 86, 131)
    return {dp: frame(6, dp, b"") for dp in dps if dp not in skip}


@pytest.mark.parametrize("key, value, frames", CAPTURED_WRITES,
                         ids=[f"{k}={v}" for k, v, _ in CAPTURED_WRITES])
async def test_write_setting_sends_the_captured_frames_once(key, value, frames):
    drv, stub = make(acks())
    await drv.write_setting(key, value)
    assert [f.hex(" ") for f in stub.sent] == frames
    assert stub.frame_head == 0x1E and stub.disconnects == 1


def test_write_ack_bytes():
    assert write_ack(131) == bytes.fromhex("7e 00 01 06 00 83 00 00 9a be 0d")
    assert write_ack(130) == WRITE_ACK
    assert build_write(130, b"\x00") == CHARGE_MOS_OFF
    assert build_write(130, b"\x01") == CHARGE_MOS_ON


@pytest.mark.parametrize("reply", [
    frame(0x86, 131, b""),  # error frame
    frame(6, 130, b""),  # ack of another data point
], ids=["error_frame", "other_ack"])
async def test_write_setting_other_reply_is_rejected(reply):
    drv, stub = make(reply)
    with pytest.raises(WriteRejected):
        await drv.write_setting("discharge", True)
    assert len(stub.sent) == 1 and stub.disconnects == 1


@pytest.mark.parametrize("reply", [
    None, frame(6, 131, b"")[:-3] + b"\x00\x00\x0d", frame(6, 131, b"")[:6],
], ids=["none", "crc_bad", "cut_short"])
async def test_write_setting_without_a_usable_reply_is_not_rejected(reply):
    drv, stub = make(reply)
    with pytest.raises(DriverError) as ei:
        await drv.write_setting("discharge", True)
    assert not isinstance(ei.value, WriteRejected)
    assert len(stub.sent) == 1 and stub.disconnects == 1


@pytest.mark.parametrize("reply, rejected", [(None, False), (frame(0x86, 72, b""), True)],
                         ids=["silent", "refused"])
async def test_parallel_mode_stops_at_the_first_failure(reply, rejected):
    drv, stub = make({**acks(), 72: reply})
    with pytest.raises(DriverError) as ei:
        await drv.write_setting("parallel_mode", False)
    assert isinstance(ei.value, WriteRejected) is rejected
    assert [f[5] for f in stub.sent] == [71, 72] and stub.disconnects == 1


@pytest.mark.parametrize("key, value", [
    ("charge_mos", True),
    ("charge_low_temp", -1),  # never below 0 C
    ("charge_voltage_limit", 14.7),
    ("discharge", 2),
])
async def test_write_setting_sends_nothing_it_does_not_know_or_allow(key, value):
    drv, stub = make(acks())
    with pytest.raises(DriverError) as ei:
        await drv.write_setting(key, value)
    assert not isinstance(ei.value, WriteRejected)
    assert stub.sent == []


# --- setting declarations and present values ------------------------------------

def dp70_payload() -> bytes:
    items = ((3650, 3350), (2500, 2950), (1460, 1340), (1000, 1180))
    head = b"".join(
        struct.pack(">6H", value, 0, 0, recover, 0, 0) + bytes.fromhex("0a6400")
        for value, recover in items
    )
    return head + bytes.fromhex(
        "03e8083403e84834538840320c6400c834d388c06464c800c9c4e710c0960ac800"
    )


DP50 = bytes.fromhex(
    "020c4417700000004d006400000c800dac0af00d480f3c0c80001e01f4000f001eea60000540004bb84032"
)

PRESENT = {
    "charge_voltage_limit": 14.6,
    "charge_current_limit": 210,
    "discharge_current_limit": 210,
    "discharge_cutoff_voltage": 10.0,
    "discharge_cutoff_voltage_recover": 11.8,
    "charge_high_temp": 55,
    "charge_high_temp_recover": 50,
    "charge_low_temp": 0,
    "charge_low_temp_recover": 2,
    "discharge_high_temp": 60,
    "discharge_high_temp_recover": 55,
    "discharge_low_temp": -20,
    "discharge_low_temp_recover": -15,
    "sleep_timeout": 30,
    "parallel_mode": False,
}
RAW = {1: DP1, 50: DP50, 70: dp70_payload()}


def test_declared_settings():
    drv, _ = make({})
    by_key = {s.key: s for s in drv.settings}
    assert {k: (s.kind, s.lo, s.hi, s.step, s.unit) for k, s in by_key.items()} == {
        "charge_voltage_limit": ("number", 13.8, 14.6, 0.1, "V"),
        "charge_current_limit": ("number", 10, 210, 1, "A"),
        "discharge_current_limit": ("number", 10, 210, 1, "A"),
        "discharge_cutoff_voltage": ("number", 10.0, 12.0, 0.1, "V"),
        "charge_high_temp": ("number", 40, 55, 1, "C"),
        "charge_low_temp": ("number", 0, 10, 1, "C"),
        "discharge_high_temp": ("number", 45, 60, 1, "C"),
        "discharge_low_temp": ("number", -20, 5, 1, "C"),
        "sleep_timeout": ("number", 5, 60, 1, "min"),
        "parallel_mode": ("switch", None, None, None, ""),
        "discharge": ("switch", None, None, None, ""),
    }
    assert "14.6 V" in by_key["parallel_mode"].warning
    assert "phone app" in by_key["discharge"].warning
    assert {k for k, s in by_key.items() if s.dangerous} == {
        "discharge", "discharge_current_limit"}
    assert by_key["discharge"].is_dangerous(False) and not by_key["discharge"].is_dangerous(True)
    assert by_key["discharge_current_limit"].is_dangerous(150)
    assert [k for k, s in by_key.items() if s.live] == ["discharge"]


def test_identity_data_point_is_private():
    assert WattcycleBattery.private_settings == frozenset({146})


@pytest.mark.parametrize("key,reading,value,text", [
    ("charge_voltage_limit", {"voltage": 14.0}, 14.0, "stop charging"),
    ("charge_current_limit", {"current": 60.0}, 50, "stop charging"),
    ("charge_high_temp", {"cell_temp_c": 45.0}, 44, "stop charging"),
    ("charge_low_temp", {"cell_temp_c": 1.0}, 2, "stop charging"),
    ("discharge_current_limit", {"current": -50.0}, 50, "stop discharging"),
    ("discharge_cutoff_voltage", {"voltage": 11.5}, 11.6, "stop discharging"),
    ("discharge_high_temp", {"cell_temp_c": 50.0}, 50, "stop discharging"),
    ("discharge_low_temp", {"cell_temp_c": 1.0}, 3, "stop discharging"),
])
def test_a_limit_that_is_already_passed_is_warned_about(key, reading, value, text):
    normal = SimpleNamespace(voltage=13.2, current=0.0, cell_temp_c=20.0, details={})
    setting = next(s for s in WattcycleBattery.settings if s.key == key)
    assert not [w for w in setting.warnings(value, normal) if "already" in w or "known" in w]
    [warning] = [w for w in setting.warnings(value, SimpleNamespace(**{**vars(normal), **reading}))
                 if "already" in w]
    assert text in warning
    assert ("may never arrive" in warning) == ("discharging" in text)
    assert "not known" in " ".join(setting.warnings(value, None))


def test_the_hottest_cell_counts_for_the_high_limits():
    setting = next(s for s in WattcycleBattery.settings if s.key == "charge_high_temp")
    reading = SimpleNamespace(cell_temp_c=20.0, details={
        "analog": {"cell_temperatures": [20.0, 48.0, 3000.0]}})
    assert "48 C" in " ".join(setting.warnings(45, reading))


def test_limits_that_can_cut_the_power_say_so():
    by_key = {s.key: s for s in WattcycleBattery.settings}
    for key in ("discharge_current_limit", "discharge_cutoff_voltage", "discharge_high_temp",
                "discharge_low_temp"):
        assert "cuts the power to everything" in by_key[key].warning
        assert "this Pi" in by_key[key].warning
    discharge = by_key["discharge"]
    assert "may never arrive" in discharge.warnings(False, None)[0]
    assert discharge.warnings(True, None) == []


def test_discharge_current_limit_carries_the_discharge_warning():
    by_key = {s.key: s for s in WattcycleBattery.settings}
    warning = by_key["discharge_current_limit"].warning
    assert "phone app" in warning and "phone app" in by_key["discharge"].warning


def test_setting_values():
    drv, _ = make({})
    assert drv.setting_values(RAW) == PRESENT


@pytest.mark.parametrize("on", [True, False])
def test_setting_values_takes_discharge_from_the_reading(on):
    drv, _ = make({})
    reading = to_reading(
        AnalogQuantity(cell_temperatures=[20.0]),
        WarningInfo(status_register_3=6 if on else 2),
        1.0,
    )
    helper = {"present_discharge_current": 0}
    assert drv.setting_values(RAW, reading) == {**PRESENT, **helper, "discharge": on}
    assert drv.setting_values({}, reading) == {**helper, "discharge": on}


def dp70_with(recovery: int, pack: int = 1460, pack_recovery: int = 1340,
              cell: int = 3650) -> bytes:
    raw = bytearray(dp70_payload())
    for off, word in ((0, cell), (6, recovery), (30, pack), (36, pack_recovery)):
        raw[off:off + 2] = struct.pack(">H", word)
    return bytes(raw)


@pytest.mark.parametrize("payload, expected", [
    (dp70_with(3540), True),
    (dp70_with(3540, pack_recovery=1380), True),  # on does not write pack recovery
    (dp70_with(3350), False),
    # half-applied on: the recovery was written, pack over-voltage was not
    (dp70_with(3540, pack=1450), None),
    (dp70_with(3540, cell=3600), None),
    # half-applied off: everything but pack recovery was written
    (dp70_with(3350, pack_recovery=1380), None),
    (dp70_with(3350, pack=1450), None),
    (dp70_with(3350, cell=3600), None),
    (dp70_with(3400), None),
], ids=["on", "on_any_pack_recovery", "off", "half_on_pack", "half_on_cell",
        "half_off_pack_recovery", "half_off_pack", "half_off_cell", "neither"])
def test_setting_values_parallel_mode_needs_the_whole_set(payload, expected):
    drv, _ = make({})
    assert drv.setting_values({70: payload}).get("parallel_mode") is expected


@pytest.mark.parametrize("current, present", [(-42.5, 42.5), (0.0, 0), (12.0, 0)])
def test_setting_values_reports_the_present_discharge_current(current, present):
    drv, _ = make({})
    aq = AnalogQuantity(cell_temperatures=[20.0], current=current)
    reading = to_reading(aq, WarningInfo(), 1.0)
    assert drv.setting_values({}, reading)["present_discharge_current"] == present


def test_discharge_current_limit_is_not_set_below_the_present_current():
    drv, _ = make({})
    current = {"present_discharge_current": 42.5}
    drv.check_setting("discharge_current_limit", 43, current)
    with pytest.raises(ValueError, match="present discharge current"):
        drv.check_setting("discharge_current_limit", 42, current)
    with pytest.raises(ValueError, match="present discharge current is not known"):
        drv.check_setting("discharge_current_limit", 210, {})
    drv.check_setting("charge_current_limit", 10, current)


def test_setting_values_leaves_out_what_short_payloads_do_not_hold():
    drv, _ = make({})
    assert drv.setting_values({}) == {}
    assert drv.setting_values({1: b"\x0c", 50: DP50[:32], 70: b"\x0e\x42"}) == {}
    assert set(drv.setting_values({1: DP1[:12]})) == {
        "charge_high_temp", "charge_high_temp_recover"
    }
    # everything but the last byte of the discharge current limit
    assert "parallel_mode" not in drv.setting_values({70: dp70_payload()[:37]})
    assert set(drv.setting_values({70: dp70_payload()[:76]})) == {
        "parallel_mode", "charge_voltage_limit", "discharge_cutoff_voltage",
        "discharge_cutoff_voltage_recover", "charge_current_limit",
    }


@pytest.mark.parametrize("key, recover, allowed, refused", [
    ("charge_high_temp", 50, 51, 50),
    ("discharge_high_temp", 55, 56, 55),
    ("charge_low_temp", 2, 2, 3),
    ("discharge_low_temp", -15, -15, -14),
    ("discharge_cutoff_voltage", 11.8, 11.7, 11.8),
])
def test_check_setting_keeps_trip_and_recover_in_order(key, recover, allowed, refused):
    drv, _ = make({})
    current = {f"{key}_recover": recover}
    drv.check_setting(key, allowed, current)
    with pytest.raises(ValueError, match="recover"):
        drv.check_setting(key, refused, current)
    with pytest.raises(ValueError, match="present recover value is not known"):
        drv.check_setting(key, allowed, {})


def test_check_setting_without_a_recover_rule():
    drv, _ = make({})
    for key, value in (("charge_voltage_limit", 14.0), ("sleep_timeout", 15),
                       ("discharge", False), ("parallel_mode", True)):
        drv.check_setting(key, value, {})


@pytest.mark.parametrize("current", [None, float("nan"), float("inf"), float("-inf")])
def test_setting_values_leaves_out_an_unknown_discharge_current(current):
    drv, _ = make({})
    aq = AnalogQuantity(cell_temperatures=[20.0])
    reading = dataclasses.replace(to_reading(aq, WarningInfo(), 1.0), current=current)
    assert "present_discharge_current" not in drv.setting_values({}, reading)


def test_charge_low_temp_stays_within_the_cold_limits_gap_of_its_recover():
    drv, _ = make({})
    current = {"charge_low_temp_recover": 14.0}
    drv.check_setting("charge_low_temp", 4, current)  # exactly 10 C below
    with pytest.raises(ValueError, match="more than 10 C below its recover value"):
        drv.check_setting("charge_low_temp", 3, current)
    drv.check_setting("discharge_low_temp", -20, {"discharge_low_temp_recover": 0})


async def test_each_connect_is_logged_with_the_name_of_the_device(caplog):
    caplog.set_level("DEBUG", "bluepowmon")
    battery, _ = make(good_replies())
    battery.name = "house"
    await battery.read()
    assert re.search(r"house: connected in \d+\.\d s", caplog.text)
