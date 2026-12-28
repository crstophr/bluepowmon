import errno
import logging
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from bluepowmon import lockfile

try:
    import fcntl
except ImportError:
    fcntl = None

needs_fcntl = pytest.mark.skipif(fcntl is None, reason="needs flock")

HOLD = """
import sys
from bluepowmon import lockfile
try:
    with lockfile.hold(sys.argv[1]):
        print("held", flush=True)
        sys.stdin.read()
except lockfile.InUse:
    print("in use", flush=True)
"""


def child(db):
    return subprocess.Popen([sys.executable, "-c", HOLD, db], text=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "x.db")


@needs_fcntl
def test_a_second_process_is_refused_until_the_first_lets_go(db):
    with lockfile.hold(db):
        with child(db) as second:
            assert second.communicate(timeout=30)[0] == "in use\n"
    with child(db) as third:
        assert third.communicate(timeout=30)[0] == "held\n"


@needs_fcntl
def test_a_killed_process_leaves_no_lock(db):
    with child(db) as first:
        try:
            assert first.stdout.readline() == "held\n"
            with pytest.raises(lockfile.InUse):
                with lockfile.hold(db):
                    pass
        finally:
            first.kill()
    assert os.path.exists(db + ".lock")
    with lockfile.hold(db):
        pass


@needs_fcntl
def test_the_lock_of_another_user_is_found(db, monkeypatch):
    real = os.open

    def not_ours(path, flags, *mode):
        if flags & os.O_RDWR:
            raise PermissionError(errno.EACCES, "not ours", path)
        return real(path, flags, *mode)

    with lockfile.hold(db):
        monkeypatch.setattr(os, "open", not_ours)
        with pytest.raises(lockfile.InUse):
            with lockfile.hold(db):
                pass


@needs_fcntl
def test_without_its_directory_it_goes_on_with_a_warning(tmp_path, caplog):
    entered = False
    with caplog.at_level(logging.WARNING):
        with lockfile.hold(str(tmp_path / "missing" / "x.db")):
            entered = True
    assert entered and "without a lock" in caplog.text


@needs_fcntl
def test_the_file_can_be_read_by_all_whatever_the_umask(db):
    """Else one made by root is of no use to the service."""
    before = os.umask(0o077)
    try:
        with lockfile.hold(db):
            pass
        assert os.stat(db + ".lock").st_mode & 0o777 == 0o644
        os.chmod(db + ".lock", 0o600)  # made by an earlier version
        with lockfile.hold(db):
            pass
        assert os.stat(db + ".lock").st_mode & 0o777 == 0o644
    finally:
        os.umask(before)


# --- these run everywhere, with a stand-in for fcntl ----------------------------------


def fake_fcntl(monkeypatch, flock):
    monkeypatch.setitem(sys.modules, "fcntl",
                        types.SimpleNamespace(flock=flock, LOCK_EX=2, LOCK_NB=4))
    monkeypatch.setattr(os, "fchmod", lambda _fd, _mode: None, raising=False)  # not on Windows


def test_a_held_lock_is_in_use(db, monkeypatch):
    asked = []

    def flock(fd, how):
        asked.append((fd, how))
        raise BlockingIOError(errno.EAGAIN, "held")

    fake_fcntl(monkeypatch, flock)
    with pytest.raises(lockfile.InUse):
        with lockfile.hold(db):
            pytest.fail("entered")
    [(fd, how)] = asked
    assert how == 6
    with pytest.raises(OSError):  # not left open
        os.fstat(fd)


def test_a_file_system_without_locks_does_not_stop_it(db, monkeypatch, caplog):
    def flock(_fd, _how):
        raise OSError(errno.ENOLCK, "no locks")

    fake_fcntl(monkeypatch, flock)
    entered = False
    with lockfile.hold(db):
        entered = True
    assert entered and "without a lock" in caplog.text


@pytest.mark.parametrize("fails", [False, True])
def test_the_file_is_made_readable_if_that_is_possible(db, monkeypatch, caplog, fails):
    fake_fcntl(monkeypatch, lambda _fd, _how: None)
    changed, entered = [], False

    def fchmod(_fd, mode):
        changed.append(mode)
        if fails:
            raise PermissionError(errno.EPERM, "not ours")

    Path(db + ".lock").touch()
    os.chmod(db + ".lock", 0o600)
    monkeypatch.setattr(os, "fchmod", fchmod, raising=False)
    with lockfile.hold(db):
        entered = True
    assert entered and changed == [0o644] and caplog.text == ""


def test_an_error_while_it_is_held_is_passed_on(db, monkeypatch, caplog):
    fake_fcntl(monkeypatch, lambda _fd, _how: None)
    with pytest.raises(BlockingIOError):
        with lockfile.hold(db):
            raise BlockingIOError("of the service")
    assert caplog.text == ""


def test_without_fcntl_it_does_nothing(db, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "fcntl", None)  # its import fails
    entered = False
    with lockfile.hold(db):
        entered = True
    assert entered and not os.path.exists(db + ".lock") and caplog.text == ""
