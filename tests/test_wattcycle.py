import struct

import pytest
from wattcycle_ble.models import AnalogQuantity, WarningInfo
from wattcycle_ble.protocol import modbus_crc16

from bluepowmon.drivers.wattcycle import (
    CHARGE_MOS_OFF,
    CHARGE_MOS_ON,
    WRITE_ACK,
    DriverError,
    WattcycleBattery,
    WriteRejected,
    parse_cold_limits,
    to_reading,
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


def analog_payload(cell_temps=(25.0, 24.0), mos=30.0, pcb=28.0) -> bytes:
    p = bytes([4]) + b"".join(struct.pack(">H", v) for v in (3300, 3301, 3302, 3303))
    temps = [mos, pcb, *cell_temps]
    p += bytes([len(temps)]) + b"".join(struct.pack(">H", deci_k(t)) for t in temps)
    p += bytes([0x40, 25])  # +2.5 A in the library's convention
    p += struct.pack(">HHHHHH", 1321, 500, 1000, 12, 1000, 50)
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
