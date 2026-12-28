import asyncio
import re
from types import SimpleNamespace

import pytest

from bluepowmon.drivers import DriverError, WriteRejected
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.drivers.renogy import (
    RenogyCharger,
    build_read,
    build_write,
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


async def test_the_connect_limit_is_passed_on(monkeypatch):
    stub = StubClient({}, fail_connect=True)
    built = []

    def client(target, **kw):
        built.append((target, kw))
        return stub

    monkeypatch.setattr("bluepowmon.drivers.renogy.BleakClient", client)
    with pytest.raises(DriverError):
        await RenogyCharger("AA:BB:CC:DD:EE:02").read()
    assert built == [("AA:BB:CC:DD:EE:02", {"timeout": 10.0})]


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
    from bluepowmon.drivers import BatteryDriver, ChargerDriver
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
        want[start] = b"".join(r.to_bytes(2, "big") for r in regs)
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


async def test_disconnects_also_when_cancelled_while_notifications_are_switched_off():
    """Only disconnect() ends the connection to D-Bus, and the bus allows 256 of them."""
    stopping = asyncio.Event()

    class Hung(StubClient):
        async def stop_notify(self, char):
            stopping.set()
            await asyncio.Event().wait()

    stub = Hung(LIVE_REPLIES)
    reading = asyncio.create_task(
        RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub).read())
    await stopping.wait()
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading
    assert stub.disconnected


async def test_each_connect_is_logged_with_the_name_of_the_device(caplog):
    caplog.set_level("DEBUG", "bluepowmon")
    charger, _ = held_charger()
    charger.name = "roof"
    await charger.read()
    await charger.read()  # on the same connection
    assert len(re.findall(r"roof: connected in \d+\.\d s", caplog.text)) == 1


async def test_close_without_hold_open_is_harmless():
    stub = StubClient(LIVE_REPLIES)
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub)
    await charger.read()
    await charger.close()
    assert stub.disconnected


# --- setting writes -----------------------------------------------------------

# captured from the phone app on 2026-12-26, or built the same way
WRITE_FRAMES = [
    ("max_charging_current", 10, "60 06 e0 01 03 e8 e7 05"),
    ("max_charging_current", 30, "60 06 e0 01 0b b8 e0 f9"),
    ("low_solar_cutoff", 6, "60 06 e0 38 02 58 37 2c"),
    ("low_solar_cutoff", 7, "60 06 e0 38 02 bc 37 67"),
    ("boost_voltage", 13.9, "60 06 e0 08 00 8b 77 de"),
    ("boost_voltage", 14.0, "60 06 e0 08 00 8c 36 1c"),
    ("lithium_activation", False, "60 06 e0 1b 00 00 c6 7c"),
    ("lithium_activation", True, "60 06 e0 1b 00 01 07 bc"),
    ("battery_type", "user", "60 06 e0 04 00 00 f7 ba"),
    ("battery_type", "lithium", "60 06 e0 04 00 04 f6 79"),
    ("float_voltage", 13.8, "60 06 e0 09 00 8a e7 de"),
    ("over_voltage_protection", 15.9, "60 06 e0 05 00 9f e6 12"),
    ("low_voltage_recover", 12.6, "60 06 e0 0b 00 7e 47 99"),
    ("low_voltage_warning", 12.0, "60 06 e0 0c 00 78 76 5a"),
    ("low_voltage_disconnect", 11.1, "60 06 e0 0d 00 6f 67 94"),
    ("equalization_duration", 110, "60 06 e0 11 00 6e 67 92"),
    ("boost_duration", 110, "60 06 e0 12 00 6e 97 92"),
    ("equalization_interval", 28, "60 06 e0 13 00 1c 46 77"),
]
WRITE_10A = bytes.fromhex(WRITE_FRAMES[0][2])
REFUSAL = bytes.fromhex("60 86 04 12 7d")


@pytest.mark.parametrize("key, value, frame", WRITE_FRAMES)
async def test_write_setting_sends_the_captured_frame_once(key, value, frame):
    sent = bytes.fromhex(frame)
    stub = StubClient({sent: split(sent, 3)})  # the charger echoes the frame
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub)
    await charger.write_setting(key, value)
    assert stub.writes == [sent]
    assert stub.disconnected and not stub.notifying


def test_build_write():
    assert build_write(0x60, 0xE001, 1000) == WRITE_10A


async def test_write_setting_uses_the_configured_device_id():
    sent = build_write(0x61, 0xE001, 1000)
    stub = StubClient({sent: [sent]})
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", 0x61, client_factory=lambda a: stub)
    await charger.write_setting("max_charging_current", 10)
    assert stub.writes == [sent]


async def test_write_setting_refusal_is_write_rejected():
    stub = StubClient({WRITE_10A: [REFUSAL]})
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub, timeout=1)
    with pytest.raises(WriteRejected):
        await charger.write_setting("max_charging_current", 10)
    assert stub.writes == [WRITE_10A]
    assert stub.disconnected


@pytest.mark.parametrize("reply", [
    bytes.fromhex("60 06 e0 01 0b b8 e0 f9"),  # the echo of another value
    WRITE_10A[:-1] + bytes([WRITE_10A[-1] ^ 1]),  # bad CRC
    WRITE_10A[:6],  # short
    WRITE_10A + bytes(1),  # long
    with_crc(bytes([0x61, 0x86, 0x04])),  # another device's refusal
    with_crc(bytes([0x60, 0x83, 0x02])),  # a refused read
    REFUSAL[:-1] + bytes([REFUSAL[-1] ^ 1]),  # refusal with a bad CRC
    None,  # silence
])
async def test_write_setting_without_a_proper_echo_is_a_driver_error(reply):
    stub = StubClient({} if reply is None else {WRITE_10A: [reply]})
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub, timeout=0.05)
    with pytest.raises(DriverError) as ei:
        await charger.write_setting("max_charging_current", 10)
    assert not isinstance(ei.value, WriteRejected)
    assert stub.writes == [WRITE_10A]  # never repeated
    assert stub.disconnected


async def test_write_setting_error_does_not_quote_the_reply():
    stub = StubClient({WRITE_10A: [block_reply(0x001F, 9)[0]]})  # a stray serial number
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub)
    with pytest.raises(DriverError) as ei:
        await charger.write_setting("max_charging_current", 10)
    assert "00 1f" not in str(ei.value) and "001f" not in str(ei.value)


@pytest.mark.parametrize("key, value", [
    ("no_such_setting", 1),
    ("max_charging_current", 40),
    ("battery_type", "gel"),
])
async def test_write_setting_sends_nothing_for_a_bad_request(key, value):
    stub = StubClient({})
    charger = RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: stub)
    with pytest.raises(DriverError):
        await charger.write_setting(key, value)
    assert stub.writes == []


async def test_write_setting_connect_failure_is_driver_error():
    stub = StubClient({}, fail_connect=True)
    with pytest.raises(DriverError):
        await RenogyCharger(
            "AA:BB:CC:DD:EE:02", client_factory=lambda a: stub
        ).write_setting("max_charging_current", 10)
    assert stub.writes == []


async def test_write_setting_keeps_a_held_link_and_drops_it_on_failure():
    charger, stubs = held_charger({**LIVE_REPLIES, WRITE_10A: [WRITE_10A]}, timeout=0.05)
    await charger.read()
    await charger.write_setting("max_charging_current", 10)
    assert len(stubs) == 1 and stubs[0].is_connected
    with pytest.raises(DriverError):
        await charger.write_setting("max_charging_current", 30)  # never answered
    assert not stubs[0].is_connected and not stubs[0].notifying


async def test_late_echo_of_a_failed_write_is_not_taken_for_the_next():
    charger, stubs = held_charger({}, timeout=0.05)
    with pytest.raises(DriverError):
        await charger.write_setting("max_charging_current", 10)
    stubs[0].handler(None, bytearray(WRITE_10A))  # arrives after the link was given up
    with pytest.raises(DriverError, match="timed out"):
        await charger.write_setting("max_charging_current", 10)
    assert len(stubs) == 2


async def test_leftover_bytes_on_a_held_link_are_not_taken_for_the_echo():
    charger, stubs = held_charger(timeout=0.05)
    await charger.read()
    stubs[0].handler(None, bytearray(WRITE_10A))  # unasked for, before the write
    with pytest.raises(DriverError, match="timed out"):
        await charger.write_setting("max_charging_current", 10)


async def test_cancelled_write_drops_the_link():
    charger, stubs = held_charger({}, timeout=30)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(charger.write_setting("max_charging_current", 10), 0.05)
    assert not stubs[0].is_connected and len(stubs[0].writes) == 1


# --- setting values and rules -------------------------------------------------


def raw_blocks(**changes):
    """Raw settings blocks as read_settings returns them; changes by register,
    as r_E004=0."""
    regs = {0xE001: [0] * 47, 0xE034: [0] * 5}
    values = {
        0xE001: 3000, 0xE004: 4, 0xE005: 160, 0xE007: 146, 0xE008: 142, 0xE009: 138,
        0xE00B: 126, 0xE00C: 120, 0xE00D: 111, 0xE011: 120, 0xE012: 90, 0xE013: 28,
        0xE01B: 1, 0xE038: 700,
    }
    values.update({int(name[2:], 16): value for name, value in changes.items()})
    for register, value in values.items():
        start = 0xE034 if register >= 0xE034 else 0xE001
        regs[start][register - start] = value
    return {
        start: b"".join(r.to_bytes(2, "big") for r in block) for start, block in regs.items()
    }


def charger_under_test():
    return RenogyCharger("AA:BB:CC:DD:EE:02", client_factory=lambda a: StubClient({}))


VALUES = {
    "max_charging_current": 30, "battery_type": "lithium", "over_voltage_protection": 16.0,
    "equalization_voltage": 14.6, "boost_voltage": 14.2, "float_voltage": 13.8,
    "low_voltage_recover": 12.6, "low_voltage_warning": 12.0, "low_voltage_disconnect": 11.1,
    "equalization_duration": 120, "boost_duration": 90, "equalization_interval": 28,
    "lithium_activation": True, "low_solar_cutoff": 7,
}


def test_declared_settings_match_the_spec():
    declared = {
        s.key: (s.kind, s.unit, s.lo, s.hi, s.step, s.choices) for s in RenogyCharger.settings
    }
    volts = ("number", "V", 12.0, 14.6, 0.1, ())
    low_volts = ("number", "V", 10.0, 13.5, 0.1, ())
    duration = ("number", "min", 10, 180, 10, ())
    assert declared == {
        "max_charging_current": ("number", "A", 10, 30, 10, ()),
        "battery_type": ("choice", "", None, None, None, ("lithium", "user")),
        "over_voltage_protection": ("number", "V", 14.0, 16.0, 0.1, ()),
        "equalization_voltage": volts,
        "boost_voltage": volts,
        "float_voltage": volts,
        "low_voltage_recover": low_volts,
        "low_voltage_warning": low_volts,
        "low_voltage_disconnect": low_volts,
        "equalization_duration": duration,
        "boost_duration": duration,
        "equalization_interval": ("number", "days", 1, 30, 1, ()),
        "lithium_activation": ("switch", "", None, None, None, ()),
        "low_solar_cutoff": ("number", "A", 0, 10, 1, ()),
    }
    warned = {s.key: s.warning for s in RenogyCharger.settings if s.warning}
    assert list(warned) == ["battery_type", "boost_voltage"]
    for other in ("over voltage", "equalization", "float"):
        assert other in warned["boost_voltage"]
    assert "14.8 V" in warned["battery_type"] and "14.6 V" in warned["battery_type"]
    assert not any(s.live for s in RenogyCharger.settings)
    [dangerous] = [s for s in RenogyCharger.settings if s.dangerous]
    assert dangerous.key == "battery_type"
    assert dangerous.is_dangerous("user") and not dangerous.is_dangerous("lithium")
    assert RenogyCharger.private_settings == {0x001F}


@pytest.mark.parametrize("key,value,volts,solar,passed", [
    ("boost_voltage", 13.0, 13.2, 0.0, True), ("boost_voltage", 14.0, 13.2, 0.0, False),
    ("over_voltage_protection", 14.0, 14.0, 0.0, True),
    ("equalization_voltage", 13.0, 13.2, 0.0, True), ("float_voltage", 13.0, 13.2, 0.0, True),
    ("low_solar_cutoff", 5, 13.2, 4.0, True), ("low_solar_cutoff", 3, 13.2, 4.0, False),
    ("low_solar_cutoff", 5, 13.2, 0.0, False),  # nothing to stop
    ("low_solar_cutoff", 0, 13.2, 4.0, False),  # switched off
])
def test_a_charger_limit_that_is_already_passed_is_warned_about(
        key, value, volts, solar, passed):
    setting = next(s for s in RenogyCharger.settings if s.key == key)
    reading = SimpleNamespace(battery_voltage=volts, pv_current=solar)
    warned = [w for w in setting.warnings(value, reading) if "already" in w]
    assert len(warned) == passed and all("stop charging" in w for w in warned)


def test_nothing_decoded_without_the_private_blocks_names_the_serial():
    raw = {**raw_blocks(), 0x001F: b"TESTSERIAL01"}
    assert "TESTSERIAL01" in str(charger_under_test().describe_settings(raw))
    public = {k: v for k, v in raw.items() if k not in RenogyCharger.private_settings}
    assert "TESTSERIAL01" not in str(charger_under_test().describe_settings(public))


def test_setting_values():
    values = charger_under_test().setting_values(raw_blocks())
    assert values == VALUES
    assert values["lithium_activation"] is True


@pytest.mark.parametrize("code, name", [
    (0, "user"), (1, "flooded"), (2, "sealed"), (3, "gel"), (4, "lithium"),
])
def test_setting_values_battery_types(code, name):
    charger = charger_under_test()
    assert charger.setting_values(raw_blocks(r_E004=code))["battery_type"] == name
    assert ("battery type", name) in charger.describe_settings(raw_blocks(r_E004=code))


def test_setting_values_leave_out_what_is_unknown():
    values = charger_under_test().setting_values(raw_blocks(r_E004=9, r_E01B=2))
    assert "battery_type" not in values and "lithium_activation" not in values


def test_setting_values_from_missing_or_short_blocks():
    charger = charger_under_test()
    assert charger.setting_values({}) == {}
    assert charger.setting_values({0x000C: bytes(16)}) == {}
    short = raw_blocks()
    short[0xE001] = short[0xE001][:2 * 4 + 1]  # ends inside the fifth register
    del short[0xE034]
    assert charger.setting_values(short) == {
        "max_charging_current": 30, "battery_type": "lithium",
    }


def test_lithium_activation_is_described():
    charger = charger_under_test()
    assert ("lithium activation", "on") in charger.describe_settings(raw_blocks())
    assert ("lithium activation", "off") in charger.describe_settings(raw_blocks(r_E01B=0))
    assert ("lithium activation", "2") in charger.describe_settings(raw_blocks(r_E01B=2))


ALWAYS = ("max_charging_current", "battery_type", "low_solar_cutoff")
USER_ONLY = (
    "over_voltage_protection", "equalization_voltage", "float_voltage", "low_voltage_recover",
    "low_voltage_warning", "low_voltage_disconnect", "equalization_duration",
    "boost_duration", "equalization_interval",
)


@pytest.mark.parametrize("key", USER_ONLY)
def test_user_only_setting_is_refused_in_lithium(key):
    with pytest.raises(ValueError, match=f"{key}.*type user.*lithium"):
        charger_under_test().check_setting(key, VALUES[key], VALUES)


def test_boost_voltage_and_lithium_activation_types():
    charger = charger_under_test()
    charger.check_setting("boost_voltage", 12.0, VALUES)  # no order kept in lithium
    charger.check_setting("lithium_activation", False, VALUES)
    with pytest.raises(ValueError, match="lithium or user.*gel"):
        charger.check_setting("boost_voltage", 14.0, {**VALUES, "battery_type": "gel"})
    with pytest.raises(ValueError, match="type lithium.*user"):
        charger.check_setting("lithium_activation", True, {**VALUES, "battery_type": "user"})


@pytest.mark.parametrize("key", [*USER_ONLY, "boost_voltage", "lithium_activation"])
def test_unknown_battery_type_is_refused(key):
    current = {k: v for k, v in VALUES.items() if k != "battery_type"}
    with pytest.raises(ValueError, match="unknown"):
        charger_under_test().check_setting(key, VALUES[key], current)


@pytest.mark.parametrize("battery_type", ["lithium", "user", "gel", None])
def test_not_applicable_says_what_check_setting_refuses(battery_type):
    charger = charger_under_test()
    current = {**USER, "battery_type": battery_type}
    for key in (*ALWAYS, *USER_ONLY, "boost_voltage", "lithium_activation"):
        reason = charger.not_applicable(key, current)
        if reason:
            with pytest.raises(ValueError) as refused:
                charger.check_setting(key, current[key], current)
            assert str(refused.value) == f"{key}: {reason}"
        else:
            charger.check_setting(key, current[key], current)


@pytest.mark.parametrize("key", ALWAYS)
def test_settings_allowed_in_any_type(key):
    charger = charger_under_test()
    for current in (VALUES, {**VALUES, "battery_type": "gel"}, {}):
        charger.check_setting(key, VALUES[key], current)


USER = {**VALUES, "battery_type": "user", "over_voltage_protection": 15.0,
        "equalization_voltage": 14.4, "boost_voltage": 14.2}


@pytest.mark.parametrize("key, good, bad, other", [
    ("over_voltage_protection", 14.5, 14.4, "equalization_voltage"),
    ("equalization_voltage", 14.2, 14.1, "boost_voltage"),
    ("equalization_voltage", 14.6, 15.0, "over_voltage_protection"),
    ("boost_voltage", 14.4, 14.5, "equalization_voltage"),
    ("boost_voltage", 13.8, 13.7, "float_voltage"),
    ("float_voltage", 14.2, 14.3, "boost_voltage"),
    ("low_voltage_recover", 12.1, 12.0, "low_voltage_warning"),
    ("low_voltage_warning", 12.5, 12.6, "low_voltage_recover"),
    ("low_voltage_warning", 11.2, 11.1, "low_voltage_disconnect"),
    ("low_voltage_disconnect", 11.9, 12.0, "low_voltage_warning"),
])
def test_order_rules_in_user_type(key, good, bad, other):
    charger = charger_under_test()
    charger.check_setting(key, good, USER)
    with pytest.raises(ValueError, match=f"{key}.*{other}"):
        charger.check_setting(key, bad, USER)


def test_order_that_cannot_be_checked_is_refused():
    current = {k: v for k, v in USER.items() if k != "equalization_voltage"}
    with pytest.raises(ValueError, match="equalization_voltage.*unknown"):
        charger_under_test().check_setting("boost_voltage", 14.0, current)


def test_durations_have_no_order_rule():
    charger_under_test().check_setting("boost_duration", 10, {"battery_type": "user"})
