"""No test may reach real devices, whatever it forgets to replace."""
import bleak
import pytest


@pytest.fixture(autouse=True)
def no_bluetooth(monkeypatch):
    """The service catches the error as that of a failed read, so the test also fails at its
    end."""
    reached = []

    def refused(self, *_args, **_kwargs):
        reached.append(type(self).__name__)
        raise AssertionError("a test reached for Bluetooth")

    for owner in (bleak.BleakClient, bleak.BleakScanner):
        monkeypatch.setattr(owner, "__init__", refused)
    yield
    assert reached == [], "the test reached for Bluetooth"
