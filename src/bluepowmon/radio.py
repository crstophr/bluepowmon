"""Shares the Bluetooth adapter between any number of devices.

An adapter handles a few connections at a time. Every device call happens inside
``slot``: at most ``max_parallel`` devices are being talked to at once and the
rest wait their turn, first come first served. Devices with the same address
(several chargers behind one Bluetooth module) are never talked to together.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class Radio:
    def __init__(self, max_parallel: int) -> None:
        self._slots = asyncio.Semaphore(max_parallel)
        self._addresses: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def slot(self, address: str) -> AsyncIterator[None]:
        # the address first: waiting for a busy module must not use up a slot
        async with self._addresses.setdefault(address.upper(), asyncio.Lock()), self._slots:
            yield
