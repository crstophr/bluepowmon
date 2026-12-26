"""Command line: `bluepowmon run --config PATH`, `bluepowmon snapshot --config PATH`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sqlite3
import sys
import time
from dataclasses import fields, replace

import httpx

from bluepowmon.alerts import AlertEvent, Tier
from bluepowmon.config import Config, ConfigError, load_config
from bluepowmon.decode import (
    decode_battery_settings,
    decode_charger_live,
    decode_charger_settings,
)
from bluepowmon.drivers import BatteryDriver, DriverError
from bluepowmon.drivers.renogy import ChargerDriver, RenogyCharger
from bluepowmon.drivers.scan import SharedScanner
from bluepowmon.drivers.wattcycle import WattcycleBattery
from bluepowmon.notify import HTTP_TIMEOUT_S
from bluepowmon.service import Service, build_dispatcher
from bluepowmon.store import open_store

# sysexits EX_CONFIG: the unit has RestartPreventExitStatus=78, so a bad
# config stops the service instead of restarting it every 10 s for ever
EXIT_CONFIG = 78

log = logging.getLogger("bluepowmon")


def build_drivers(cfg: Config) -> tuple[BatteryDriver, ChargerDriver | None]:
    find = SharedScanner().find
    battery = WattcycleBattery(cfg.battery.address, find=find)
    charger = (
        RenogyCharger(cfg.charger.address, device_id=cfg.charger.device_id, find=find,
                      hold_open=cfg.charger.hold_open)
        if cfg.charger.enabled
        else None
    )
    return battery, charger


def _print_reading(name: str, reading: object) -> None:
    print(f"[{name}]")
    for f in fields(reading):  # type: ignore[arg-type]
        print(f"{f.name} = {getattr(reading, f.name)!r}")


def _print_rows(title: str, rows: list[tuple[str, str]]) -> None:
    print(f"[{title}]")
    for label, value in rows:
        print(f"{label} = {value}")


async def _snapshot(cfg: Config, full: bool = False) -> int:
    # a one-off read must not leave a connection behind
    cfg = replace(cfg, charger=replace(cfg.charger, hold_open=False))
    battery, charger = build_drivers(cfg)
    status = 0
    devices: list[tuple[str, object]] = []
    if cfg.battery.enabled:
        devices.append(("battery", battery))
    if charger is not None:
        devices.append(("charger", charger))
    for name, driver in devices:
        try:
            reading = await driver.read()  # type: ignore[attr-defined]
        except DriverError as exc:
            print(f"{name}: read failed: {exc}", file=sys.stderr)
            status = 1
            continue
        _print_reading(name, reading)
        if not full:
            continue
        if name == "charger":
            _print_rows("charger live", decode_charger_live(reading.registers))
        try:
            settings = await driver.read_settings()  # type: ignore[attr-defined]
        except DriverError as exc:
            print(f"{name}: settings read failed: {exc}", file=sys.stderr)
            status = 1
            continue
        decode = decode_battery_settings if name == "battery" else decode_charger_settings
        _print_rows(f"{name} settings", decode(settings))
    return status


async def _run(cfg: Config) -> int:
    if not cfg.battery.enabled:
        print("error: battery.enabled is false; the service needs the battery", file=sys.stderr)
        return EXIT_CONFIG
    try:
        store, moved = open_store(cfg.db_path, time.time())
    except (sqlite3.Error, OSError) as exc:
        print(f"error: cannot open database {cfg.db_path}: {exc}", file=sys.stderr)
        return 1
    http = httpx.AsyncClient(timeout=HTTP_TIMEOUT_S)
    try:
        battery, charger = build_drivers(cfg)
        dispatcher = build_dispatcher(cfg, store, http)
        if moved is not None:
            dispatcher.enqueue([AlertEvent(
                wall=time.time(), key="database_reset", tier=Tier.URGENT, kind="note",
                message=f"Database was unreadable; moved to {moved}, started a fresh one "
                        "(saved state and history lost)",
            )])
        try:
            service = Service(cfg, battery, charger, store, dispatcher, http=http)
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
        log.info("bluepowmon running (mode %s, allow_writes %s)",
                 cfg.control.mode, cfg.control.allow_writes)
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
    if args.command == "snapshot":
        return asyncio.run(_snapshot(cfg, args.full))
    return asyncio.run(_run(cfg))
