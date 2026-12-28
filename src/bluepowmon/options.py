"""Service options that can be changed while running.

The service cannot write its config file, so a change is kept as an override by
target ("service" or a device name) and option key, and laid over the config. The
functions here deal with one target at a time. The result passes the same checks as
the file. ``charging`` exists only as an override: it has no key in the file.

``controllable`` says whether the battery's driver can switch charging
(controls_charge); without it there are no control options. ``alert_defaults`` are
the driver's, which apply where the config file sets nothing.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType

from bluepowmon.alerts import DEFAULT_THRESHOLDS, is_charger_threshold
from bluepowmon.config import (
    KINDS,
    POLL_INTERVAL_MAX_S,
    Config,
    Device,
    validate_config,
    validate_device,
)
from bluepowmon.settings import Setting, Value

log = logging.getLogger(__name__)

CHARGING = "charging"
ALERT_PREFIX = "alert."
_NO_DEFAULTS: Mapping[str, float] = MappingProxyType({})

_CONTROL_SETTINGS = (
    Setting(key="mode", title="Mode", kind="choice", choices=("storage", "travel")),
    Setting(
        key=CHARGING, title="Charging", kind="choice", choices=("auto", "on", "off"),
        warning="Off stops charging in either mode until it is changed, or until the state of "
                "charge falls to low_soc or 20%, whichever is higher, or a cell is low; it "
                "then returns to auto. "
                "Stopping the service switches charging back on if the battery is warm enough. "
                "On charges in storage mode as in travel mode"),
    Setting(key="low_soc", title="Storage mode: charge at or below", kind="number", unit="%",
            lo=0, hi=100, step=1),
    Setting(key="high_soc", title="Storage mode: stop charging at or above", kind="number",
            unit="%", lo=0, hi=100, step=1),
    Setting(key="calibration_days", title="Days between calibration charges (0 = never)",
            kind="number", unit="days", lo=0, step=1),
    Setting(key="calibration_max_hours",
            title="Longest time for a calibration charge (0 = no limit)",
            kind="number", unit="h", lo=0, step=1),
    Setting(key="shore_power_in_storage", title="Shore power available in storage mode",
            kind="switch"),
)
_SERVICE_SETTINGS = (
    Setting(key="poll_interval_s", title="Time between polls", kind="number", unit="s",
            lo=5, hi=POLL_INTERVAL_MAX_S, step=1),
    Setting(key="urgent_repeat_s", title="Time between repeats of an urgent alert",
            kind="number", unit="s", lo=60, hi=86400, step=1),  # longer: in effect off
)
# For alert thresholds as overrides. Beyond these an alert would in effect be off.
_ALERT_TIME_MAX_S = 7 * 86400
_ALERT_LIMIT = 1000
# The temperatures among them, and what is in degrees but no temperature: a client may
# show 45 C as 113 F, but a difference of 4 C is not 39 F.
_CLEARED_TEMPS = ("cell_temp_high", "mos_temp_high", "cell_temp_low", "temp_high",
                  "mos_warm_charge_off", "charger_hot")
_ALERT_UNITS = {
    "protection_cold_warm_c": "C",
    **dict.fromkeys((*_CLEARED_TEMPS, *(f"{name}_clear" for name in _CLEARED_TEMPS)), "C"),
    **dict.fromkeys(("temp_rising", "temp_rising_clear"), "C/min"),
    **dict.fromkeys(("balancing_temp_gap", "balancing_temp_gap_clear"), "C difference"),
}
_CONTROL = tuple(s.key for s in _CONTROL_SETTINGS if s.key != CHARGING)
# Times without a name in _s. At 0 the alert would always be on.
_SILENCE = frozenset({"battery_silent", "battery_silent_urgent", "charger_silent",
                      "limits_unread", "limits_unread_urgent"})
# (raise value, clear value) -> whether the raise value is the upper one, as in
# alerts.RULES. Equal is fine. Stated, because the defaults of some are equal.
_RAISE_BELOW = ("soc_urgent", "cell_low", "cell_temp_low", "soc_low", "no_charge_current",
                "capacity_drop")
_RAISE_ABOVE = ("cell_high", "cell_temp_high", "mos_temp_high", "cell_spread", "temp_high",
                "temp_rising", "soc_falling", "mos_warm_charge_off", "above_band",
                "charger_hot", "voltage_mismatch", "balancing_temp_gap")
ALERT_PAIRS = {
    **{(name, f"{name}_clear"): False for name in _RAISE_BELOW},
    **{(name, f"{name}_clear"): True for name in _RAISE_ABOVE},
    ("cell_high_sustained", "cell_high_clear"): True,  # cell_high has a second raise value
}


# Still accepted in the config file and among the saved options, but no longer used.
_UNUSED = frozenset({"cold_blocked_long_hold_s"})


def _alert_setting(name: str) -> Setting:
    # Limits for overrides only: a config file with other values still loads.
    is_time = name in _SILENCE or name.endswith("_s")
    return Setting(key=ALERT_PREFIX + name, title=f"Alert threshold: {name.replace('_', ' ')}",
                   kind="number", unit="s" if is_time else _ALERT_UNITS.get(name, ""),
                   lo=(1 if name in _SILENCE else 0) if is_time else -_ALERT_LIMIT,
                   hi=_ALERT_TIME_MAX_S if is_time else _ALERT_LIMIT)


_ALERT_SETTINGS = {
    kind: tuple(_alert_setting(name) for name in DEFAULT_THRESHOLDS
                if name not in _UNUSED and is_charger_threshold(name) == (kind == "charger"))
    for kind in KINDS
}
# A device's options and its own settings share the target name, so no driver may
# declare a setting with one of these keys (drivers/registry.py).
RESERVED_KEYS = frozenset(s.key for s in (
    *_SERVICE_SETTINGS, *_CONTROL_SETTINGS, *_ALERT_SETTINGS["battery"],
    *_ALERT_SETTINGS["charger"]))


def service_settings() -> tuple[Setting, ...]:
    """The options that belong to no device."""
    return _SERVICE_SETTINGS


def device_settings(device: Device, controllable: bool) -> tuple[Setting, ...]:
    """The options of a device: its alert thresholds and, for a battery whose
    charging can be switched, those of charge control."""
    control = _CONTROL_SETTINGS if controllable and device.kind == "battery" else ()
    return control + _ALERT_SETTINGS[device.kind]


def option_values(
    target: Config | Device, charging: str = "auto", controllable: bool = False, *,
    alert_defaults: Mapping[str, float] = _NO_DEFAULTS,
) -> dict[str, Value]:
    """The present value of every option of a target: the service, given as its
    effective config, or an effective device. Only a device uses the other arguments."""
    if isinstance(target, Config):
        return {"poll_interval_s": target.poll.interval_s,
                "urgent_repeat_s": target.notify.urgent_repeat_s}
    alerts = {**DEFAULT_THRESHOLDS, **alert_defaults, **target.alerts}
    values: dict[str, Value] = {}
    for key in (s.key for s in device_settings(target, controllable)):
        if key == CHARGING:
            values[key] = charging
        elif key in _CONTROL:
            values[key] = getattr(target.control, key)
        else:
            values[key] = alerts[key.removeprefix(ALERT_PREFIX)]
    return values


def _parse(settings: Mapping[str, Setting], key: str, value: object) -> Value:
    if key not in settings:
        raise ValueError(f"unknown option: {key}")
    return settings[key].parse(value)


def _parse_all(
    settings: tuple[Setting, ...], overrides: Mapping[str, Value]
) -> dict[str, Value]:
    by_key = {s.key: s for s in settings}
    return {key: _parse(by_key, key, value) for key, value in overrides.items()}


def _check_alert_pairs(alerts: Mapping[str, float], touched: Mapping[str, Value]) -> None:
    """Refuse an override that puts a raise value on the wrong side of its clear
    value: the alert would raise and clear over and over. Pairs set only in the
    config file are the owner's business."""
    for pair, above in ALERT_PAIRS.items():
        keys = [ALERT_PREFIX + name for name in pair]
        if not any(key in touched for key in keys):
            continue
        values = [alerts[name] for name in pair]
        if values[0] == values[1] or (values[0] > values[1]) is above:
            continue
        untouched = [key for key in keys if key not in touched]
        raise_text, clear_text = (
            f"{key} {_alert_setting(name).show(value)}"
            for key, name, value in zip(keys, pair, values, strict=True))
        raise ValueError(
            f"{raise_text} must not be {'below' if above else 'above'} {clear_text}; "
            f"change {untouched[0] if untouched else 'the other one'} first")


def apply_service(cfg: Config, overrides: Mapping[str, Value]) -> Config:
    """The config with the service's own overrides; ValueError names what is wrong."""
    values = _parse_all(_SERVICE_SETTINGS, overrides)
    interval = values.get("poll_interval_s", cfg.poll.interval_s)
    cfg = replace(
        cfg,
        # verify_interval_s is not an option, so it gives way to a shorter interval
        poll=replace(cfg.poll, interval_s=interval,
                     verify_interval_s=min(cfg.poll.verify_interval_s, interval)),
        notify=replace(cfg.notify, urgent_repeat_s=values.get(
            "urgent_repeat_s", cfg.notify.urgent_repeat_s)),
    )
    validate_config(cfg)
    return cfg


def apply_device(
    device: Device, overrides: Mapping[str, Value], controllable: bool, *,
    alert_defaults: Mapping[str, float] = _NO_DEFAULTS,
) -> tuple[Device, str]:
    """The device with its overrides and the charging option ("auto" | "on" |
    "off"); ValueError names what is wrong."""
    values = _parse_all(device_settings(device, controllable), overrides)
    device = replace(
        device,
        control=replace(device.control, **{k: values[k] for k in _CONTROL if k in values}),
        alerts={**device.alerts, **{key.removeprefix(ALERT_PREFIX): float(value)
                                    for key, value in values.items()
                                    if key.startswith(ALERT_PREFIX)}},
    )
    validate_device(device)
    _check_alert_pairs({**DEFAULT_THRESHOLDS, **alert_defaults, **device.alerts}, values)
    return device, values.get(CHARGING, "auto")


def valid_overrides(
    target: Config | Device, saved: object, controllable: bool = False, *,
    alert_defaults: Mapping[str, float] = _NO_DEFAULTS,
) -> dict[str, Value]:
    """The saved overrides of one target that still hold on its config: the whole
    one for the service, else the device. The others are dropped with a warning:
    the config file may have changed since, and the service must start."""
    if isinstance(target, Config):
        owner, options = "service", service_settings()
    else:
        owner, options = target.name, device_settings(target, controllable)

    def check(overrides: Mapping[str, Value]) -> None:
        if isinstance(target, Config):
            apply_service(target, overrides)
        else:
            apply_device(target, overrides, controllable, alert_defaults=alert_defaults)

    if saved is None:
        return {}
    if not isinstance(saved, dict):
        log.warning("%s: saved options ignored: expected a table, got %s",
                    owner, type(saved).__name__)
        return {}
    settings = {s.key: s for s in options}
    left: dict[str, Value] = {}
    for key, value in saved.items():
        if key in {ALERT_PREFIX + name for name in _UNUSED}:
            continue
        try:
            left[key] = _parse(settings, key, value)
        except ValueError as exc:
            log.warning("%s: saved option ignored: %s", owner, exc)
    try:
        check(left)
        return left
    except ValueError:
        pass  # find out which ones
    # Some values are valid only together (low_soc and high_soc, or both halves of
    # an alert pair, moved past the config's), so refused ones are tried again
    # after a round that kept any, and the halves of a pair also as one: the config
    # file itself may cross it.
    groups = [(key,) for key in left]
    groups += [tuple(ALERT_PREFIX + name for name in pair) for pair in ALERT_PAIRS]
    kept: dict[str, Value] = {}
    reasons: dict[str, ValueError] = {}
    progress = True
    while progress:
        progress = False
        for group in groups:
            if not all(key in left for key in group):
                continue
            try:
                check({**kept, **{key: left[key] for key in group}})
            except ValueError as exc:
                reasons.update(dict.fromkeys(group, exc))
            else:
                kept.update((key, left.pop(key)) for key in group)
                progress = True
    for key in left:
        log.warning("%s: saved option %s ignored: %s", owner, key, reasons[key])
    return kept
