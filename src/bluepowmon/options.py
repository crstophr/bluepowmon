"""Service options that can be changed while running.

The service cannot write its config file, so a change is kept as an override by
option key and laid over the config. The result passes the same checks as the
file. ``charging`` exists only as an override: it has no key in the file.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace

from bluepowmon.alerts import DEFAULT_THRESHOLDS
from bluepowmon.config import POLL_INTERVAL_MAX_S, Config, validate_config
from bluepowmon.settings import Setting, Value

log = logging.getLogger(__name__)

CHARGING = "charging"
_ALERT = "alert."

_SETTINGS = (
    Setting(key="mode", title="Mode", kind="choice", choices=("storage", "travel")),
    Setting(
        key=CHARGING, title="Charging", kind="choice", choices=("auto", "on", "off"),
        warning="Off stops charging in either mode until it is changed, or until the state of "
                "charge falls to low_soc or 20%, whichever is higher; it then returns to auto. "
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
    Setting(key="poll_interval_s", title="Time between polls", kind="number", unit="s",
            lo=5, hi=POLL_INTERVAL_MAX_S, step=1),
    Setting(key="urgent_repeat_s", title="Time between repeats of an urgent alert",
            kind="number", unit="s", lo=60, step=1),
)
_CONTROL = ("mode", "low_soc", "high_soc", "calibration_days", "calibration_max_hours",
            "shore_power_in_storage")
_SILENCE = frozenset({"battery_silent", "battery_silent_urgent", "charger_silent"})


def _alert_setting(name: str) -> Setting:
    seconds = name.endswith("_s") or name in _SILENCE
    return Setting(key=_ALERT + name, title=f"Alert threshold: {name.replace('_', ' ')}",
                   kind="number", unit="s" if seconds else "")


def option_settings(cfg: Config) -> dict[str, Setting]:
    """Every option by key. None depends on cfg so far."""
    return {s.key: s for s in (*_SETTINGS, *map(_alert_setting, DEFAULT_THRESHOLDS))}


def option_values(cfg: Config, charging: str) -> dict[str, Value]:
    """The value of every option in an effective config."""
    return {
        **{key: getattr(cfg.control, key) for key in _CONTROL},
        CHARGING: charging,
        "poll_interval_s": cfg.poll.interval_s,
        "urgent_repeat_s": cfg.notify.urgent_repeat_s,
        **{_ALERT + name: cfg.alerts.get(name, default)
           for name, default in DEFAULT_THRESHOLDS.items()},
    }


def _parse(settings: Mapping[str, Setting], key: str, value: object) -> Value:
    if key not in settings:
        raise ValueError(f"unknown option: {key}")
    return settings[key].parse(value)


def _check_alert_pairs(
    settings: Mapping[str, Setting], alerts: Mapping[str, float], touched: Mapping[str, Value]
) -> None:
    """Refuse an override that puts a raise value on the wrong side of its clear
    value: the alert would raise and clear over and over. The defaults tell which
    side is right. Pairs set only in the config file are the owner's business."""
    for name, default in DEFAULT_THRESHOLDS.items():
        clear = f"{name}_clear"
        keys = _ALERT + name, _ALERT + clear
        if clear not in DEFAULT_THRESHOLDS or not any(key in touched for key in keys):
            continue
        gap = default - DEFAULT_THRESHOLDS[clear]
        values = [alerts.get(n, DEFAULT_THRESHOLDS[n]) for n in (name, clear)]
        if gap * (values[0] - values[1]) >= 0:
            continue
        untouched = [key for key in keys if key not in touched]
        raise_text, clear_text = (
            f"{key} {settings[key].show(value)}" for key, value in zip(keys, values, strict=True))
        raise ValueError(
            f"{raise_text} must not be {'above' if gap < 0 else 'below'} {clear_text}; "
            f"change {untouched[0] if untouched else 'the other one'} first")


def apply_overrides(base: Config, overrides: Mapping[str, Value]) -> tuple[Config, str]:
    """The effective config and the charging option ("auto" | "on" | "off");
    ValueError names what is wrong."""
    settings = option_settings(base)
    values = {key: _parse(settings, key, value) for key, value in overrides.items()}
    interval = values.get("poll_interval_s", base.poll.interval_s)
    cfg = replace(
        base,
        control=replace(base.control, **{k: values[k] for k in _CONTROL if k in values}),
        # verify_interval_s is not an option, so it gives way to a shorter interval
        poll=replace(base.poll, interval_s=interval,
                     verify_interval_s=min(base.poll.verify_interval_s, interval)),
        notify=replace(base.notify, urgent_repeat_s=values.get(
            "urgent_repeat_s", base.notify.urgent_repeat_s)),
        alerts={**base.alerts, **{key.removeprefix(_ALERT): float(value)
                                  for key, value in values.items() if key.startswith(_ALERT)}},
    )
    validate_config(cfg)
    _check_alert_pairs(settings, cfg.alerts, values)
    return cfg, values.get(CHARGING, "auto")


def valid_overrides(base: Config, saved: object) -> dict[str, Value]:
    """The saved overrides that still hold. The others are dropped with a warning:
    the config file may have changed since, and the service must start."""
    if saved is None:
        return {}
    if not isinstance(saved, dict):
        log.warning("saved options ignored: expected a table, got %s", type(saved).__name__)
        return {}
    settings = option_settings(base)
    left: dict[str, Value] = {}
    for key, value in saved.items():
        try:
            left[key] = _parse(settings, key, value)
        except ValueError as exc:
            log.warning("saved option ignored: %s", exc)
    try:
        apply_overrides(base, left)
        return left
    except ValueError:
        pass  # find out which ones
    # Some values are valid only together (low_soc and high_soc, or both halves of
    # an alert pair, moved past the config's), so refused ones are tried again
    # after a round that kept any.
    kept: dict[str, Value] = {}
    reasons: dict[str, ValueError] = {}
    progress = True
    while progress:
        progress = False
        for key in list(left):
            try:
                apply_overrides(base, {**kept, key: left[key]})
            except ValueError as exc:
                reasons[key] = exc
            else:
                kept[key] = left.pop(key)
                progress = True
    for key in left:
        log.warning("saved option %s ignored: %s", key, reasons[key])
    return kept
