"""The guard in conftest.py: a test that reaches for Bluetooth fails, also if the program
catches the error."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

INNER = """
import asyncio, bleak

def test_caught():
    try:
        bleak.BleakClient("AA:BB:CC:DD:EE:01")
    except AssertionError:
        pass

def test_caught_scan():
    try:
        asyncio.run(bleak.BleakScanner.discover(timeout=0.1))
    except AssertionError:
        pass

def test_good():
    pass
"""


def test_a_caught_error_still_fails_the_test(tmp_path):
    shutil.copy(Path(__file__).parent / "conftest.py", tmp_path)
    (tmp_path / "test_inner.py").write_text(INNER)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_inner.py"],
        cwd=tmp_path, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, timeout=120)
    assert done.returncode == 1, done.stdout
    assert "ERROR test_inner.py::test_caught " in done.stdout
    assert "ERROR test_inner.py::test_caught_scan " in done.stdout
    assert "test_good" not in done.stdout
