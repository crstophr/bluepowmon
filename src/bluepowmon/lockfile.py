"""One process per database: a second one would compete with the first for the only
connection each device accepts, and for the database."""

from __future__ import annotations

import contextlib
import logging
import os
import stat
from collections.abc import Iterator

log = logging.getLogger(__name__)


class InUse(Exception):
    """Another process holds the lock of this database."""


def _open(path: str) -> int:
    cloexec = getattr(os, "O_CLOEXEC", 0)  # not on Windows
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | cloexec, 0o644)
    except PermissionError:  # made by another user; reading is enough for flock
        return os.open(path, os.O_RDONLY | cloexec)
    # the umask can have taken away the right to read, for example in a snapshot run by root
    with contextlib.suppress(OSError):  # a file of another user
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o644:
            os.fchmod(fd, 0o644)
    return fd


@contextlib.contextmanager
def hold(db_path: str) -> Iterator[None]:
    """Hold the lock of this database; raises InUse if another process has it.

    The kernel drops the lock when the process ends in any way, so a leftover file never
    blocks a start. The file is never deleted: two processes could then each lock their own.
    Without a way to lock it goes on, because that must not keep the service from running.
    """
    try:
        import fcntl
    except ImportError:  # Windows
        yield
        return
    path = db_path + ".lock"
    fd = None
    try:
        try:
            fd = _open(path)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InUse(db_path) from None
        except OSError as exc:
            log.warning("cannot lock %s (%s); going on without a lock", path, exc)
        yield
    finally:
        if fd is not None:
            os.close(fd)
