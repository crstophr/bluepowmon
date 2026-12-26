import pytest

from bluepowmon.drivers import DriverError
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.drivers.renogy import (
    RenogyCharger,
    build_read,
    modbus_crc,
    parse_read_reply,
    to_charger_reading,
)

LIVE = bytes.fromhex(
    "60 03 44 00 84 00 00 18 19" + " 00 00" * 7 + " 00 7e 00 84" + " 00 00" * 8
    + " 00 01" + " 00 00" * 13 + " d6 5d"
)
# the same block as LIVE, with the three further registers the charger answers
LIVE37 = bytes([0x60, 0x03, 74]) + LIVE[3:-2] + bytes(6)
LIVE37 += modbus_crc(LIVE37)
MODEL = bytes.fromhex("60 03 10 52 42 43 33 30 44 31 53 2d 47 35 20 20 20 20 20 e5 fc")


def with_crc(body: bytes) -> bytes:
    return body + modbus_crc(body)


def test_build_read_matches_capture():
    assert build_read(0x60, 0x0101, 0x22).hex(" ") == "60 03 01 01 00 22 9d 9e"
    assert build_read(0x60, 0x000C, 8).hex(" ") == "60 03 00 0c 00 08 8c 7e"


def test_captured_frames_have_valid_crc():
    for captured in (LIVE, MODEL):
        assert modbus_crc(captured[:-2]) == captured[-2:]


def test_parse_live_block():
    regs = parse_read_reply(LIVE, 0x60, 0x22)
    assert len(regs) == 0x22
    r = to_charger_reading(regs, "RBC30D1S-G5", 0.0)
    assert r.battery_voltage == 13.2
    assert r.controller_temp_c == 24 and r.battery_temp_c == 25
    assert r.model == "RBC30D1S-G5"


def test_model_reply():
    regs = parse_read_reply(MODEL, 0x60, 8)
    text = b"".join(r.to_bytes(2, "big") for r in regs).decode("ascii").strip()
    assert text == "RBC30D1S-G5"


def test_bad_crc_raises():
    bad = LIVE[:-1] + bytes([LIVE[-1] ^ 1])
    with pytest.raises(DriverError):
        parse_read_reply(bad, 0x60, 0x22)


def test_short_frame_raises():
    with pytest.raises(DriverError):
        parse_read_reply(LIVE[:-3], 0x60, 0x22)
    with pytest.raises(DriverError):
        parse_read_reply(b"", 0x60, 0x22)


def test_wrong_device_id_raises():
    with pytest.raises(DriverError):
        parse_read_reply(with_crc(bytes([0x61]) + LIVE[1:-2]), 0x60, 0x22)


def test_exception_reply_raises():
    with pytest.raises(DriverError, match="exception"):
        parse_read_reply(with_crc(bytes([0x60, 0x83, 0x02])), 0x60, 0x22)


def test_wrong_function_raises():
    with pytest.raises(DriverError):
        parse_read_reply(with_crc(bytes([0x60, 0x04]) + LIVE[2:-2]), 0x60, 0x22)


def test_wrong_byte_count_raises():
    body = bytearray(LIVE[:-2])
    body[2] = 0x42
    with pytest.raises(DriverError):
        parse_read_reply(with_crc(bytes(body)), 0x60, 0x22)


def test_negative_temperature():
    regs = [0] * 0x22
    regs[2] = (0x85 << 8) | 0x05
    r = to_charger_reading(regs, "X", 0.0)
    assert r.controller_temp_c == -5 and r.battery_temp_c == 5
    regs[2] = (0x18 << 8) | 0x85
    assert to_charger_reading(regs, "X", 0.0).battery_temp_c == -5


def test_other_fields():
    regs = [0] * 0x22
    regs[1], regs[3], regs[4], regs[6], regs[7] = 1234, 140, 2550, 180, 301
    regs[31], regs[32] = 0x0102, 0x0004
    r = to_charger_reading(regs, "X", 7.0)
    assert r.ts == 7.0
    assert r.charge_current == 12.34 and r.alternator_voltage == 14.0
    assert r.alternator_current == 25.5 and r.pv_voltage == 18.0 and r.pv_current == 3.01
    assert r.charging_state == 2 and r.fault_bits == 4


class StubClient:
    def __init__(self, replies, fail_connect=False):
        self.replies = replies  # request bytes -> list of notification chunks
        self.fail_connect = fail_connect
        self.writes = []
        self.handler = None
        self.disconnected = False
        self.notifying = False

    async def connect(self):
        if self.fail_connect:
            raise OSError("no device")

    async def start_notify(self, char, handler):
        if self.notifying:
            raise RuntimeError("already notifying (BlueZ would reject this)")
        self.notifying = True
        self.handler = handler

    async def stop_notify(self, char):
        self.notifying = False

    async def write_gatt_char(self, char, data, response=True):
        assert response is False
        self.writes.append(bytes(data))
        for chunk in self.replies.get(bytes(data), []):
            self.handler(None, bytearray(chunk))

    async def disconnect(self):
        self.disconnected = True


def split(frame, at):
    return [frame[:at], frame[at:]]


async def test_read_through_stub_with_split_notifications():
    stub = StubClient({
        build_read(0x60, 0x000C, 8): split(MODEL, 7),
        build_read(0x60, 0x0101, 37): split(LIVE37, 20),
    })
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", clock=lambda: 5.0, client_factory=lambda a: stub)
    r = await charger.read()
    assert r.model == "RBC30D1S-G5" and r.battery_voltage == 13.2 and r.ts == 5.0
    assert all(w[1] == 0x03 for w in stub.writes)
    assert stub.disconnected


async def test_read_connect_failure_is_driver_error():
    stub = StubClient({}, fail_connect=True)
    with pytest.raises(DriverError) as ei:
        await RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub).read()
    assert isinstance(ei.value.__cause__, OSError)
    assert stub.disconnected


async def test_read_timeout_is_driver_error():
    stub = StubClient({})  # never replies
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub, timeout=0.05)
    with pytest.raises(DriverError, match="timed out"):
        await charger.read()
    assert stub.disconnected


async def test_exception_reply_through_stub_does_not_wait():
    exc = with_crc(bytes([0x60, 0x83, 0x02]))
    stub = StubClient({build_read(0x60, 0x000C, 8): [exc]})
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub, timeout=1)
    with pytest.raises(DriverError, match="exception"):
        await charger.read()


async def test_model_read_once_per_instance():
    stub = StubClient({
        build_read(0x60, 0x000C, 8): [MODEL],
        build_read(0x60, 0x0101, 37): [LIVE37],
    })
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub)
    first = await charger.read()
    second = await charger.read()
    assert len(stub.writes) == 3  # model, live, live
    assert first.model == second.model == "RBC30D1S-G5"


async def test_failed_model_read_is_not_cached():
    stub = StubClient({})  # never replies: the model request times out
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub, timeout=0.05)
    with pytest.raises(DriverError):
        await charger.read()
    with pytest.raises(DriverError):
        await charger.read()
    model_req = build_read(0x60, 0x000C, 8)
    assert stub.writes.count(model_req) == 2


# --- hardening: plausibility, protocols, odd frames ----------------------------------


def test_implausible_charger_temperatures_become_none():
    regs = [0] * 0x22
    regs[2] = (0x7F << 8) | 0x6E  # +127 and +110
    r = to_charger_reading(regs, "X", 0.0)
    assert r.controller_temp_c is None and r.battery_temp_c is None
    regs[2] = (0xFF << 8) | 0xC9  # -127 and -73
    r = to_charger_reading(regs, "X", 0.0)
    assert r.controller_temp_c is None and r.battery_temp_c is None


def test_charger_temperature_limits_are_inclusive():
    regs = [0] * 0x22
    regs[2] = (100 << 8) | 0xA8  # +100 and -40
    r = to_charger_reading(regs, "X", 0.0)
    assert r.controller_temp_c == 100 and r.battery_temp_c == -40
    regs[2] = (101 << 8) | 0xA9  # +101 and -41
    r = to_charger_reading(regs, "X", 0.0)
    assert r.controller_temp_c is None and r.battery_temp_c is None


def test_drivers_are_declared_against_their_protocols():
    from bluepowmon.drivers import BatteryDriver
    from bluepowmon.drivers.renogy import ChargerDriver
    from bluepowmon.drivers.wattcycle import WattcycleBattery

    assert BatteryDriver in WattcycleBattery.__mro__
    assert BatteryDriver in FakeBattery.__mro__
    assert ChargerDriver in RenogyCharger.__mro__
    assert ChargerDriver in FakeCharger.__mro__


def test_trailing_bytes_after_a_valid_frame_are_rejected():
    with pytest.raises(DriverError, match="length"):
        parse_read_reply(LIVE + b"\x00", 0x60, 0x22)
    with pytest.raises(DriverError):
        parse_read_reply(LIVE + LIVE[:5], 0x60, 0x22)


def test_reply_with_fewer_registers_than_requested_is_rejected():
    body = bytes([0x60, 0x03, 0x10]) + bytes(16)  # a model-sized reply
    with pytest.raises(DriverError, match="byte count"):
        parse_read_reply(with_crc(body), 0x60, 0x22)


def test_short_register_list_is_rejected():
    with pytest.raises(DriverError, match="registers"):
        to_charger_reading([0] * 0x21, "X", 0.0)


async def test_trailing_bytes_through_stub_are_a_driver_error():
    stub = StubClient({
        build_read(0x60, 0x000C, 8): [MODEL],
        build_read(0x60, 0x0101, 37): [LIVE37 + b"\x00\x00"],
    })
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub)
    with pytest.raises(DriverError):
        await charger.read()


async def test_model_with_invalid_ascii_bytes_is_replaced_not_fatal():
    body = bytes([0x60, 0x03, 0x10]) + b"RBC\xff\xfe30D1S-G5   "
    assert len(body) == 3 + 16
    stub = StubClient({
        build_read(0x60, 0x000C, 8): [with_crc(body)],
        build_read(0x60, 0x0101, 37): [LIVE37],
    })
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub)
    r = await charger.read()
    assert r.model == "RBC\ufffd\ufffd30D1S-G5"


async def test_live_read_asks_for_37_registers():
    stub = StubClient({
        build_read(0x60, 0x000C, 8): [MODEL],
        build_read(0x60, 0x0101, 37): [LIVE37],
    })
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub)
    r = await charger.read()
    assert stub.writes[-1] == build_read(0x60, 0x0101, 37)
    assert len(r.registers) == 37


def test_registers_kept():
    assert to_charger_reading(list(range(37)), "M", 1.0).registers == tuple(range(37))
    r = to_charger_reading(list(range(34)), "M", 1.0)
    assert r.registers == tuple(range(34))


# --- settings snapshot --------------------------------------------------------

SETTINGS_BLOCKS = ((0x000C, 8), (0x0014, 2), (0x001F, 9), (0xE001, 47), (0xE034, 5))


def block_reply(start, count):
    regs = [(start + i) & 0xFFFF for i in range(count)]
    body = bytes([0x60, 0x03, 2 * count]) + b"".join(r.to_bytes(2, "big") for r in regs)
    return with_crc(body), regs


def settings_stub(skip=()):
    replies, want = {}, {}
    for start, count in SETTINGS_BLOCKS:
        if start in skip:
            continue
        frame, regs = block_reply(start, count)
        replies[build_read(0x60, start, count)] = split(frame, 3)
        want[start] = regs
    return StubClient(replies), want


def test_charger_settings_blocks():
    from bluepowmon.drivers.renogy import CHARGER_SETTINGS_BLOCKS

    assert CHARGER_SETTINGS_BLOCKS == SETTINGS_BLOCKS


async def test_charger_read_settings_reads_each_block():
    stub, want = settings_stub()
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub)
    assert await charger.read_settings() == want
    assert stub.writes == [build_read(0x60, s, c) for s, c in SETTINGS_BLOCKS]
    assert stub.disconnected and not stub.notifying


async def test_charger_read_settings_skips_a_silent_block(caplog):
    stub, want = settings_stub(skip=(0x001F,))
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub, timeout=0.05)
    got = await charger.read_settings()
    assert got == want and 0x001F not in got
    assert any(r.levelname == "WARNING" for r in caplog.records)


async def test_charger_read_settings_skips_an_exception_reply():
    stub, want = settings_stub(skip=(0xE034,))
    stub.replies[build_read(0x60, 0xE034, 5)] = [with_crc(bytes([0x60, 0x83, 0x02]))]
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub, timeout=1)
    assert await charger.read_settings() == want


async def test_charger_read_settings_all_silent_raises():
    stub = StubClient({})
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub, timeout=0.01)
    with pytest.raises(DriverError):
        await charger.read_settings()
    assert stub.disconnected


async def test_charger_read_settings_connect_failure_is_driver_error():
    stub = StubClient({}, fail_connect=True)
    with pytest.raises(DriverError):
        await RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub).read_settings()
    assert stub.disconnected


async def test_charger_read_settings_writes_only_read_frames():
    stub, _ = settings_stub(skip=(0x0014,))
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub, timeout=0.05)
    await charger.read_settings()
    assert stub.writes and all(w[1] == 0x03 for w in stub.writes)


# --- held-open connection ------------------------------------------------------

class HeldStub(StubClient):
    """A StubClient that tracks the link the way BleakClient.is_connected does."""

    def __init__(self, replies, fail_connect=False):
        super().__init__(replies, fail_connect)
        self.is_connected = False
        self.connects = 0

    async def connect(self):
        await super().connect()
        self.connects += 1
        self.is_connected = True

    async def disconnect(self):
        await super().disconnect()
        self.is_connected = False


LIVE_REPLIES = {
    build_read(0x60, 0x000C, 8): [MODEL],
    build_read(0x60, 0x0101, 37): [LIVE37],
}


def held_charger(replies=LIVE_REPLIES, **kw):
    stubs = []

    def factory(_target):
        stubs.append(HeldStub(replies))
        return stubs[-1]

    return RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=factory, hold_open=True, **kw), stubs


async def test_held_open_reads_share_one_connection():
    charger, stubs = held_charger()
    await charger.read()
    r = await charger.read()
    assert r.battery_voltage == 13.2
    assert len(stubs) == 1 and stubs[0].connects == 1
    assert stubs[0].is_connected and stubs[0].notifying


async def test_held_open_settings_and_read_share_one_connection():
    stub, _ = settings_stub()
    replies = {**stub.replies, **LIVE_REPLIES}
    charger, stubs = held_charger(replies)
    await charger.read()
    await charger.read_settings()
    assert len(stubs) == 1 and stubs[0].connects == 1


async def test_held_open_close_ends_the_connection():
    charger, stubs = held_charger()
    await charger.read()
    await charger.close()
    assert not stubs[0].is_connected and not stubs[0].notifying
    await charger.close()  # nothing open: no error


async def test_held_open_reconnects_after_a_failed_read():
    charger, stubs = held_charger({}, timeout=0.05)  # never replies
    with pytest.raises(DriverError, match="timed out"):
        await charger.read()
    assert not stubs[0].is_connected and not stubs[0].notifying
    with pytest.raises(DriverError):
        await charger.read()
    assert len(stubs) == 2


async def test_held_open_reconnects_when_the_link_was_lost():
    charger, stubs = held_charger()
    await charger.read()
    stubs[0].is_connected = False  # the BT-2 dropped the link between polls
    r = await charger.read()
    assert r.battery_voltage == 13.2
    assert len(stubs) == 2 and stubs[1].is_connected


async def test_held_open_cancelled_read_drops_the_connection():
    import asyncio

    charger, stubs = held_charger({}, timeout=30)  # never replies
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(charger.read(), 0.05)
    assert not stubs[0].is_connected


async def test_close_without_hold_open_is_harmless():
    stub = StubClient(LIVE_REPLIES)
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub)
    await charger.read()
    await charger.close()
    assert stub.disconnected
