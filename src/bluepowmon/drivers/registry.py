"""Finds a driver class by the name used in the config file.

Built-in drivers are listed here. Other packages add theirs with an entry point
in the group ``bluepowmon.battery_drivers`` or ``bluepowmon.charger_drivers``.
Only the driver that is asked for is imported.
"""
from __future__ import annotations

from importlib import import_module
from importlib.metadata import entry_points
from inspect import isabstract
from typing import get_type_hints

from bluepowmon.drivers import (
    BatteryDriver,
    ChargerDriver,
    DeviceConfig,
    Driver,
    check_fields,
)

BUILT_IN: dict[str, dict[str, str]] = {
    "battery": {"wattcycle": "bluepowmon.drivers.wattcycle:WattcycleBattery"},
    "charger": {"renogy": "bluepowmon.drivers.renogy:RenogyCharger"},
}
# used when the config names no driver, as files from before drivers existed do
DEFAULT_DRIVER = {"battery": "wattcycle", "charger": "renogy"}

_BASE: dict[str, type[Driver]] = {"battery": BatteryDriver, "charger": ChargerDriver}
# keys of a device's table that are the program's, not the driver's
_CORE_KEYS = ("alerts", "control", "battery")
_CONTROL_METHODS = ("read_cold_limits", "set_charge_mos")
_SETTING_METHODS = ("setting_values", "write_setting")


class DriverLoadError(ValueError):
    """The named driver does not exist, cannot be imported or breaks the contract."""


def available(kind: str) -> list[str]:
    """Names of the installed drivers of this kind ("battery" or "charger")."""
    plugins = {ep.name for ep in entry_points(group=f"bluepowmon.{kind}_drivers")}
    return sorted(plugins | set(BUILT_IN[kind]))


def load_driver(kind: str, name: str) -> type[Driver]:
    """The driver class for this name. A built-in name cannot be replaced."""
    try:
        if name in BUILT_IN[kind]:
            module, _, attr = BUILT_IN[kind][name].partition(":")
            cls = getattr(import_module(module), attr)
        else:
            found = list(entry_points(group=f"bluepowmon.{kind}_drivers", name=name))
            if not found:
                raise DriverLoadError(
                    f"unknown {kind} driver {name!r}; available: {', '.join(available(kind))}")
            if len(found) > 1:
                raise DriverLoadError(f"more than one package provides {kind} driver {name!r}")
            cls = found[0].load()
    except DriverLoadError:
        raise
    except Exception as exc:  # a broken plugin is a config problem, not a crash
        raise DriverLoadError(f"{kind} driver {name!r} cannot be loaded: {exc!r}") from exc
    _check(kind, name, cls)
    return cls


def _check(kind: str, name: str, cls: object) -> None:
    base = _BASE[kind]
    if not (isinstance(cls, type) and issubclass(cls, base)):
        raise DriverLoadError(f"{kind} driver {name!r} is not a {base.__name__}")
    if isabstract(cls):
        missing = ", ".join(sorted(cls.__abstractmethods__))
        raise DriverLoadError(f"{kind} driver {name!r} does not provide {missing}")
    if not issubclass(cls.config_type, DeviceConfig):
        raise DriverLoadError(f"{kind} driver {name!r}: config_type is not a DeviceConfig")
    try:
        hints = get_type_hints(cls.config_type)
    except Exception as exc:
        raise DriverLoadError(f"{kind} driver {name!r}: bad config_type: {exc!r}") from exc
    for key, hint in hints.items():
        if key in _CORE_KEYS:
            raise DriverLoadError(f"{kind} driver {name!r}: config key {key} is reserved")
        if hint not in (str, int, float, bool):
            raise DriverLoadError(
                f"{kind} driver {name!r}: config key {key} must be str, int, float or bool")
    if issubclass(cls, BatteryDriver) and cls.controls_charge:
        for method in _CONTROL_METHODS:
            if getattr(cls, method) is getattr(BatteryDriver, method):
                raise DriverLoadError(
                    f"{kind} driver {name!r} says it controls charging but does not "
                    f"provide {method}")
    try:
        check_fields(cls.fields)
    except (TypeError, ValueError) as exc:  # TypeError: fields is not a sequence
        raise DriverLoadError(f"{kind} driver {name!r}: bad field: {exc}") from exc
    if cls.settings:
        # here, because options needs config, which needs this module
        from bluepowmon.options import ALERT_PREFIX, RESERVED_KEYS

        for method in _SETTING_METHODS:
            if getattr(cls, method) is getattr(Driver, method):
                raise DriverLoadError(
                    f"{kind} driver {name!r} declares settings but does not provide {method}")
        keys = [setting.key for setting in cls.settings]
        for key in keys:
            if key in RESERVED_KEYS or key.startswith(ALERT_PREFIX):
                raise DriverLoadError(f"{kind} driver {name!r}: setting key {key} is reserved")
            if keys.count(key) > 1:
                raise DriverLoadError(
                    f"{kind} driver {name!r}: setting key {key} is declared twice")
