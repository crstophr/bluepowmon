"""Configuration loading and validation."""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    """Raised for an invalid config file; the message names the offending key."""


@dataclass(frozen=True)
class DeviceConfig:
    address: str
    enabled: bool = True


@dataclass(frozen=True)
class ChargerConfig:
    address: str
    enabled: bool = True
    device_id: int = 96  # Modbus device id (0x60)
    hold_open: bool = False  # keep one connection open instead of one per poll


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
class Config:
    battery: DeviceConfig
    charger: ChargerConfig
    control: ControlConfig = field(default_factory=ControlConfig)
    poll: PollConfig = field(default_factory=PollConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    alerts: dict[str, float] = field(default_factory=dict)  # threshold overrides by name
    db_path: str = "/var/lib/bluepowmon/bluepowmon.db"
    keep_days: int = 90  # full-detail readings; older ones become hourly summaries; 0 = keep all


# The systemd watchdog is pinged once per poll, so the gap between pings can
# reach poll.interval_s plus a worst-case poll (360 s). This bound keeps that
# below WatchdogSec=510 in deploy/bluepowmon.service (tests/test_deploy.py).
POLL_INTERVAL_MAX_S = 110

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


def _section(name: str, raw: Any, cls: type, required: tuple[str, ...] = ()) -> Any:
    if not isinstance(raw, dict):
        raise ConfigError(f"{name}: expected a table")
    specs = {f.name: f for f in fields(cls)}
    for key in raw:
        if key not in specs:
            raise ConfigError(f"unknown key {name}.{key}")
    for key in required:
        if key not in raw:
            raise ConfigError(f"missing required key {name}.{key}")
    defaults = cls.__dataclass_fields__
    kwargs = {}
    for key, value in raw.items():
        f = defaults[key]
        sample = "" if key in required else f.default
        kwargs[key] = _check_type(f"{name}.{key}", value, sample)
    return cls(**kwargs)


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


def _validate(battery: DeviceConfig, charger: ChargerConfig, control: ControlConfig,
              poll: PollConfig, notify: NotifyConfig) -> None:
    for name, dev in (("battery", battery), ("charger", charger)):
        if not dev.address.strip():
            raise ConfigError(f"{name}.address: must not be empty")
    _bounded("charger.device_id", charger.device_id, 1, 255)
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

    battery = _section("battery", raw["battery"], DeviceConfig, required=("address",))
    charger = _section("charger", raw["charger"], ChargerConfig, required=("address",))
    control = _section("control", raw.get("control", {}), ControlConfig)
    poll = _section("poll", raw.get("poll", {}), PollConfig)
    notify = _section("notify", raw.get("notify", {}), NotifyConfig)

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

    if control.mode not in _MODES:
        raise ConfigError(f"control.mode must be one of {sorted(_MODES)}, got {control.mode!r}")
    _validate(battery, charger, control, poll, notify)
    for name, value in alerts.items():
        _bounded(f"alerts.{name}", value)

    return Config(
        battery=battery,
        charger=charger,
        control=control,
        poll=poll,
        notify=notify,
        alerts=alerts,
        db_path=db_path,
        keep_days=keep_days,
    )
