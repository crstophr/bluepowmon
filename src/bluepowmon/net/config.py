"""The [wifi] section of the config file, and the options changed while running.

The Wi-Fi service reads only its own section, and a fault never stops it: it runs
on the defaults with changes off and says what is wrong. ``bluepowmon.config`` is
not used, because it refuses a file with a fault anywhere in it.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import tomllib
import unicodedata
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path

log = logging.getLogger(__name__)

MODES = ("auto", "hotspot", "off")
SSID_MAX_BYTES = 32


@dataclass(frozen=True)
class WifiConfig:
    allow_changes: bool = True
    interface: str = ""  # "" = the first Wi-Fi device
    mode: str = "auto"
    hotspot_name: str = ""  # "" = the hostname
    hotspot_after_s: int = 90
    check_every_s: int = 120
    switch_with_clients_min: int = 30  # 0 = never
    keep_within_s: int = 300


def as_ssid(hostname: str) -> str:
    """The hostname as the name of a network; it can be longer than one may be."""
    return hostname.encode()[:SSID_MAX_BYTES].decode(errors="ignore")


def has_control(name: str) -> bool:
    """Not isprintable(): real names have no-break spaces, and joiners inside emoji."""
    return any(unicodedata.category(char) == "Cc" for char in name)


FILE_ONLY = frozenset({"allow_changes", "interface"})

_DEFAULTS = asdict(WifiConfig())
RANGES = {
    "hotspot_after_s": (30, 3600),
    "check_every_s": (30, 3600),
    "switch_with_clients_min": (0, 1440),
    "keep_within_s": (60, 3600),
}


def _check(key: str, value: object) -> object:
    """Return value if it will do for key; ValueError says why not."""
    if key not in _DEFAULTS:
        raise ValueError(f"unknown key wifi.{key}")
    kind = type(_DEFAULTS[key])
    if type(value) is not kind:  # exact: a bool is not a number
        raise ValueError(f"wifi.{key}: expected {kind.__name__}, got {type(value).__name__}")
    if key in RANGES:
        lo, hi = RANGES[key]
        if not lo <= value <= hi:
            raise ValueError(f"wifi.{key}: must be {lo} to {hi}, got {value}")
    elif key == "mode" and value not in MODES:
        raise ValueError(f"wifi.mode: must be one of {', '.join(MODES)}, got {value!r}")
    elif key == "hotspot_name":
        # surrogatepass: JSON can carry a lone surrogate, which is not UTF-8
        data = value.encode("utf-8", "surrogatepass")
        if len(data) > SSID_MAX_BYTES or data.decode("utf-8", "replace") != value:
            raise ValueError(
                f"wifi.hotspot_name: must be at most {SSID_MAX_BYTES} bytes of UTF-8")
        if has_control(value):  # the hotspot could never start with it
            raise ValueError("wifi.hotspot_name: must not have control characters")
    return value


def check_option(key: str, value: object) -> object:
    """Check a change made while running; return the value."""
    if key in FILE_ONLY:
        raise ValueError(f"wifi.{key}: can only be set in the config file")
    return _check(key, value)


def load_wifi_config(path: str | Path) -> tuple[WifiConfig, str]:
    """The [wifi] section and "", or the defaults with changes off and what is wrong."""
    try:
        with open(path, "rb") as fh:
            raw = tomllib.load(fh).get("wifi", {})
        if not isinstance(raw, dict):
            raise ValueError("wifi: expected a table")
        return WifiConfig(**{key: _check(key, value) for key, value in raw.items()}), ""
    except OSError as exc:
        problem = f"cannot read {path}: {exc.strerror or exc}"
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        problem = f"invalid TOML in {path}: {exc}"
    except ValueError as exc:
        problem = str(exc)
    except Exception as exc:  # such as RecursionError: this service must start
        problem = f"cannot read {path}: {exc!r}"
    return WifiConfig(allow_changes=False), problem


def write_json(path: Path, values: object) -> None:
    """Replace the file in one step, so that it is never half written."""
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(values, fh)
            fh.flush()
            os.fsync(fh.fileno())  # the camper's power can go at any time
        os.replace(temp, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(temp)
        raise


class Overrides:
    """The options changed while running, kept in a JSON file and laid over the config."""

    def __init__(self, path: Path):
        self._path = path
        self._values = self._read()

    def _read(self) -> dict[str, object]:
        try:
            values = json.loads(self._path.read_bytes())
            if not isinstance(values, dict):
                raise ValueError("expected an object")
        except FileNotFoundError:
            return {}
        except Exception as exc:  # a damaged file must not stop the service
            log.warning("saved Wi-Fi options ignored: %s: %s", self._path, exc)
            return {}
        kept = {}
        for key, value in values.items():
            try:
                kept[key] = check_option(key, value)
            except ValueError as exc:  # the rules may have changed with an upgrade
                log.warning("saved Wi-Fi option ignored: %s", exc)
        return kept

    def apply(self, cfg: WifiConfig) -> WifiConfig:
        return replace(cfg, **self._values)

    def holds(self, key: str, value: object) -> bool:
        """Whether that is saved already. ValueError if the value will not do."""
        return check_option(key, value) == self._values.get(key)

    def set(self, key: str, value: object) -> None:
        if self.holds(key, value):
            return  # each write wears the card
        values = {**self._values, key: value}
        write_json(self._path, values)
        self._values = values
