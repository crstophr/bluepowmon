"""Shares the Bluetooth adapter between any number of devices.

An adapter handles a few connections at a time. Every device call happens inside
``slot``: at most ``max_parallel`` devices are being talked to at once and the
rest wait their turn, first come first served. Devices with the same address
(several chargers behind one Bluetooth module) are never talked to together.
``paused`` keeps everyone out, for work on the adapter itself.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from bluepowmon.drivers import normal_address


class Radio:
    def __init__(self, max_parallel: int,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._slots = asyncio.Semaphore(max_parallel)
        self._addresses: dict[str, asyncio.Lock] = {}
        self._sleep = sleep
        self._used = 0
        self._idle, self._open = asyncio.Event(), asyncio.Event()
        self._idle.set()
        self._open.set()

    @asynccontextmanager
    async def slot(self, address: str) -> AsyncIterator[None]:
        # the address first: waiting for a busy module must not use up a slot
        busy = self._addresses.setdefault(normal_address(address), asyncio.Lock())
        async with busy, self._slots:
            while not self._open.is_set():  # it can be closed again before we get to run
                await self._open.wait()
            self._used += 1
            self._idle.clear()
            try:
                yield
            finally:
                self._used -= 1
                if self._used == 0:
                    self._idle.set()

    @asynccontextmanager
    async def paused(self, timeout_s: float) -> AsyncIterator[bool]:
        """Lets nobody in, and waits until no slot is in use. False if that took longer than
        timeout_s: someone is still using the adapter. For one caller at a time."""
        self._open.clear()
        try:
            if not self._idle.is_set():
                waits = [asyncio.ensure_future(self._sleep(timeout_s)),
                         asyncio.ensure_future(self._idle.wait())]
                try:
                    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for w in waits:
                        w.cancel()
                    await asyncio.gather(*waits, return_exceptions=True)
            yield self._idle.is_set()
        finally:
            self._open.set()
