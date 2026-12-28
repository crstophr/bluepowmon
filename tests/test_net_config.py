import json
import subprocess
import sys
import tomllib
from dataclasses import asdict
from pathlib import Path

import pytest

from bluepowmon.net.config import (
    FILE_ONLY,
    Overrides,
    WifiConfig,
    check_option,
    load_wifi_config,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"

CHANGEABLE = {
    "mode": "hotspot",
    "hotspot_name": "camper",
    "hotspot_after_s": 60,
    "check_every_s": 300,
    "switch_with_clients_min": 0,
    "keep_within_s": 600,
}


def write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(text, encoding="utf-8")
    return p


def test_defaults_when_there_is_no_section(tmp_path):
    cfg, problem = load_wifi_config(write(tmp_path, "db_path = 'x'\n"))
    assert cfg == WifiConfig() and cfg.allow_changes and problem == ""


def test_the_defaults():
    assert asdict(WifiConfig()) == {
        "allow_changes": True, "interface": "", "mode": "auto", "hotspot_name": "",
        "hotspot_after_s": 90, "check_every_s": 120, "switch_with_clients_min": 30,
        "keep_within_s": 300}


def test_every_key_is_read(tmp_path):
    text = ('[wifi]\nallow_changes = false\ninterface = "wlan1"\n'
            + "".join(f"{key} = {json.dumps(value)}\n" for key, value in CHANGEABLE.items()))
    cfg, problem = load_wifi_config(write(tmp_path, text))
    assert problem == ""
    assert cfg == WifiConfig(allow_changes=False, interface="wlan1", **CHANGEABLE)


@pytest.mark.parametrize("text, about", [
    ("[wifi]\nmode = 'fast'\n", "wifi.mode"),
    ("[wifi]\nnope = 1\n", "wifi.nope"),
    ("[wifi]\ncheck_every_s = 5\n", "wifi.check_every_s"),
    ("[wifi]\ncheck_every_s = 120.0\n", "wifi.check_every_s"),
    ("[wifi]\nswitch_with_clients_min = false\n", "wifi.switch_with_clients_min"),
    ("[wifi]\nallow_changes = 1\n", "wifi.allow_changes"),
    ("[wifi]\ninterface = 0\n", "wifi.interface"),
    ("wifi = 3\n", "wifi"),
    ("[wifi\n", "TOML"),
])
def test_a_fault_gives_defaults_with_changes_off(tmp_path, text, about):
    cfg, problem = load_wifi_config(write(tmp_path, text))
    assert cfg == WifiConfig(allow_changes=False) and about in problem


def test_a_fault_elsewhere_does_not_matter(tmp_path):
    text = "[battery]\nnope = 1\n[wifi]\nmode = 'off'\n"
    cfg, problem = load_wifi_config(write(tmp_path, text))
    assert cfg.mode == "off" and problem == ""


def test_missing_file_is_a_fault_not_an_error(tmp_path):
    cfg, problem = load_wifi_config(tmp_path / "none.toml")
    assert cfg == WifiConfig(allow_changes=False) and "none.toml" in problem


@pytest.mark.parametrize("data", [b"\xff\xfe", b"x = " + b"[" * 100_000])
def test_a_file_that_cannot_be_parsed_is_a_fault_not_an_error(tmp_path, data):
    path = tmp_path / "config.toml"
    path.write_bytes(data)
    cfg, problem = load_wifi_config(path)
    assert cfg == WifiConfig(allow_changes=False) and problem


@pytest.mark.parametrize("key, value", [
    ("mode", "auto"), ("mode", "off"),
    ("hotspot_name", ""), ("hotspot_name", "x" * 32), ("hotspot_name", "\u00e9" * 16),
    ("hotspot_after_s", 30), ("hotspot_after_s", 3600),
    ("check_every_s", 30), ("check_every_s", 3600),
    ("switch_with_clients_min", 0), ("switch_with_clients_min", 1440),
    ("keep_within_s", 60), ("keep_within_s", 3600),
])
def test_check_option_accepts(key, value):
    assert check_option(key, value) == value


@pytest.mark.parametrize("key, value", [
    ("mode", "fast"), ("mode", 1),
    ("hotspot_name", "x" * 33), ("hotspot_name", "\u00e9" * 17), ("hotspot_name", "\ud800"),
    ("hotspot_name", None),
    ("hotspot_after_s", 29), ("hotspot_after_s", 3601), ("hotspot_after_s", "90"),
    ("check_every_s", 29), ("check_every_s", 3601), ("check_every_s", 60.0),
    ("switch_with_clients_min", -1), ("switch_with_clients_min", 1441),
    ("switch_with_clients_min", True),
    ("keep_within_s", 59), ("keep_within_s", 3601),
    ("allow_changes", True), ("interface", "wlan0"), ("nope", 1),
])
def test_check_option_refuses(key, value):
    with pytest.raises(ValueError, match=key):
        check_option(key, value)


def test_overrides_cannot_touch_file_only_keys(tmp_path):
    o = Overrides(tmp_path / "o.json")
    for key in FILE_ONLY:
        with pytest.raises(ValueError):
            o.set(key, True)
    o.set("mode", "hotspot")
    assert Overrides(tmp_path / "o.json").apply(WifiConfig()).mode == "hotspot"


def test_file_only_keys_in_the_saved_file_are_ignored(tmp_path):
    path = tmp_path / "o.json"
    path.write_text('{"allow_changes": true, "interface": "wlan9", "mode": "off"}',
                    encoding="utf-8")
    cfg = Overrides(path).apply(WifiConfig(allow_changes=False))
    assert cfg == WifiConfig(allow_changes=False, mode="off")


def test_saved_values_that_no_longer_pass_are_ignored(tmp_path):
    path = tmp_path / "o.json"
    path.write_text('{"mode": "fast", "check_every_s": 5, "gone": 1, "keep_within_s": 600}',
                    encoding="utf-8")
    assert Overrides(path).apply(WifiConfig()) == WifiConfig(keep_within_s=600)


def test_a_saved_value_that_no_longer_passes_is_warned_about_once(tmp_path, caplog):
    path = tmp_path / "o.json"
    path.write_text('{"mode": "fast"}', encoding="utf-8")
    o = Overrides(path)
    o.apply(WifiConfig())
    o.apply(WifiConfig())
    [record] = caplog.records
    assert "wifi.mode" in record.getMessage()


@pytest.mark.parametrize("data", [b"", b"{", b"[1]", b"3", b"\xff", b"[" * 100_000])
def test_a_damaged_overrides_file_counts_as_empty(tmp_path, data):
    path = tmp_path / "o.json"
    path.write_bytes(data)
    o = Overrides(path)
    assert o.apply(WifiConfig()) == WifiConfig()
    o.set("mode", "off")
    assert Overrides(path).apply(WifiConfig()).mode == "off"


def test_set_keeps_the_other_options_and_leaves_no_temp_file(tmp_path):
    o = Overrides(tmp_path / "o.json")
    for key, value in CHANGEABLE.items():
        o.set(key, value)
    assert Overrides(tmp_path / "o.json").apply(WifiConfig()) == WifiConfig(**CHANGEABLE)
    assert [p.name for p in tmp_path.iterdir()] == ["o.json"]


def test_a_value_that_is_saved_already_is_not_written_again(tmp_path, monkeypatch):
    o = Overrides(tmp_path / "o.json")
    assert not o.holds("mode", "auto")  # the default, but the config file can say another
    o.set("mode", "auto")
    assert o.holds("mode", "auto") and not o.holds("mode", "off")
    monkeypatch.setattr("bluepowmon.net.config.write_json", None)
    o.set("mode", "auto")
    assert Overrides(tmp_path / "o.json").holds("mode", "auto")


def test_a_refused_or_unwritten_value_changes_nothing(tmp_path, monkeypatch):
    path = tmp_path / "o.json"
    o = Overrides(path)
    o.set("mode", "off")
    with pytest.raises(ValueError):
        o.set("mode", "fast")

    def fail(*_args):
        raise OSError("disk full")

    monkeypatch.setattr("os.replace", fail)
    with pytest.raises(OSError):
        o.set("mode", "hotspot")
    assert o.apply(WifiConfig()).mode == "off"
    assert Overrides(path).apply(WifiConfig()).mode == "off"


def test_example_config_shows_the_defaults():
    cfg, problem = load_wifi_config(EXAMPLE)
    assert cfg == WifiConfig() and problem == ""
    raw = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    assert set(raw["wifi"]) == set(asdict(cfg))  # none left out


def test_the_wifi_config_needs_nothing_of_the_main_service():
    code = ("import sys, bluepowmon.net.config\n"
            "bad = ['bleak', 'mcp', 'uvicorn'] + ['bluepowmon.' + m for m in "
            "('config', 'store', 'service', 'web', 'mcp_server')]\n"
            "print([m for m in bad if m in sys.modules])\n")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          check=True)
    assert done.stdout.strip() == "[]"


@pytest.mark.parametrize("name", ["Caf\u00e9\u00a0Net", "\U0001F469\u200d\U0001F33E Farm"])
def test_a_hotspot_name_with_odd_but_real_characters_will_do(name):
    assert check_option("hotspot_name", name) == name


@pytest.mark.parametrize("name", ["a\x00b", "a\nb", "\x1b[0m"])
def test_a_hotspot_name_with_control_characters_is_refused(name):
    with pytest.raises(ValueError, match="hotspot_name"):
        check_option("hotspot_name", name)
