"""Command line: `bluepowmon run --config PATH`, `bluepowmon snapshot --config PATH`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sqlite3
import sys
import time
from dataclasses import fields

import httpx

from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.config import Config, ConfigError, load_config
from bluepowmon.drivers import Driver, DriverError
from bluepowmon.drivers.registry import load_driver
from bluepowmon.drivers.scan import SharedScanner
from bluepowmon.notify import HTTP_TIMEOUT_S
from bluepowmon.service import Service, build_dispatcher
from bluepowmon.store import open_store

# sysexits EX_CONFIG: the unit has RestartPreventExitStatus=78, so a bad
# config stops the service instead of restarting it every 10 s for ever
EXIT_CONFIG = 78

log = logging.getLogger("bluepowmon")


def build_drivers(cfg: Config) -> dict[str, Driver]:
    """A driver for every enabled device, by device name."""
    find = SharedScanner().find  # one scan at a time, shared by all drivers
    drivers: dict[str, Driver] = {}
    for d in cfg.devices:
        if not d.config.enabled:
            continue
        try:
            drivers[d.name] = load_driver(d.kind, d.config.driver).from_config(d.config, find)
        except Exception as exc:  # restarting would not help
            raise ConfigError(
                f"{d.name}: cannot set up driver {d.config.driver}: {exc!r}") from exc
    return drivers


def _print_reading(name: str, reading: object) -> None:
    print(f"[{name}]")
    for f in fields(reading):  # type: ignore[arg-type]
        print(f"{f.name} = {getattr(reading, f.name)!r}")


def _print_rows(title: str, rows: list[tuple[str, str]]) -> None:
    print(f"[{title}]")
    for label, value in rows:
        print(f"{label} = {value}")


async def _snapshot(cfg: Config, full: bool = False) -> int:
    status = 0
    for name, driver in build_drivers(cfg).items():
        try:
            if not await _snapshot_device(name, driver, full):
                status = 1
        finally:
            await driver.close()  # a one-off read must not leave a connection behind
    return status


async def _snapshot_device(name: str, driver: Driver, full: bool) -> bool:
    """Read and print one device; False if any of it failed."""
    try:
        reading = await driver.read()  # type: ignore[attr-defined]
    except DriverError as exc:
        print(f"{name}: read failed: {exc}", file=sys.stderr)
        return False
    _print_reading(name, reading)
    if not full:
        return True
    live = driver.describe_live(reading)
    if live:
        _print_rows(f"{name} live", live)
    try:
        settings = await driver.read_settings()
    except DriverError as exc:
        print(f"{name}: settings read failed: {exc}", file=sys.stderr)
        return False
    _print_rows(f"{name} settings", driver.describe_settings(settings))
    return True


async def _run(cfg: Config) -> int:
    if not cfg.enabled("battery"):
        print("error: every battery.enabled is false; the service needs a battery",
              file=sys.stderr)
        return EXIT_CONFIG
    try:
        store, moved = open_store(cfg.db_path, time.time())
    except (sqlite3.Error, OSError) as exc:
        print(f"error: cannot open database {cfg.db_path}: {exc}", file=sys.stderr)
        return 1
    try:
        drivers = build_drivers(cfg)
        http = httpx.AsyncClient(timeout=HTTP_TIMEOUT_S)
        dispatcher = build_dispatcher(cfg, store, http)
        if moved is not None:
            dispatcher.enqueue([AlertEvent(
                wall=time.time(), key="database_reset", tier=Tier.URGENT, kind="note",
                message=f"Database was unreadable; moved to {moved}, started a fresh one "
                        "(saved state and history lost)",
            )])
        try:
            service = Service(cfg, drivers, store, dispatcher, http=http)
        except ValueError as exc:  # e.g. unknown [alerts] key
            print(f"error: {exc}", file=sys.stderr)
            await http.aclose()
            return EXIT_CONFIG
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):
                pass  # not supported on this platform
        for d in cfg.enabled("battery"):
            log.info("battery %s (%s): mode %s, allow_writes %s",
                     d.name, d.config.driver, d.control.mode, d.control.allow_writes)
        for d in cfg.enabled("charger"):
            log.info("charger %s (%s), charges battery: %s",
                     d.name, d.config.driver, d.battery or "not set")
        try:
            await service.run(stop)
        finally:
            await service.shutdown()
        return 0
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bluepowmon")
    parser.add_argument("command", choices=["run", "snapshot"])
    parser.add_argument("--config", required=True, help="path of config.toml")
    parser.add_argument("--full", action="store_true",
                        help="snapshot: also print every setting, decoded where known")
    args = parser.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    try:
        if args.command == "snapshot":
            return asyncio.run(_snapshot(cfg, args.full))
        return asyncio.run(_run(cfg))
    except ConfigError as exc:  # a driver could not be set up
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
