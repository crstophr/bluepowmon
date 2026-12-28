"""Configuration loading and validation."""

from __future__ import annotations

import logging
import math
import os
import re
import tomllib
from collections import Counter
from dataclasses import MISSING, dataclass, field, fields, replace
from pathlib import Path, PurePosixPath
from typing import Any, get_type_hints
from urllib.parse import urlsplit

from bluepowmon.drivers import BatteryDriver, DeviceConfig, Driver, normal_address
from bluepowmon.drivers.registry import DEFAULT_DRIVER, DriverLoadError, load_driver

log = logging.getLogger(__name__)


class ConfigError(ValueError):
    """Raised for an invalid config file; the message names the offending key."""


@dataclass(frozen=True)
class ControlConfig:
    mode: str = "travel"  # "storage" | "travel"
    low_soc: int = 50
    high_soc: int = 60
    low_cell_v: float = 3.10  # charge until full if a cell stays below this; 0 disables
    calibration_days: int = 120  # 0 disables
    calibration_max_hours: int = 48  # of time in which it can charge; 0 = no limit
    shore_power_in_storage: bool = True
    discharge_guard_a: float = 5.0
    discharge_guard_hold_s: int = 30
    discharge_release_a: float = 1.0
    discharge_release_s: int = 600
    discharge_guard_linger_s: int = 21600  # the guard stays on this long after the last load
    temp_max_age_s: int = 300
    write_attempts: int = 3
    write_retry_s: int = 15
    write_failed_retry_s: int = 600  # after write_failed, re-send "on" this often
    write_failed_retry_max_s: int = 21600  # the re-send gap doubles up to this cap
    write_undelivered_s: int = 600  # sends not reaching the battery for this long: alert, slow down
    allow_writes: bool = False  # master switch; False = log what would be sent


@dataclass(frozen=True)
class PollConfig:
    interval_s: int = 60
    verify_interval_s: int = 15
    max_parallel: int = 4  # devices talked to at the same time


@dataclass(frozen=True)
class NotifyConfig:
    ntfy_url: str = ""
    ntfy_token: str = ""
    deadman_url: str = ""
    deadman_interval_s: int = 300
    deadman_fail_after_s: int = 3600
    deadman_fail_suffix: str = "/fail"
    urgent_repeat_s: int = 1800


@dataclass(frozen=True)
class McpConfig:
    enabled: bool = True


@dataclass(frozen=True)
class WebConfig:
    enabled: bool = True


@dataclass(frozen=True)
class ServerConfig:
    """The HTTP listener, shared by MCP and the web page."""

    host: str = "0.0.0.0"
    port: int = 8765
    token: str = field(default="", repr=False)  # empty = open to anyone who can reach the port
    allowed_hosts: str = ""  # comma separated


@dataclass(frozen=True)
class BackupConfig:
    """Regular copies of the database (backup.py)."""

    dir: str = ""  # "" = the directory "backups" beside the database
    every_days: int = 7  # 0 = no backups
    keep: int = 2


@dataclass(frozen=True)
class BluetoothConfig:
    """What to do when no device gives a reading any more (recovery.py). All of it acts on
    the Pi, never on a device."""

    recover: bool = True  # False = nothing of this is done
    recovery_command: tuple[str, ...] = ()  # run if switching Bluetooth off and on did not help
    reboot_command: tuple[str, ...] = ()  # and then this; empty = left out


@dataclass(frozen=True)
class Device:
    """One battery or charger, with everything that applies to it worked out."""

    name: str  # unique among all devices
    kind: str  # "battery" | "charger"
    config: DeviceConfig  # the chosen driver's config_type
    control: ControlConfig = field(default_factory=ControlConfig)  # [control] + its own (battery)
    alerts: dict[str, float] = field(default_factory=dict)  # [alerts] + its own
    battery: str = ""  # charger only: name of the battery it charges; "" = not known


@dataclass(frozen=True)
class Config:
    devices: tuple[Device, ...]  # in the order of the file, disabled ones included
    control: ControlConfig = field(default_factory=ControlConfig)  # defaults for all batteries
    poll: PollConfig = field(default_factory=PollConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    alerts: dict[str, float] = field(default_factory=dict)  # threshold overrides by name
    db_path: str = "/var/lib/bluepowmon/bluepowmon.db"
    keep_days: int = 90  # full-detail readings; older ones become hourly summaries; 0 = keep all
    mcp: McpConfig = field(default_factory=McpConfig)
    web: WebConfig = field(default_factory=WebConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    backup: BackupConfig = field(default_factory=BackupConfig)
    bluetooth: BluetoothConfig = field(default_factory=BluetoothConfig)

    def enabled(self, kind: str) -> tuple[Device, ...]:
        return tuple(d for d in self.devices if d.kind == kind and d.config.enabled)


# With temp_max_age_s at most 300 s, a longer interval would leave control
# without a usable temperature after one missed poll or two.
POLL_INTERVAL_MAX_S = 110
MAX_PARALLEL_MAX = 32

KINDS = {"battery": "batteries", "charger": "chargers"}  # kind -> table of named devices
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
_RESERVED_NAMES = frozenset({"service"})

SERVER_TOKEN_MIN = 16
_LOW_SOC_WARN = 10  # a storage band that starts below this leaves little if a charge fails

_MODES = {"storage", "travel"}
# What is in [wifi] belongs to the Wi-Fi service (net/config.py) and is not checked here: a
# wrong key or value there must not stop monitoring. The file as a whole must still be valid
# TOML: a syntax error anywhere, [wifi] included, stops this service too.
_TOP_LEVEL = (frozenset(f.name for f in fields(Config)) - {"devices"}
              | {*KINDS, *KINDS.values(), "wifi"})


def _check_type(key: str, value: Any, default: Any) -> Any:
    """Check value against the type of its default; return it (floats and
    lists converted)."""
    if isinstance(default, tuple):  # a command
        if not isinstance(value, list) or not all(
                isinstance(v, str) and v.strip() and "\0" not in v for v in value):
            raise ConfigError(f"{key}: expected a list of texts, none of them empty, such as "
                              '["systemctl", "restart", "bluetooth"]')
        return tuple(value)
    if isinstance(default, bool):
        ok = isinstance(value, bool)
    elif isinstance(default, int):
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif isinstance(default, float):
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        if ok:
            try:
                value = float(value)
            except OverflowError:
                raise ConfigError(f"{key}: number out of range") from None
    else:
        ok = isinstance(value, str)
    if not ok:
        raise ConfigError(
            f"{key}: expected {type(default).__name__}, got {type(value).__name__}"
        )
    return value


def _section(name: str, raw: Any, cls: type) -> Any:
    """Build cls from a TOML table. Fields without a default are required."""
    if not isinstance(raw, dict):
        raise ConfigError(f"{name}: expected a table")
    specs = {f.name: f for f in fields(cls)}
    for key in raw:
        if key not in specs:
            raise ConfigError(f"unknown key {name}.{key}")
    hints = get_type_hints(cls)
    kwargs = {}
    for key, f in specs.items():
        if key in raw:
            kwargs[key] = _check_type(f"{name}.{key}", raw[key], hints[key]())
        elif f.default is MISSING:
            raise ConfigError(f"missing required key {name}.{key}")
    return cls(**kwargs)


def _driver_config(kind: str, name: str, raw: Any) -> tuple[DeviceConfig, type[Driver]]:
    """The driver's part of a device's table. ``name`` is the table, for messages."""
    driver = _check_type(f"{name}.driver", raw.get("driver", DEFAULT_DRIVER[kind]), "")
    try:
        cls = load_driver(kind, driver)
    except DriverLoadError as exc:
        raise ConfigError(f"{name}.driver: {exc}") from exc
    cfg = replace(_section(name, raw, cls.config_type), driver=driver)
    cfg = replace(cfg, address=cfg.address.strip())
    if not cfg.address:
        raise ConfigError(f"{name}.address: must not be empty")
    for f in fields(cfg):
        value = getattr(cfg, f.name)
        if isinstance(value, float):
            _bounded(f"{name}.{f.name}", value)  # no NaN or infinity
    try:
        cfg.validate()
    except ValueError as exc:
        # nothing uses that of a disabled device, so it can be a placeholder
        if cfg.enabled or not str(exc).startswith("address:"):
            raise ConfigError(f"{name}.{exc}") from exc
    except Exception as exc:
        raise ConfigError(f"{name}: the {driver} driver's check failed: {exc!r}") from exc
    return cfg, cls


def _alerts(name: str, raw: Any) -> dict[str, float]:
    if not isinstance(raw, dict):
        raise ConfigError(f"{name}: expected a table")
    return {key: _check_type(f"{name}.{key}", value, 0.0) for key, value in raw.items()}


def _control(raw: Any, name: str = "control", base: ControlConfig | None = None) -> ControlConfig:
    """A [control] table; keys it leaves out come from ``base``."""
    own = _section(name, raw, ControlConfig)
    return own if base is None else replace(base, **{key: getattr(own, key) for key in raw})


def _tables(raw: dict[str, Any]) -> list[tuple[str, str, str, dict[str, Any]]]:
    """(kind, device name, table name, table) of every device in the file. [battery]
    and [charger] are the devices of those names."""
    found = []
    for kind, plural in KINDS.items():
        if kind in raw:
            found.append((kind, kind, kind, raw[kind]))
        named = raw.get(plural, {})
        if not isinstance(named, dict):
            raise ConfigError(f"{plural}: expected tables such as [{plural}.first]")
        found += [(kind, name, f"{plural}.{name}", table) for name, table in named.items()]
    for _, name, table_name, table in found:
        if not isinstance(table, dict):
            raise ConfigError(f"{table_name}: expected a table")
        if not _NAME.fullmatch(name) or name in _RESERVED_NAMES:
            raise ConfigError(
                f"{table_name}: a device name is 1 to 32 letters, digits, - or _, "
                f"and not {' or '.join(sorted(_RESERVED_NAMES))}")
    for name, count in Counter(name for _, name, _, _ in found).items():
        if count > 1:
            raise ConfigError(f"device name {name!r} is used more than once")
    return found


def _own_alerts(name: str, raw: Any, kind: str) -> dict[str, float]:
    """A device's own thresholds: only ones that its rules use."""
    from bluepowmon.alerts import DEFAULT_THRESHOLDS, is_charger_threshold  # imports us

    alerts = _alerts(name, raw)
    for key in alerts:
        if key not in DEFAULT_THRESHOLDS:
            raise ConfigError(f"{name}.{key}: unknown alert threshold")
        if is_charger_threshold(key) != (kind == "charger"):
            raise ConfigError(f"{name}.{key}: not a {kind} threshold")
    return alerts


def _check_shared_address(table: str, kind: str, cfg: DeviceConfig,
                          others: list[Device]) -> None:
    for other in others:
        if normal_address(other.config.address) != normal_address(cfg.address):
            continue
        if other.kind == kind and other.config.unit == cfg.unit:
            raise ConfigError(f"{table}: the same device as {other.name}")
        if (cfg.enabled and other.config.enabled
                and (cfg.keeps_connection or other.config.keeps_connection)):
            raise ConfigError(f"{table}: shares its address with {other.name}, so neither "
                              "may keep its connection open (hold_open)")


def _devices(raw: dict[str, Any], control: ControlConfig,
             alerts: dict[str, float]) -> tuple[Device, ...]:
    tables = _tables(raw)
    batteries = [name for kind, name, _, table in tables if kind == "battery"]
    if not batteries:
        raise ConfigError("missing required section [battery] or [batteries.<name>] "
                          "(key battery.address)")
    devices: list[Device] = []
    controllable = False
    for kind, name, table_name, table in tables:
        table = dict(table)
        own_alerts = _own_alerts(f"{table_name}.alerts", table.pop("alerts", {}), kind)
        own_control = table.pop("control", {}) if kind == "battery" else {}
        link = ""
        if kind == "charger":
            link = _check_type(f"{table_name}.battery", table.pop("battery", ""), "")
        cfg, driver = _driver_config(kind, table_name, table)
        effective = control
        if kind == "battery":
            effective = _control(own_control, f"{table_name}.control", control)
            assert issubclass(driver, BatteryDriver)
            controllable = controllable or driver.controls_charge
            if not driver.controls_charge:
                if own_control.get("allow_writes"):
                    raise ConfigError(f"{table_name}.control.allow_writes: the {cfg.driver} "
                                      "battery driver cannot switch charging")
                effective = replace(effective, allow_writes=False)
        elif link:
            if link not in batteries:
                raise ConfigError(f"{table_name}.battery: there is no battery {link!r}")
        elif len(batteries) == 1:
            link = batteries[0]
        _check_shared_address(table_name, kind, cfg, devices)
        devices.append(Device(name, kind, cfg, effective, {**alerts, **own_alerts}, link))
    if control.allow_writes and not controllable:
        drivers = ", ".join(sorted({d.config.driver for d in devices if d.kind == "battery"}))
        raise ConfigError(
            f"control.allow_writes: the {drivers} battery driver cannot switch charging")
    return tuple(devices)


def _bounded(key: str, value: float, lo: float | None = None, hi: float | None = None) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ConfigError(f"{key}: must be a finite number, got {value}")
    if lo is not None and value < lo:
        raise ConfigError(f"{key}: must be at least {lo}, got {value}")
    if hi is not None and value > hi:
        raise ConfigError(f"{key}: must be at most {hi}, got {value}")


def _above_zero(key: str, value: float) -> None:
    _bounded(key, value)
    if not value > 0:
        raise ConfigError(f"{key}: must be above 0, got {value}")


def _validate_control(name: str, control: ControlConfig) -> None:
    if control.mode not in _MODES:
        raise ConfigError(f"{name}.mode must be one of {sorted(_MODES)}, got {control.mode!r}")
    for key in ("low_soc", "high_soc"):
        _bounded(f"{name}.{key}", getattr(control, key), 0, 100)
    if not control.low_soc < control.high_soc:
        raise ConfigError(
            f"{name}.low_soc ({control.low_soc}) must be below "
            f"{name}.high_soc ({control.high_soc})"
        )
    if control.low_cell_v != 0:
        _bounded(f"{name}.low_cell_v", control.low_cell_v, 2.5, 3.3)
    _bounded(f"{name}.calibration_days", control.calibration_days, 0)
    _bounded(f"{name}.calibration_max_hours", control.calibration_max_hours, 0)
    _above_zero(f"{name}.discharge_guard_a", control.discharge_guard_a)
    _above_zero(f"{name}.discharge_release_a", control.discharge_release_a)
    if not control.discharge_release_a < control.discharge_guard_a:
        raise ConfigError(
            f"{name}.discharge_release_a ({control.discharge_release_a}) must be below "
            f"{name}.discharge_guard_a ({control.discharge_guard_a})"
        )
    _bounded(f"{name}.temp_max_age_s", control.temp_max_age_s, 1, 300)
    _bounded(f"{name}.write_attempts", control.write_attempts, 1, 10)
    for f in fields(control):
        if f.name.endswith("_s") and f.name != "temp_max_age_s":
            _bounded(f"{name}.{f.name}", getattr(control, f.name), 1)
    if control.write_failed_retry_max_s < control.write_failed_retry_s:
        raise ConfigError(
            f"{name}.write_failed_retry_max_s ({control.write_failed_retry_max_s}) must not "
            f"be below {name}.write_failed_retry_s ({control.write_failed_retry_s})"
        )


def _check_url(key: str, url: str) -> None:
    """Refuse what no request could be sent to. The message must not repeat the URL,
    nor may the exception behind it: both are secrets that would be logged."""
    try:
        parts = urlsplit(url)
        _ = parts.port  # ValueError if it is no number
        # from the text itself, as urlsplit drops tabs and line breaks
        scheme, _, rest = url.partition("://")
        host = re.split("[/?#]", rest, maxsplit=1)[0].rpartition("@")[2]
        ok = (scheme.lower() in ("http", "https") and bool(parts.hostname)
              and not any(c.isspace() for c in host))
    except ValueError:
        ok = False
    if not ok:
        raise ConfigError(f"{key}: must be a URL with http:// or https:// and a host name")


def _is_full_path(path: str) -> bool:
    # On a development PC with Windows, a path for the Pi is accepted too.
    return Path(path).is_absolute() or PurePosixPath(path).is_absolute()


def _check_db_path(path: str) -> None:
    if not _is_full_path(path):
        raise ConfigError(f"db_path: must be a full path to a file, got {path!r}")
    if os.path.isdir(path):  # unlike Path.is_dir, False where we may not look
        raise ConfigError(f"db_path: {path} is a directory, not a file")


def _validate(poll: PollConfig, notify: NotifyConfig) -> None:
    # poll.*_s and notify.*_s are listed explicitly: a new key there needs its own rule
    _bounded("poll.interval_s", poll.interval_s, 5, POLL_INTERVAL_MAX_S)
    _bounded("poll.verify_interval_s", poll.verify_interval_s, 1)
    _bounded("poll.max_parallel", poll.max_parallel, 1, MAX_PARALLEL_MAX)
    if poll.verify_interval_s > poll.interval_s:
        raise ConfigError(
            f"poll.verify_interval_s ({poll.verify_interval_s}) must not exceed "
            f"poll.interval_s ({poll.interval_s})"
        )
    _bounded("notify.deadman_interval_s", notify.deadman_interval_s, 30)
    _bounded("notify.deadman_fail_after_s", notify.deadman_fail_after_s, 1)
    if notify.deadman_fail_after_s < notify.deadman_interval_s:
        # a drop is reported only while it is younger than deadman_fail_after_s:
        # a shorter window could fall between two pings
        raise ConfigError(
            f"notify.deadman_fail_after_s ({notify.deadman_fail_after_s}) must not be "
            f"less than notify.deadman_interval_s ({notify.deadman_interval_s})"
        )
    _bounded("notify.urgent_repeat_s", notify.urgent_repeat_s, 60)
    for key in ("ntfy_url", "deadman_url"):
        if url := getattr(notify, key):
            _check_url(f"notify.{key}", url)
    if "#" in notify.deadman_url:
        raise ConfigError(
            'notify.deadman_url: must have no "#": what follows it would not be sent, nor '
            "would deadman_fail_suffix")
    if "?" in notify.deadman_url and notify.deadman_fail_suffix:
        raise ConfigError(
            "notify.deadman_url: deadman_fail_suffix would be added to the part after the "
            '"?"; set deadman_fail_suffix = "" or use a URL without "?"')


def _validate_alerts(name: str, alerts: dict[str, float]) -> None:
    from bluepowmon.options import _SILENCE  # imports us

    for key, value in alerts.items():
        is_duration = key.endswith("_s") or key in _SILENCE
        _bounded(f"{name}.{key}", value, 0 if is_duration else None)


def _table_name(device: Device) -> str:
    return device.name if device.name == device.kind else f"{KINDS[device.kind]}.{device.name}"


def validate_device(device: Device) -> None:
    """The part of validate_config about one device."""
    table = _table_name(device)
    if device.kind == "battery":  # nothing uses the control of a charger
        _validate_control(f"{table}.control", device.control)
    _validate_alerts(f"{table}.alerts", device.alerts)


def validate_config(cfg: Config) -> None:
    """The checks on values, for a config file and for options changed while
    running; ConfigError names the key."""
    _validate_control("control", cfg.control)
    _validate_alerts("alerts", cfg.alerts)
    for device in cfg.devices:
        validate_device(device)
    _validate(cfg.poll, cfg.notify)
    _validate_server(cfg.server)
    _validate_backup(cfg.backup)


def _validate_backup(backup: BackupConfig) -> None:
    if backup.dir and not _is_full_path(backup.dir):
        raise ConfigError(f"backup.dir: must be a full path or empty, got {backup.dir!r}")
    _bounded("backup.every_days", backup.every_days, 0, 365)
    _bounded("backup.keep", backup.keep, 1, 50)


def _validate_server(server: ServerConfig) -> None:
    if not server.host.strip():
        raise ConfigError("server.host: must not be empty")
    _bounded("server.port", server.port, 1, 65535)
    # the message must not repeat the token: it is logged
    if server.token and (len(server.token) < SERVER_TOKEN_MIN
                         or not all("!" <= c <= "~" for c in server.token)):
        raise ConfigError(
            f"server.token: must be at least {SERVER_TOKEN_MIN} printable ASCII characters "
            "without spaces, or empty for no token")


def _face(name: str, raw: Any, cls: type) -> Any:
    """[mcp] or [web], with its own message for a key that belongs in [server]."""
    if isinstance(raw, dict):
        for key in raw:
            if key in {f.name for f in fields(ServerConfig)}:
                # the value must not be repeated: it may be the token
                raise ConfigError(f"{name}.{key}: moved to the [server] section")
    return _section(name, raw, cls)


def _crossed_pairs(cfg: Config, device: Device) -> list[str]:
    """A warning for each alert of the device whose raise and clear thresholds are
    the wrong way round because of a value in the file."""
    from bluepowmon.alerts import DEFAULT_THRESHOLDS, is_charger_threshold  # both import us
    from bluepowmon.options import ALERT_PAIRS

    driver = load_driver(device.kind, device.config.driver)
    alerts = {**DEFAULT_THRESHOLDS, **driver.alert_defaults, **device.alerts}

    def show(name: str) -> str:
        if name not in device.alerts:
            return f"{name} ({alerts[name]:g}, the default)"
        shared = cfg.alerts.get(name) == device.alerts[name]
        table = "alerts" if shared else f"{_table_name(device)}.alerts"
        return f"{table}.{name} ({alerts[name]:g})"

    found = []
    for pair, above in ALERT_PAIRS.items():
        raise_at, clear_at = (alerts[name] for name in pair)
        if (is_charger_threshold(pair[0]) != (device.kind == "charger")
                or not any(name in device.alerts for name in pair)
                or raise_at == clear_at or (raise_at > clear_at) is above):
            continue
        found.append(f"{show(pair[0])} is {'below' if above else 'above'} {show(pair[1])}: "
                     "the alert can raise and clear over and over")
    return found


def _warn_doubtful(cfg: Config) -> None:
    """Log what is allowed but probably a mistake. A value that several devices
    take from the same place is mentioned once."""
    found: list[str] = []
    for device in cfg.devices:
        found += _crossed_pairs(cfg, device)
        low = device.control.low_soc
        if device.kind == "battery" and low < _LOW_SOC_WARN:
            shared = low == cfg.control.low_soc
            table = "control" if shared else f"{_table_name(device)}.control"
            found.append(f"{table}.low_soc ({low}) is below {_LOW_SOC_WARN}: little is left "
                         "in the battery if a charge fails")
    for message in dict.fromkeys(found):
        log.warning("%s", message)


def load_config(path: str | Path) -> Config:
    try:
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path} is not UTF-8 text") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc

    for key in raw:
        if key not in _TOP_LEVEL:
            raise ConfigError(f"unknown key {key}")

    control = _control(raw.get("control", {}))
    poll = _section("poll", raw.get("poll", {}), PollConfig)
    notify = _section("notify", raw.get("notify", {}), NotifyConfig)
    mcp = _face("mcp", raw.get("mcp", {}), McpConfig)
    web = _face("web", raw.get("web", {}), WebConfig)
    server = _section("server", raw.get("server", {}), ServerConfig)
    backup = _section("backup", raw.get("backup", {}), BackupConfig)
    bluetooth = _section("bluetooth", raw.get("bluetooth", {}), BluetoothConfig)
    alerts = _alerts("alerts", raw.get("alerts", {}))
    devices = _devices(raw, control, alerts)

    db_path = raw.get("db_path", Config.db_path)
    db_path = _check_type("db_path", db_path, "")
    _check_db_path(db_path)
    keep_days = _check_type("keep_days", raw.get("keep_days", Config.keep_days), 0)
    _bounded("keep_days", keep_days, 0, 36500)

    cfg = Config(
        devices=devices,
        control=control,
        poll=poll,
        notify=notify,
        alerts=alerts,
        db_path=db_path,
        keep_days=keep_days,
        mcp=mcp,
        web=web,
        server=server,
        backup=backup,
        bluetooth=bluetooth,
    )
    validate_config(cfg)
    _warn_doubtful(cfg)  # not in validate_config, which also runs for every changed option
    return cfg
