"""Command line: `bluepowmon run --config PATH`, `bluepowmon check --config PATH`,
`bluepowmon snapshot --config PATH`, `bluepowmon restore --config PATH`, `bluepowmon demo`,
`bluepowmon net ...`.

The installed command starts in ``bluepowmon.entry``, which keeps ``net`` away from here."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import logging
import signal
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any

import httpx

from bluepowmon import adapter, backup, demo, lockfile
from bluepowmon.config import Config, ConfigError, load_config
from bluepowmon.control_api import PROPOSAL_S, ControlApi
from bluepowmon.drivers import Driver, DriverError
from bluepowmon.drivers.registry import load_driver
from bluepowmon.drivers.scan import SharedScanner
from bluepowmon.keeper import (
    Keeper,
    backup_folder,
    date_of,
    fill_restored,
    mode_text,
    modes_of,
    saved_options,
)
from bluepowmon.listener import serve, unless_stopped
from bluepowmon.monitor import cold_unknown, replaced_state
from bluepowmon.notify import HTTP_TIMEOUT_S
from bluepowmon.safety import OPTIONS_KEY, Kept, Sidecar, take_over
from bluepowmon.service import Service, build_dispatcher, still_alive
from bluepowmon.store import (
    MISSING,
    ConversionBrokenOff,
    ConversionFailed,
    DatabaseDamaged,
    Store,
    is_corrupt,
    open_store,
)

# sysexits EX_CONFIG: the unit has RestartPreventExitStatus=78, so a bad
# config stops the service instead of restarting it every 10 s for ever
EXIT_CONFIG = 78
# sysexits EX_TEMPFAIL: the unit tries again until the other process has ended
EXIT_IN_USE = 75
DATABASE_RETRY_S = 5.0  # a database that cannot be opened at the start is tried once more
NETWORK_END_S = 9.0  # for the listener to end by itself after everything else has ended...
NETWORK_CANCEL_S = 1.0  # ...and then for its cancellation

log = logging.getLogger("bluepowmon")


def build_drivers(cfg: Config, scanner: SharedScanner | None = None) -> dict[str, Driver]:
    """A driver for every enabled device, by device name."""
    find = (scanner or SharedScanner()).find  # one scan at a time, shared by all drivers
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


def _load_mcp() -> Callable[[ControlApi], Any]:
    from bluepowmon.mcp_server import build_app, import_libraries

    import_libraries()
    return build_app


def _load_web() -> Callable[[ControlApi], Any]:
    from bluepowmon.web import build_app

    return build_app


async def _build_app(name: str, load: Callable[[], Callable[[ControlApi], Any]],
                     api: ControlApi, stop: asyncio.Event) -> Any | None:
    """The app of MCP or the web page; None if that is broken, or ``stop`` is set."""
    try:
        build = await unless_stopped(load, stop)  # can take a Pi many seconds
    except Exception as exc:
        log.error("%s is off: its libraries cannot be loaded: %r", name, exc)
        return None
    if build is None:
        return None
    try:
        return build(api)  # not in the thread: the service belongs to the event loop
    except (asyncio.CancelledError, KeyboardInterrupt, GeneratorExit):
        raise
    except BaseException:  # a crash in Rust code is no Exception
        log.exception("%s is off: it could not be set up", name)
        return None


def _start_network(cfg: Config, service: Service, store: Store,
                   stop: asyncio.Event, proposal_s: float = PROPOSAL_S,
                   wifi: Any = None) -> asyncio.Task[None] | None:
    """MCP and the web page beside the service until ``stop`` is set.

    Never raises: a fault in one costs only that one, a fault in what they share
    only the two of them. ``wifi`` is what the page asks about Wi-Fi, instead of
    the Wi-Fi service.
    """
    faces = []
    if cfg.mcp.enabled:
        faces.append(("/mcp", "MCP", _load_mcp))
    if cfg.web.enabled:
        def load_web() -> Callable[[ControlApi], Any]:
            build = _load_web()
            return build if wifi is None else functools.partial(build, wifi=wifi)

        faces.append(("/", "The web page", load_web))
    if not faces:
        return None
    try:
        api = ControlApi(service, store, cfg.db_path, proposal_s=proposal_s)
    except Exception:
        log.exception("The network interface is off: it could not be set up")
        return None
    if not cfg.server.token:
        log.warning("The network interface is open: anyone who can reach port %d can read this "
                    "system and change it. Set server.token to require a token", cfg.server.port)

    async def run() -> None:
        try:
            apps = {prefix: app for prefix, name, load in faces
                    if (app := await _build_app(name, load, api, stop)) is not None}
            if apps:
                await serve(cfg.server, apps, stop)
        except Exception:
            log.exception("The network interface is off: it failed")

    return asyncio.create_task(run(), name="network")


async def _end_network(task: asyncio.Task[None] | None) -> None:
    """Wait for the listener, whose apps must not use the database after this.
    ``stop`` has been set."""
    if task is None:
        return
    try:
        await asyncio.wait({task}, timeout=NETWORK_END_S)
    finally:
        if not task.done():
            log.warning("The network interface did not end in time; stopping without it")
            task.cancel()
            await asyncio.wait({task}, timeout=NETWORK_CANCEL_S)


async def _run_service(cfg: Config, service: Service, store: Store,
                       proposal_s: float = PROPOSAL_S, keeper: Keeper | None = None,
                       wifi: Any = None) -> None:
    """The service with its network interface and keeper, until a signal ends it."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass  # not supported on this platform
    # no await between this and the try, so that shutdown() follows in any case
    network = _start_network(cfg, service, store, stop, proposal_s, wifi)
    keeping = None if keeper is None else asyncio.create_task(keeper.run(stop), name="keeper")
    try:
        await service.run(stop)
    finally:
        stop.set()  # if run() failed, it may not be
        try:
            await service.shutdown()  # waits only for the device work of clients
        finally:
            if keeping is not None:
                keeping.cancel()  # it may be waiting for an alert to be sent
                await asyncio.gather(keeping, return_exceptions=True)
            await _end_network(network)
            if keeper is not None:
                await keeper.last_try()  # nothing else uses the store any more


def warn_insecure(cfg: Config) -> None:
    """Warn about notification URLs that are sent in the clear, without showing them."""
    for key in ("ntfy_url", "deadman_url"):
        url = getattr(cfg.notify, key)
        if url and not url.lower().startswith("https://"):
            log.warning("notify.%s does not start with https://: others on the way can read "
                        "the address and what is sent to it", key)


@dataclass(frozen=True)
class _Opened:
    """fault: why the store is one in memory. rescued: what could be saved of a damaged file.
    carried: what an earlier run kept beside the database, which could not take it; its options
    are in the store too. unread: there was such a file, but it could not be read."""

    store: Store
    fault: Exception | None = None
    rescued: backup.Salvaged | None = None
    carried: Kept | None = None
    unread: bool = False


async def _open_database(cfg: Config) -> _Opened:
    """The batteries must be looked after also without a database. If the last run left a file
    beside it, the cold state is not known, whatever the database says."""
    path = cfg.db_path
    sidecar = Sidecar(path)
    kept = sidecar.read()
    unread = kept is not None and kept.id is None

    def unknown(saved: Iterable[str]) -> dict[str, str | None]:
        return replaced_state(cfg.devices, {}, False, saved)  # no limits either

    error: Exception
    for last in (False, True):
        try:
            with still_alive():
                store = open_store(path, new=cold_unknown(cfg.devices),
                                   backups=lambda: backup.any_in(backup_folder(cfg)))
            try:
                if kept is not None:
                    take_over(store, sidecar, kept, unknown)
            except BaseException:
                store.close()
                raise
            return _Opened(store, unread=unread)
        except (sqlite3.Error, OSError) as exc:
            error = exc
        if isinstance(error, DatabaseDamaged) or (
                isinstance(error, sqlite3.DatabaseError) and is_corrupt(error)):
            log.error("the database %s is damaged: %s; going on in memory while it is replaced",
                      path, error)
            found = backup.salvage(path)
            store = Store(":memory:")
            state = replaced_state(cfg.devices, found.state, found.state_complete)
            if kept is not None:
                rows = kept.rows(found.state)
                state |= {**unknown([*found.state, *kept.batteries]), **rows}
                if OPTIONS_KEY not in rows:  # it has none, or they are in the database already
                    kept = replace(kept, options=None, changes={})
                elif kept.options is None and OPTIONS_KEY not in found.state:
                    del rows[OPTIONS_KEY]  # only a part of them: see Service, changed
                found.state |= rows
            store.put(state, found.changes, found.outbox)
            return _Opened(store, error, found, kept, unread)
        log.error("cannot open database %s: %s", path, error)
        if isinstance(error, ConversionFailed | ConversionBrokenOff):
            break  # it would rewrite the whole file once more
        if not last:
            await asyncio.sleep(DATABASE_RETRY_S)
    log.error("going on without the database; it is tried again while the service runs")
    store = Store(":memory:")
    if kept is not None:
        store.put({**unknown(kept.batteries), **kept.rows({})})
    return _Opened(store, error, None, kept, unread)


def _need_battery(cfg: Config) -> None:
    if not cfg.enabled("battery"):
        raise ConfigError("every battery.enabled is false; the service needs a battery")


async def _check(cfg: Config) -> None:
    """Raises ValueError for what `run` would refuse, found by the same code. The database is
    one in memory; nothing is locked, sent or looked for."""
    _need_battery(cfg)
    warn_insecure(cfg)
    store = Store(":memory:")
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as http:  # not used
            Service(cfg, build_drivers(cfg), store, build_dispatcher(cfg, store, http), http=http)
    finally:
        store.close()


async def _run(cfg: Config) -> int:
    _need_battery(cfg)
    warn_insecure(cfg)
    opened = await _open_database(cfg)
    store, fault, rescued = opened.store, opened.fault, opened.rescued
    # the options in the store of which the run before knew no others
    changed = opened.carried.changed if opened.carried is not None and (
        rescued is None or OPTIONS_KEY not in rescued.state) else set()
    database_error = None if fault is None else str(fault)
    if rescued is not None:
        database_error = (f"{MISSING if str(fault) == MISSING else 'it is damaged'} and is being "
                          "replaced")
    try:
        http = httpx.AsyncClient(timeout=HTTP_TIMEOUT_S)
        dispatcher = build_dispatcher(cfg, store, http)
        try:
            scanner = SharedScanner()
            drivers = build_drivers(cfg, scanner)
            service = Service(cfg, drivers, store, dispatcher, http=http,
                              database_error=database_error, being_replaced=rescued is not None,
                              changed=changed, adapter=adapter.system_adapter())
            scanner.on_heard = service.heard
        except Exception as exc:  # a damaged database stays as it is, for the next start
            await http.aclose()
            if not isinstance(exc, ValueError):
                raise
            print(f"error: {exc}", file=sys.stderr)  # e.g. unknown [alerts] key
            return EXIT_CONFIG
        if opened.unread:
            service.kept_options_unread()
        saved = service.option_overrides()
        for d in service.config.enabled("battery"):  # with the saved options, unlike cfg
            source = "saved option" if "mode" in saved.get(d.name, {}) else "config file"
            if service.saved_options_due or service.options_unread_s is not None:
                source += ", the saved mode could not be read"
            elif d.name in service.modes_lost:
                source += ", the saved mode is damaged or gone"
            elif d.name in service.mode_unsure:  # the file beside the database
                source += ", a later change of the mode could not be read"
            log.info("battery %s (%s): mode %s (%s), allow_writes %s", d.name,
                     d.config.driver, d.control.mode, source, d.control.allow_writes)
        for d in cfg.enabled("charger"):
            log.info("charger %s (%s), charges battery: %s",
                     d.name, d.config.driver, d.battery or "not set")
        await _run_service(cfg, service, store, keeper=Keeper(
            service, store, cfg,
            unconverted=database_error if isinstance(fault, ConversionFailed) else None,
            damage=None if rescued is None else str(fault), rescued=rescued,
            conversions=int(isinstance(fault, ConversionBrokenOff)), carried=opened.carried))
        return 0
    finally:
        store.close()


def _tell_choice(cfg: Config, found: list[backup.Found], choice: backup.Choice,
                 stop: Callable[[], bool]) -> None:
    """Why this one, and which others there are."""
    if choice.newer:
        print("It is not the newest: a newer one has less than a tenth of the readings of "
              "another, so it is probably of a new database that was made after that one")
    else:
        print("It is the newest one that is good")
    for f in found:
        text = "cannot be counted" if f.readings is None else f"{f.readings} readings"
        if f.path in choice.damaged:
            text = "damaged"
        elif f in choice.newer:
            try:
                saved = backup.saved_state(f.path, OPTIONS_KEY, stop)
                text += f", {mode_text(cfg.devices, saved)}"
            except (sqlite3.Error, OSError):
                text += ", its mode cannot be read"
        print(f"  {'taken' if f.path == choice.source else 'other'}: {f.path.name}, {text}")
    if len(found) > 1:
        print("To take another one, stop the service and use --from FILE")


def _tell_options(cfg: Config, options: str | None) -> None:
    """Those that the backup has brought back."""
    for name, mode in modes_of(cfg.devices, options).items():
        print(f"The mode of {name} is now {mode}")
    others = [f"{target} {key} = {value}" for target, saved in saved_options(options).items()
              for key, value in saved.items() if key != "mode"]
    if others:
        print(f"The other options that it brings back: {', '.join(others)}")


def _restore(cfg: Config, chosen: str | None) -> int:
    """Put a backup in place of the database. The lock is held, so no service uses it."""
    def never() -> bool:
        return False

    now, folder = time.time(), backup_folder(cfg)
    sidecar = Sidecar(cfg.db_path)
    kept = sidecar.read()
    found: list[backup.Found] = []
    choice: backup.Choice | None = None
    try:
        if chosen is None:
            found = backup.listed(folder, never)
            choice = backup.choose(found, never)
            if choice is None:
                print(f"error: there is no good backup in {folder}; nothing was changed",
                      file=sys.stderr)
                return 1
            source = choice.source
        else:
            source = Path(chosen).absolute()
            if source.exists() and Path(cfg.db_path).exists() and source.samefile(cfg.db_path):
                raise OSError("that is the database itself")
            if (wrong := backup.check_backup(source, never)) is not None:
                raise OSError(f"{source} is damaged: {wrong}")
        options = backup.saved_state(source, OPTIONS_KEY, never)
        aside = backup.restore(
            cfg.db_path, source, never, now=now, label="before-restore",
            fill=lambda store, aside: fill_restored(
                store, source, backup.kept_as(cfg.db_path, aside), now, cfg.devices, kept))
        sidecar.remove()
    except (sqlite3.Error, OSError) as exc:
        print(f"error: the backup was not restored: {exc}", file=sys.stderr)
        return 1
    print(f"The database is now the backup of {date_of(source)}: {source}")
    if choice is not None:
        _tell_choice(cfg, found, choice, never)
    _tell_options(cfg, options)
    if aside.exists():
        print(f"The one from before is kept as {aside}")
    print("Charging is not switched on until each battery has been seen warm enough")
    return 0


async def _demo(cfg: Config, offline: str | None, proposal_s: float, fault: bool) -> None:
    drivers = demo.prepare(cfg.db_path, offline)
    store = Store(cfg.db_path)
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as http:  # has nowhere to send to
            service = Service(cfg, drivers, store, build_dispatcher(cfg, store, http), http=http)
            if fault:
                demo.show_faults(service.alerts)
            log.info("the page is at http://%s:%d/", cfg.server.host, cfg.server.port)
            wifi = demo.DemoWifi(Path(cfg.db_path).parent)
            ticking = asyncio.create_task(wifi.run(asyncio.Event()), name="made-up Wi-Fi")
            try:
                await _run_service(cfg, service, store, proposal_s, wifi=wifi)
            finally:
                ticking.cancel()
                await asyncio.wait({ticking})
    finally:
        store.close()


def _run_demo(port: int, offline: str | None, proposal_s: float,
              read_only: str | None, fault: bool) -> int:
    log.info("demonstration: all devices and readings are made up")
    log.info("writes are allowed: changes reach the made-up devices only")
    demo.remove_leftovers(Path(tempfile.gettempdir()), time.time())
    with _signals_interrupt():
        try:
            # removed last, when no thread uses the database any more
            with demo.folder() as folder:
                cfg = demo.config(str(folder / demo.DB_NAME), port, read_only)
                asyncio.run(_demo(cfg, offline, proposal_s, fault))
        except KeyboardInterrupt:
            pass  # a signal that the event loop does not handle; all has been closed
    return 0


@contextlib.contextmanager
def _signals_interrupt() -> Iterator[None]:
    """What would end the program at once ends it like Ctrl+C, so that it can clean up. While
    the service runs, the event loop handles some of them where it can."""
    before = {}
    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):  # the last on Windows, the second not there
        sig = getattr(signal, name, None)
        # one that is ignored stays so, as with nohup
        if sig is not None and signal.getsignal(sig) not in (signal.SIG_IGN, None):
            before[sig] = signal.signal(sig, signal.default_int_handler)
    try:
        yield
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)


def _whole(lo: int, hi: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        if not text.isascii() or not text.isdigit() or not lo <= int(text) <= hi:
            raise argparse.ArgumentTypeError(f"must be a whole number from {lo} to {hi}")
        return int(text)

    return parse


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="bluepowmon")
    parser.add_argument("--config", help="path of config.toml; not for demo, and of the net "
                                         "commands only for net run")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="the service")
    check = commands.add_parser(
        "check", help="only say whether the service would accept the config; also while it runs")
    snapshot = commands.add_parser("snapshot", help="read every device once and print it")
    restore = commands.add_parser(
        "restore", help="replace the database by the newest good backup; stop the service first")
    for command in (run, check, snapshot, restore):
        # without a default, which would replace one given before the command
        command.add_argument("--config", default=argparse.SUPPRESS, help="path of config.toml")
    snapshot.add_argument("--full", action="store_true",
                          help="also print every setting, decoded where known")
    restore.add_argument("--from", dest="source", metavar="FILE", help="this backup instead")
    # no option for the address: a demonstration is not for the network
    shown = commands.add_parser(
        "demo", help=f"the page on http://{demo.HOST} with made-up devices, without Bluetooth")
    shown.add_argument("--port", type=_whole(1, 65535), default=8765)
    shown.add_argument("--offline", choices=demo.DEVICES,
                       help=f"this device stops answering after {demo.OFFLINE_AFTER_S} s")
    shown.add_argument("--proposal-ttl", type=_whole(1, 86400), default=PROPOSAL_S,
                       metavar="SECONDS", help="how long a proposed change can be applied")
    shown.add_argument("--read-only", choices=demo.BATTERIES,
                       help="changes to this battery's own settings are not allowed")
    shown.add_argument("--fault", action="store_true",
                       help="show two made-up faults of the service itself")
    if "net" in (sys.argv[1:] if argv is None else argv):
        from bluepowmon.net import cli as net_cli  # only when asked for

        net_cli.add_parser(commands)
    else:
        commands.add_parser("net", help="the Wi-Fi service")  # for the help text
    args = parser.parse_args(argv)
    if args.command == "demo" and args.config is not None:
        parser.error("demo has no --config")
    socket_only = args.command == "net" and args.net_command != "run"
    if args.command != "demo" and not socket_only and args.config is None:
        parser.error("the following arguments are required: --config")
    return args


def setup_logging() -> None:
    """Our own lines from INFO on, those of the noisy libraries from WARNING on: httpx logs
    every URL, and the ones used here are secrets; wattcycle_ble logs every session."""
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    for name in ("httpx", "httpcore", "wattcycle_ble"):
        logging.getLogger(name).setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    setup_logging()
    if args.command == "demo":
        return _run_demo(args.port, args.offline, args.proposal_ttl, args.read_only,
                         args.fault)
    if args.command == "net":  # reads only [wifi]: a fault elsewhere must not stop it
        from bluepowmon.net import cli as net_cli

        return net_cli.main(args)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if args.command == "check":
        try:
            asyncio.run(_check(cfg))
        except ValueError as exc:  # also what _run finds only when it makes the service
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_CONFIG
        print(f"The config is good: {args.config}")
        return 0
    try:
        with lockfile.hold(cfg.db_path):
            if args.command == "snapshot":
                return asyncio.run(_snapshot(cfg, args.full))
            if args.command == "restore":
                return _restore(cfg, args.source)
            return asyncio.run(_run(cfg))
    except lockfile.InUse:
        if args.command == "run":
            print(f"error: another bluepowmon is using this database ({cfg.db_path}): a snapshot, "
                  "a restore, or the service if this is not it. This one ends; systemd starts "
                  "the service again until the other has ended", file=sys.stderr)
        else:
            print(f"error: bluepowmon is already running with this database ({cfg.db_path}). "
                  "Stop it first: sudo systemctl stop bluepowmon", file=sys.stderr)
        return EXIT_IN_USE
    except ConfigError as exc:  # no battery, or a driver could not be set up
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
