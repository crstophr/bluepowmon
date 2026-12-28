"""No test may reach real devices, whatever it forgets to replace."""
import bleak
import pytest


@pytest.fixture(autouse=True)
def no_bluetooth(monkeypatch):
    def refused(self, *_args, **_kwargs):
        raise AssertionError("a test reached for Bluetooth")

    for owner in (bleak.BleakClient, bleak.BleakScanner):
        monkeypatch.setattr(owner, "__init__", refused)
