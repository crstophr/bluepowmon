"""No test may reach real devices, whatever it forgets to replace."""
import bleak
import pytest

from bluepowmon import adapter, clock


@pytest.fixture(autouse=True)
def no_bluetooth(monkeypatch):
    """The service catches the error as that of a failed read, so the test also fails at its
    end."""
    reached = []

    def refused(*args, **_kwargs):
        reached.append(type(args[0]).__name__ if args else "the system bus")
        raise AssertionError("a test reached for Bluetooth")

    for owner in (bleak.BleakClient, bleak.BleakScanner):
        monkeypatch.setattr(owner, "__init__", refused)
    # nor the system bus: `bluepowmon run` gets no adapter, on Linux either
    monkeypatch.setattr(adapter._SystemBus, "open", refused)
    monkeypatch.setattr(adapter, "system_adapter", adapter.NoAdapter)
    yield
    assert reached == [], "the test reached for Bluetooth"


@pytest.fixture(autouse=True)
def made_up_boot(monkeypatch):
    """The same on each computer. A test that needs another one gives it to the Service."""
    monkeypatch.setattr(clock, "read_boot_id", lambda: "made-up-boot")
