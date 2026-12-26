"""Configuration loading and validation."""

from __future__ import annotations

import math
import tomllib
from dataclasses import MISSING, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, get_type_hints

from bluepowmon.drivers import BatteryDriver, DeviceConfig, Driver
from bluepowmon.drivers.registry import DEFAULT_DRIVER, DriverLoadError, load_driver


class ConfigError(ValueError):
    """Raised for an invalid config file; the message names the offending key."""


@dataclass(frozen=True)
class ControlConfig:
    mode: str = "travel"  # "storage" | "travel"
    low_soc: int = 50
    high_soc: int = 60
    calibration_days: int = 30  # 0 disables
    calibration_max_hours: int = 48  # calibration charge gives up after this; 0 = no limit
    shore_power_in_storage: bool = True
    discharge_guard_a: float = 5.0
    discharge_guard_hold_s: int = 30
    discharge_release_a: float = 1.0
    discharge_release_s: int = 600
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
    host: str = "0.0.0.0"
    port: int = 8765
    token: str = field(default="", repr=False)  # empty = open to anyone who can reach the port
    allowed_hosts: str = ""  # comma separated


@dataclass(frozen=True)
class Config:
    battery: DeviceConfig  # the chosen driver's config_type
    charger: DeviceConfig  # likewise
    control: ControlConfig = field(default_factory=ControlConfig)
    poll: PollConfig = field(default_factory=PollConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    alerts: dict[str, float] = field(default_factory=dict)  # threshold overrides by name
    db_path: str = "/var/lib/bluepowmon/bluepowmon.db"
    keep_days: int = 90  # full-detail readings; older ones become hourly summaries; 0 = keep all
    mcp: McpConfig = field(default_factory=McpConfig)


# The systemd watchdog is pinged once per poll, so the gap between pings can
# reach poll.interval_s plus a worst-case poll (360 s). This bound keeps that
# below WatchdogSec=510 in deploy/bluepowmon.service (tests/test_deploy.py).
POLL_INTERVAL_MAX_S = 110

MCP_TOKEN_MIN = 16

_MODES = {"storage", "travel"}
_TOP_LEVEL = frozenset(f.name for f in fields(Config))


def _check_type(key: str, value: Any, default: Any) -> Any:
    """Check value against the type of its default; return it (floats converted)."""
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


def _device(name: str, raw: Any) -> tuple[DeviceConfig, type[Driver]]:
    """The [battery] or [charger] section, read as its driver declares it."""
    if not isinstance(raw, dict):
        raise ConfigError(f"{name}: expected a table")
    driver = _check_type(f"{name}.driver", raw.get("driver", DEFAULT_DRIVER[name]), "")
    try:
        cls = load_driver(name, driver)
    except DriverLoadError as exc:
        raise ConfigError(f"{name}.driver: {exc}") from exc
    cfg = replace(_section(name, raw, cls.config_type), driver=driver)
    if not cfg.address.strip():
        raise ConfigError(f"{name}.address: must not be empty")
    for f in fields(cfg):
        value = getattr(cfg, f.name)
        if isinstance(value, float):
            _bounded(f"{name}.{f.name}", value)  # no NaN or infinity
    try:
        cfg.validate()
    except ValueError as exc:
        raise ConfigError(f"{name}.{exc}") from exc
    except Exception as exc:
        raise ConfigError(f"{name}: the {driver} driver's check failed: {exc!r}") from exc
    return cfg, cls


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


def _validate(control: ControlConfig, poll: PollConfig, notify: NotifyConfig) -> None:
    for key in ("low_soc", "high_soc"):
        _bounded(f"control.{key}", getattr(control, key), 0, 100)
    if not control.low_soc < control.high_soc:
        raise ConfigError(
            f"control.low_soc ({control.low_soc}) must be below "
            f"control.high_soc ({control.high_soc})"
        )
    _bounded("control.calibration_days", control.calibration_days, 0)
    _bounded("control.calibration_max_hours", control.calibration_max_hours, 0)
    _above_zero("control.discharge_guard_a", control.discharge_guard_a)
    _above_zero("control.discharge_release_a", control.discharge_release_a)
    if not control.discharge_release_a < control.discharge_guard_a:
        raise ConfigError(
            f"control.discharge_release_a ({control.discharge_release_a}) must be below "
            f"control.discharge_guard_a ({control.discharge_guard_a})"
        )
    _bounded("control.temp_max_age_s", control.temp_max_age_s, 1, 300)
    _bounded("control.write_attempts", control.write_attempts, 1, 10)
    for f in fields(control):
        if f.name.endswith("_s") and f.name != "temp_max_age_s":
            _bounded(f"control.{f.name}", getattr(control, f.name), 1)
    if control.write_failed_retry_max_s < control.write_failed_retry_s:
        raise ConfigError(
            f"control.write_failed_retry_max_s ({control.write_failed_retry_max_s}) must not "
            f"be below control.write_failed_retry_s ({control.write_failed_retry_s})"
        )
    # poll.*_s and notify.*_s are listed explicitly: a new key there needs its own rule
    _bounded("poll.interval_s", poll.interval_s, 5, POLL_INTERVAL_MAX_S)
    _bounded("poll.verify_interval_s", poll.verify_interval_s, 1)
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


def validate_config(cfg: Config) -> None:
    """The checks on control, poll, notify and alerts, for a config file and for
    options changed while running; ConfigError names the key."""
    if cfg.control.mode not in _MODES:
        raise ConfigError(
            f"control.mode must be one of {sorted(_MODES)}, got {cfg.control.mode!r}")
    _validate(cfg.control, cfg.poll, cfg.notify)
    for name, value in cfg.alerts.items():
        _bounded(f"alerts.{name}", value)


def _validate_mcp(mcp: McpConfig) -> None:
    if not mcp.host.strip():
        raise ConfigError("mcp.host: must not be empty")
    _bounded("mcp.port", mcp.port, 1, 65535)
    # the message must not repeat the token: it is logged
    if mcp.token and (len(mcp.token) < MCP_TOKEN_MIN
                      or not all("!" <= c <= "~" for c in mcp.token)):
        raise ConfigError(
            f"mcp.token: must be at least {MCP_TOKEN_MIN} printable ASCII characters "
            "without spaces, or empty for no token")


def load_config(path: str | Path) -> Config:
    try:
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc

    for key in raw:
        if key not in _TOP_LEVEL:
            raise ConfigError(f"unknown key {key}")

    for dev in ("battery", "charger"):
        if dev not in raw:
            raise ConfigError(f"missing required section [{dev}] (key {dev}.address)")

    battery, battery_driver = _device("battery", raw["battery"])
    charger, _ = _device("charger", raw["charger"])
    control = _section("control", raw.get("control", {}), ControlConfig)
    poll = _section("poll", raw.get("poll", {}), PollConfig)
    notify = _section("notify", raw.get("notify", {}), NotifyConfig)
    mcp = _section("mcp", raw.get("mcp", {}), McpConfig)
    _validate_mcp(mcp)

    raw_alerts = raw.get("alerts", {})
    if not isinstance(raw_alerts, dict):
        raise ConfigError("alerts: expected a table")
    alerts = {
        name: _check_type(f"alerts.{name}", value, 0.0)
        for name, value in raw_alerts.items()
    }

    db_path = raw.get("db_path", Config.db_path)
    db_path = _check_type("db_path", db_path, "")
    keep_days = _check_type("keep_days", raw.get("keep_days", Config.keep_days), 0)
    _bounded("keep_days", keep_days, 0, 36500)

    assert issubclass(battery_driver, BatteryDriver)
    if control.allow_writes and not battery_driver.controls_charge:
        raise ConfigError(
            f"control.allow_writes: the {battery.driver} battery driver cannot switch charging")

    cfg = Config(
        battery=battery,
        charger=charger,
        control=control,
        poll=poll,
        notify=notify,
        alerts=alerts,
        db_path=db_path,
        keep_days=keep_days,
        mcp=mcp,
    )
    validate_config(cfg)
    return cfg
