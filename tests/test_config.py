import tomllib
from dataclasses import fields, replace
from pathlib import Path

import pytest

from bluepowmon import config as config_module
from bluepowmon.config import (
    BackupConfig,
    BluetoothConfig,
    Config,
    ConfigError,
    ControlConfig,
    McpConfig,
    NotifyConfig,
    PollConfig,
    ServerConfig,
    WebConfig,
    load_config,
    validate_config,
)
from bluepowmon.drivers.registry import DEFAULT_DRIVER

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"

BASE = """
[battery]
address = "AA:BB:CC:DD:EE:01"

[charger]
address = "AA:BB:CC:DD:EE:02"
"""


def write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(text, encoding="utf-8")
    return p


def device(cfg, name):
    [found] = [d for d in cfg.devices if d.name == name]
    return found.config


def test_example_config_loads():
    cfg = load_config(EXAMPLE)
    assert cfg.control.low_soc == 50 and cfg.control.high_soc == 60
    assert cfg.control.allow_writes is False
    assert cfg.control.calibration_max_hours == 48
    assert device(cfg, "battery").address == "AA:BB:CC:DD:EE:01"
    assert device(cfg, "charger").address == "AA:BB:CC:DD:EE:02"
    assert cfg.notify.deadman_fail_after_s == 3600
    assert cfg.notify.deadman_fail_suffix == "/fail"
    assert cfg.keep_days == 90


def test_example_config_shows_the_defaults():
    cfg = load_config(EXAMPLE)
    raw = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    for name, cls in (("control", ControlConfig), ("poll", PollConfig),
                      ("notify", NotifyConfig), ("mcp", McpConfig), ("web", WebConfig),
                      ("server", ServerConfig), ("backup", BackupConfig),
                      ("bluetooth", BluetoothConfig)):
        assert getattr(cfg, name) == cls()
        assert set(raw[name]) == {f.name for f in fields(cls)}  # none left out
    assert cfg.alerts == {}
    assert (cfg.db_path, cfg.keep_days) == (Config.db_path, Config.keep_days)
    for d in cfg.devices:
        assert d.config == type(d.config)(address=d.config.address, driver=DEFAULT_DRIVER[d.kind])
        assert set(raw[d.name]) == {f.name for f in fields(d.config)}


def test_deadman_fail_after_equal_to_interval_is_accepted(tmp_path):
    text = BASE + "\n[notify]\ndeadman_interval_s = 600\ndeadman_fail_after_s = 600\n"
    assert load_config(write(tmp_path, text)).notify.deadman_fail_after_s == 600


def test_defaults_when_sections_missing(tmp_path):
    cfg = load_config(write(tmp_path, BASE))
    assert cfg.control.mode == "travel"
    assert cfg.poll.interval_s == 60
    assert cfg.notify.ntfy_url == ""
    assert cfg.alerts == {}
    assert cfg.db_path == "/var/lib/bluepowmon/bluepowmon.db"
    assert device(cfg, "charger").enabled is True


def test_unknown_key_rejected(tmp_path):
    with pytest.raises(ConfigError, match=r"control\.foo"):
        load_config(write(tmp_path, BASE + "\n[control]\nfoo = 1\n"))


def test_unknown_section_rejected(tmp_path):
    with pytest.raises(ConfigError, match="bogus"):
        load_config(write(tmp_path, BASE + "\n[bogus]\nx = 1\n"))


def test_low_must_be_below_high(tmp_path):
    with pytest.raises(ConfigError, match="low_soc"):
        load_config(write(tmp_path, BASE + "\n[control]\nlow_soc = 60\nhigh_soc = 50\n"))


def test_bad_mode_rejected(tmp_path):
    with pytest.raises(ConfigError, match="mode"):
        load_config(write(tmp_path, BASE + '\n[control]\nmode = "parked"\n'))


def test_string_where_number_rejected(tmp_path):
    with pytest.raises(ConfigError, match="low_soc"):
        load_config(write(tmp_path, BASE + '\n[control]\nlow_soc = "50"\n'))


def test_bool_where_int_rejected(tmp_path):
    with pytest.raises(ConfigError, match="interval_s"):
        load_config(write(tmp_path, BASE + "\n[poll]\ninterval_s = true\n"))


def test_int_accepted_for_float(tmp_path):
    cfg = load_config(write(tmp_path, BASE + "\n[control]\ndischarge_guard_a = 7\n"))
    assert cfg.control.discharge_guard_a == 7.0
    assert isinstance(cfg.control.discharge_guard_a, float)


def test_missing_battery_address_rejected(tmp_path):
    with pytest.raises(ConfigError, match=r"battery\.address"):
        load_config(write(tmp_path, '[charger]\naddress = "AA:BB:CC:DD:EE:02"\n'))


def test_charger_can_be_disabled(tmp_path):
    text = (
        '[battery]\naddress = "AA:BB:CC:DD:EE:01"\n'
        '[charger]\naddress = "AA:BB:CC:DD:EE:02"\nenabled = false\n'
    )
    assert device(load_config(write(tmp_path, text)), "charger").enabled is False


def test_alerts_any_numeric_name_accepted(tmp_path):
    cfg = load_config(write(tmp_path, BASE + "\n[alerts]\nsome_name = 3\nother = 1.5\n"))
    assert cfg.alerts == {"some_name": 3.0, "other": 1.5}


def test_alerts_non_numeric_rejected(tmp_path):
    with pytest.raises(ConfigError, match=r"alerts\.some_name"):
        load_config(write(tmp_path, BASE + '\n[alerts]\nsome_name = "x"\n'))


@pytest.mark.parametrize("value", ["0", "0.0", "2.5", "3.3"])
def test_low_cell_v_limits_and_zero_are_accepted(tmp_path, value):
    cfg = load_config(write(tmp_path, BASE + f"\n[control]\nlow_cell_v = {value}\n"))
    assert cfg.control.low_cell_v == float(value)


def test_invalid_toml_is_config_error(tmp_path):
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, "[battery\n"))


OUT_OF_RANGE = [
    ('[battery]\naddress = ""\n[charger]\naddress = "AA:BB:CC:DD:EE:02"\n', "battery.address"),
    ('[battery]\naddress = "AA:BB:CC:DD:EE:01"\n[charger]\naddress = ""\n', "charger.address"),
    ("[charger]\ndevice_id = 0\n", "charger.device_id"),
    ("[charger]\ndevice_id = 256\n", "charger.device_id"),
    ("[control]\nlow_soc = -1\n", "control.low_soc"),
    ("[control]\nhigh_soc = 101\n", "control.high_soc"),
    ("[control]\ncalibration_days = -1\n", "control.calibration_days"),
    ("[control]\ncalibration_max_hours = -1\n", "control.calibration_max_hours"),
    ("[control]\ndischarge_guard_a = 0.0\n", "control.discharge_guard_a"),
    ("[control]\ndischarge_release_a = 0.0\n", "control.discharge_release_a"),
    (
        "[control]\ndischarge_guard_a = 1.0\ndischarge_release_a = 2.0\n",
        "control.discharge_release_a",
    ),
    ("[control]\ntemp_max_age_s = 0\n", "control.temp_max_age_s"),
    ("[control]\ntemp_max_age_s = 301\n", "control.temp_max_age_s"),
    ("[control]\nwrite_attempts = 0\n", "control.write_attempts"),
    ("[control]\nwrite_attempts = 11\n", "control.write_attempts"),
    ("[control]\ndischarge_guard_hold_s = 0\n", "control.discharge_guard_hold_s"),
    ("[control]\ndischarge_release_s = 0\n", "control.discharge_release_s"),
    ("[control]\ndischarge_guard_linger_s = 0\n", "control.discharge_guard_linger_s"),
    ("[control]\nwrite_retry_s = 0\n", "control.write_retry_s"),
    ("[control]\nwrite_failed_retry_s = 0\n", "control.write_failed_retry_s"),
    ("[control]\nwrite_failed_retry_max_s = 0\n", "control.write_failed_retry_max_s"),
    (
        "[control]\nwrite_failed_retry_s = 600\nwrite_failed_retry_max_s = 599\n",
        "control.write_failed_retry_max_s",
    ),
    ("[control]\nwrite_undelivered_s = 0\n", "control.write_undelivered_s"),
    ("[control]\nlow_cell_v = 2.49\n", "control.low_cell_v"),
    ("[control]\nlow_cell_v = 3.31\n", "control.low_cell_v"),
    ("[control]\nlow_cell_v = -0.1\n", "control.low_cell_v"),
    ("[control]\nlow_cell_v = nan\n", "control.low_cell_v"),
    ("[poll]\nmax_parallel = 0\n", "poll.max_parallel"),
    ("[poll]\nmax_parallel = 33\n", "poll.max_parallel"),
    ("[poll]\ninterval_s = 4\n", "poll.interval_s"),
    ("[poll]\ninterval_s = 111\n", "poll.interval_s"),
    ("[poll]\nverify_interval_s = 0\n", "poll.verify_interval_s"),
    ("[poll]\ninterval_s = 20\nverify_interval_s = 30\n", "poll.verify_interval_s"),
    ("[notify]\ndeadman_interval_s = 29\n", "notify.deadman_interval_s"),
    ("[notify]\ndeadman_fail_after_s = 0\n", "notify.deadman_fail_after_s"),
    (
        "[notify]\ndeadman_interval_s = 600\ndeadman_fail_after_s = 599\n",
        "notify.deadman_fail_after_s",
    ),
    ("[notify]\nurgent_repeat_s = 59\n", "notify.urgent_repeat_s"),
    ("[control]\ndischarge_guard_a = nan\n", "control.discharge_guard_a"),
    ("[control]\ndischarge_release_a = inf\n", "control.discharge_release_a"),
    ("[notify]\nntfy_url = \"ntfy.example/made-up\"\n", "notify.ntfy_url"),
    ("[notify]\nntfy_url = \"ftp://ntfy.example/made-up\"\n", "notify.ntfy_url"),
    ("[notify]\ndeadman_url = \"https:///made-up\"\n", "notify.deadman_url"),
    ("[notify]\ndeadman_url = \"https://[made-up\"\n", "notify.deadman_url"),
    ("[notify]\ndeadman_url = \"https://ping.example/x?a=1\"\n", "notify.deadman_url"),
    ("[alerts]\nsoc_low_hold_s = -1\n", "alerts.soc_low_hold_s"),
    ("[alerts]\ncold_blocked_long_s = -1\n", "alerts.cold_blocked_long_s"),
    ("[battery.alerts]\ncold_blocked_long_s = -1\n", "battery.alerts.cold_blocked_long_s"),
    ("[notify]\ndeadman_url = \"https://ping.example/x#a\"\n", "notify.deadman_url"),
    ("[alerts]\nbattery_silent = -1\n", "alerts.battery_silent"),
    ("[alerts]\ncharger_silent = -0.5\n", "alerts.charger_silent"),
    ("[battery.alerts]\nbattery_silent_urgent = -1\n", "battery.alerts.battery_silent_urgent"),
]


@pytest.mark.parametrize("extra, key", OUT_OF_RANGE)
def test_out_of_range_value_is_rejected(tmp_path, extra, key):
    if extra.startswith("[battery]"):
        text = extra
    elif extra.startswith("[charger]"):
        text = (
            '[battery]\naddress = "AA:BB:CC:DD:EE:01"\n'
            '[charger]\naddress = "AA:BB:CC:DD:EE:02"\n' + extra.split("\n", 1)[1]
        )
    else:
        text = BASE + "\n" + extra
    with pytest.raises(ConfigError, match=key.replace(".", r"\.")):
        load_config(write(tmp_path, text))


def test_a_file_that_is_not_utf8_is_a_config_error(tmp_path):
    path = tmp_path / "config.toml"
    path.write_bytes(BASE.encode() + b"# caf\xe9\n")
    with pytest.raises(ConfigError) as err:
        load_config(path)
    assert str(err.value) == f"{path} is not UTF-8 text"


@pytest.mark.parametrize("address", [
    "made-up", "AA:BB:CC:DD:EE", "AA:BB:CC:DD:EE:01:02", "AA:BB:CC-DD-EE-01", "AABBCCDDEE01",
    "AA:BB:CC:DD:EE:0G", "00000000-0000-0000-0000-00000000000",
])
@pytest.mark.parametrize("table", ["battery", "charger"])
def test_an_address_in_no_known_format_is_rejected(tmp_path, table, address):
    old = {"battery": "AA:BB:CC:DD:EE:01", "charger": "AA:BB:CC:DD:EE:02"}[table]
    with pytest.raises(ConfigError, match=rf"^{table}\.address: ") as err:
        load_config(write(tmp_path, BASE.replace(f'"{old}"', f'"{address}"')))
    assert f"{address} " not in f"{err.value} "


@pytest.mark.parametrize("address", [
    "aa:bb:cc:dd:ee:03", "AA-BB-CC-DD-EE-03", "00000000-0000-0000-0000-0000000000AB"])
def test_known_address_formats_are_accepted(tmp_path, address):
    text = BASE.replace("AA:BB:CC:DD:EE:01", address)
    assert device(load_config(write(tmp_path, text)), "battery").address == address


def test_an_address_is_stripped(tmp_path):
    text = BASE.replace("AA:BB:CC:DD:EE:01", "  AA:BB:CC:DD:EE:01 ")
    assert device(load_config(write(tmp_path, text)), "battery").address == "AA:BB:CC:DD:EE:01"


@pytest.mark.parametrize("address", [
    "AA-BB-CC-DD-EE-01", "aa:bb:cc:dd:ee:01", "aa-bb-cc-dd-ee-01", " AA:BB:CC:DD:EE:01 "])
def test_mac_formats_are_the_same_device(tmp_path, address):
    text = BASE + f'[batteries.a]\naddress = "{address}"\n'
    with pytest.raises(ConfigError, match=r"^batteries\.a: the same device as battery$"):
        load_config(write(tmp_path, text))


@pytest.mark.parametrize("key", ["ntfy_url", "deadman_url"])
@pytest.mark.parametrize("url", [
    "made-up.example/topic", "ftp://made-up.example/topic", "https://[made-up/topic",
    "https:///made-up/topic", " https://made-up.example/topic",
    "https://made-up.example:topic/", "https://made-up .example/topic",
    "https://made-up.example /topic", "https://made-up.exa\\tmple/topic",
    "https://user:pw@made-up.example\u00a0/topic", "https://made-up.example "])
def test_url_errors_do_not_repeat_the_url(tmp_path, key, url):
    with pytest.raises(ConfigError, match=rf"^notify\.{key}: ") as err:
        load_config(write(tmp_path, BASE + f'[notify]\n{key} = "{url}"\n'))
    assert "made-up" not in str(err.value) and "topic" not in str(err.value)
    # nor does an exception behind it, which a traceback would show
    assert err.value.__context__ is None


@pytest.mark.parametrize("key", ["ntfy_url", "deadman_url"])
@pytest.mark.parametrize("url", [
    "HTTPS://made-up.example/topic", "Http://made-up.example/a b", "https://[::1]:8080/topic",
    "https://user:pw@made-up.example/topic"])
def test_urls_that_work_are_accepted(tmp_path, key, url):
    cfg = load_config(write(tmp_path, BASE + f'[notify]\n{key} = "{url}"\n'))
    assert getattr(cfg.notify, key) == url


@pytest.mark.parametrize("suffix", ["/fail", ""])
def test_a_fragment_in_the_deadman_url_is_refused(tmp_path, suffix):
    """It is not sent, and the suffix would become a part of it."""
    text = '[notify]\ndeadman_url = "https://x.example/made-up#a"\n'
    text += f'deadman_fail_suffix = "{suffix}"\n'
    with pytest.raises(ConfigError, match='^notify.deadman_url: .*"#"') as err:
        load_config(write(tmp_path, BASE + text))
    assert "made-up" not in str(err.value)


def test_a_query_in_the_deadman_url_needs_an_empty_suffix(tmp_path):
    text = BASE + '[notify]\ndeadman_url = "https://ping.example/x?key=made-up"\n'
    with pytest.raises(ConfigError, match='deadman_fail_suffix = ""') as err:
        load_config(write(tmp_path, text))
    assert "made-up" not in str(err.value)
    cfg = load_config(write(tmp_path, text + 'deadman_fail_suffix = ""\n'))
    assert cfg.notify.deadman_url.endswith("?key=made-up")


@pytest.mark.parametrize("value", ["", ":memory:", "bluepowmon.db", "./data/x.db"])
def test_db_path_must_be_an_absolute_path(tmp_path, value):
    with pytest.raises(ConfigError, match="^db_path: "):
        load_config(write(tmp_path, f'db_path = "{value}"\n' + BASE))


def test_db_path_must_not_be_a_directory(tmp_path):
    with pytest.raises(ConfigError, match="^db_path: .*directory"):
        load_config(write(tmp_path, f'db_path = "{tmp_path.as_posix()}"\n' + BASE))
    path = (tmp_path / "x.db").as_posix()
    assert load_config(write(tmp_path, f'db_path = "{path}"\n' + BASE)).db_path == path


@pytest.mark.parametrize("line, key", [
    ("every_days = -1", "every_days"), ("every_days = 366", "every_days"),
    ("keep = 0", "keep"), ("keep = 51", "keep"), ('dir = "backups"', "dir"),
    ("dir = 1", "dir")])
def test_backup_values_are_checked(tmp_path, line, key):
    with pytest.raises(ConfigError, match=rf"^backup\.{key}: "):
        load_config(write(tmp_path, BASE + f"[backup]\n{line}\n"))


def test_backup_values(tmp_path):
    text = '[backup]\ndir = "/mnt/stick"\nevery_days = 0\nkeep = 50\n'
    assert load_config(write(tmp_path, BASE + text)).backup == BackupConfig("/mnt/stick", 0, 50)
    assert load_config(write(tmp_path, BASE)).backup == BackupConfig("", 7, 2)


def warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]


@pytest.mark.parametrize("extra, keys", [
    # a raise value below its clear value, and the other way round
    ("[alerts]\ntemp_high = 40\ntemp_high_clear = 42\n",
     ("alerts.temp_high ", "alerts.temp_high_clear ")),
    ("[alerts]\nsoc_low = 40\n", ("alerts.soc_low ", "soc_low_clear ")),  # clear: default
    ("[battery.alerts]\nsoc_low = 40\n", ("battery.alerts.soc_low ", "soc_low_clear ")),
    ("[charger.alerts]\ncharger_hot = 50\n", ("charger.alerts.charger_hot ",
                                             "charger_hot_clear ")),
    ("[alerts]\nsoc_low = 40\n[batteries.a]\naddress = \"AA:BB:CC:DD:EE:03\"\n",
     ("alerts.soc_low ", "soc_low_clear ")),  # for both batteries, said once
])
def test_a_crossed_alert_pair_is_a_warning(tmp_path, caplog, extra, keys):
    load_config(write(tmp_path, BASE + extra))
    [message] = warnings(caplog)
    assert message.startswith(keys[0]) and keys[1] in message


@pytest.mark.parametrize("extra", [
    "", "[alerts]\nsoc_low = 28\n", "[alerts]\nsoc_low = 40\nsoc_low_clear = 45\n",
    "[control]\nlow_soc = 10\n",
    "[alerts]\nsoc_low = 40\n[battery.alerts]\nsoc_low_clear = 45\n"])
def test_no_warning_for_sound_values(tmp_path, caplog, extra):
    load_config(write(tmp_path, BASE + extra))
    assert warnings(caplog) == []


@pytest.mark.parametrize("extra, key", [
    ("[control]\nlow_soc = 9\n[batteries.a]\naddress = \"AA:BB:CC:DD:EE:03\"\n",
     "control.low_soc"),
    ("[battery.control]\nlow_soc = 0\n", "battery.control.low_soc")])
def test_a_very_low_low_soc_is_a_warning(tmp_path, caplog, extra, key):
    load_config(write(tmp_path, BASE + extra))
    [message] = warnings(caplog)
    assert message.startswith(f"{key} ")


def test_a_change_while_running_does_not_warn_again(tmp_path, caplog):
    text = BASE + "[control]\nlow_soc = 5\n[alerts]\nsoc_low = 40\n"
    cfg = load_config(write(tmp_path, text))
    assert len(warnings(caplog)) == 2
    validate_config(cfg)
    assert len(warnings(caplog)) == 2


def test_charger_device_id_default_and_override(tmp_path):
    assert device(load_config(write(tmp_path, BASE)), "charger").device_id == 96
    text = BASE + "device_id = 17\n"
    assert device(load_config(write(tmp_path, text)), "charger").device_id == 17


def test_keep_days_default_and_override(tmp_path):
    assert load_config(write(tmp_path, BASE)).keep_days == 90
    assert load_config(write(tmp_path, "keep_days = 0\n" + BASE)).keep_days == 0


@pytest.mark.parametrize("value", ["-1", "36501", '"all"', "true"])
def test_bad_keep_days_rejected(tmp_path, value):
    with pytest.raises(ConfigError, match="^keep_days: "):
        load_config(write(tmp_path, f"keep_days = {value}\n" + BASE))


def test_nan_alert_threshold_rejected(tmp_path):
    with pytest.raises(ConfigError, match=r"alerts\.some_name"):
        load_config(write(tmp_path, BASE + "\n[alerts]\nsome_name = nan\n"))
    with pytest.raises(ConfigError, match=r"alerts\.other"):
        load_config(write(tmp_path, BASE + "\n[alerts]\nother = inf\n"))


HUGE = "9" * 400


@pytest.mark.parametrize("extra, key", [
    (f"[control]\ndischarge_guard_a = {HUGE}\n", "control.discharge_guard_a"),
    (f"[alerts]\nsome_name = {HUGE}\n", "alerts.some_name"),
])
def test_huge_integer_is_a_config_error(tmp_path, extra, key):
    with pytest.raises(ConfigError, match=key.replace(".", r"\.") + ".*out of range"):
        load_config(write(tmp_path, BASE + "\n" + extra))


def test_top_level_keys_are_the_config_fields(tmp_path):
    assert config_module._TOP_LEVEL == (
        {f.name for f in fields(Config)} - {"devices"}
        | {"battery", "batteries", "charger", "chargers", "wifi"})
    with pytest.raises(ConfigError, match="unknown key bogus"):
        load_config(write(tmp_path, "bogus = 1\n" + BASE))


@pytest.mark.parametrize("section", ["[wifi]\nnope = 1\n", "[wifi]\nmode = 5\n", "wifi = 3\n"])
def test_main_service_accepts_a_wifi_section_unchecked(tmp_path, section):
    text = section + BASE if section.startswith("wifi") else BASE + "\n" + section
    load_config(write(tmp_path, text))  # no ConfigError


def test_charger_hold_open_default_and_override(tmp_path):
    assert device(load_config(write(tmp_path, BASE)), "charger").hold_open is False
    text = BASE + "hold_open = true\n"
    assert device(load_config(write(tmp_path, text)), "charger").hold_open is True


# --- [mcp], [web], [server] and the reusable checks ---------------------------------

def test_defaults_without_the_network_sections(tmp_path):
    cfg = load_config(write(tmp_path, BASE))
    assert cfg.mcp == McpConfig(enabled=True) and cfg.web == WebConfig(enabled=True)
    assert cfg.server == ServerConfig(host="0.0.0.0", port=8765, token="", allowed_hosts="")


@pytest.mark.parametrize("off, on", [("mcp", "web"), ("web", "mcp")])
def test_mcp_and_web_are_switched_off_separately(tmp_path, off, on):
    cfg = load_config(write(tmp_path, BASE + f"\n[{off}]\nenabled = false\n"))
    assert getattr(cfg, off).enabled is False and getattr(cfg, on).enabled is True


def test_enabled_must_be_true_or_false(tmp_path):
    with pytest.raises(ConfigError, match=r"^web\.enabled"):
        load_config(write(tmp_path, BASE + '\n[web]\nenabled = "no"\n'))


@pytest.mark.parametrize("port", [1, 65535])
def test_server_port_limits_accepted(tmp_path, port):
    cfg = load_config(write(tmp_path, BASE + f"\n[server]\nport = {port}\n"))
    assert cfg.server.port == port


@pytest.mark.parametrize("line, key", [
    ("port = 0", "port"), ("port = 65536", "port"),
    ('host = ""', "host"), ('host = "  "', "host"),
    ('token = "abcdefghijklmno"', "token"),  # 15 characters
    ('token = "abcdefgh ijklmnop"', "token"),
    ('token = "abcdefghijklmnop\\n"', "token"),
    ('token = "abcdefghijklmnop\u00e9"', "token"),
])
def test_bad_server_value_rejected(tmp_path, line, key):
    with pytest.raises(ConfigError, match=rf"^server\.{key}: ") as err:
        load_config(write(tmp_path, BASE + f"\n[server]\n{line}\n"))
    assert "abcdefgh" not in str(err.value)  # the message is logged


@pytest.mark.parametrize("section", ["mcp", "web"])
@pytest.mark.parametrize("line, key", [
    ('host = "127.0.0.1"', "host"), ("port = 8765", "port"),
    ('token = "abcdefghijklmnop"', "token"), ('allowed_hosts = "pi.example"', "allowed_hosts"),
])
def test_network_key_under_mcp_or_web_points_to_server(tmp_path, section, line, key):
    with pytest.raises(ConfigError) as err:
        load_config(write(tmp_path, BASE + f"\n[{section}]\n{line}\n"))
    assert str(err.value) == (
        f"{section}.{key}: moved to the [server] section")  # no value: it is logged


@pytest.mark.parametrize("section", ["mcp", "web", "server"])
def test_unknown_network_key_rejected(tmp_path, section):
    with pytest.raises(ConfigError, match=rf"^unknown key {section}\.bogus$"):
        load_config(write(tmp_path, BASE + f"\n[{section}]\nbogus = 1\n"))


def test_server_token_accepted_and_never_in_the_repr(tmp_path):
    token = "abcdefghijklmnop"
    cfg = load_config(write(tmp_path, BASE + f'\n[server]\ntoken = "{token}"\n'))
    assert cfg.server.token == token
    assert token not in repr(cfg)


@pytest.mark.parametrize("change, key", [
    ({"control": ControlConfig(mode="parked")}, "control.mode"),
    ({"control": ControlConfig(low_soc=60, high_soc=60)}, "control.low_soc"),
    ({"poll": PollConfig(interval_s=4)}, "poll.interval_s"),
    ({"notify": NotifyConfig(urgent_repeat_s=59)}, "notify.urgent_repeat_s"),
    ({"alerts": {"soc_low": float("nan")}}, "alerts.soc_low"),
])
def test_validate_config_checks_a_changed_config(tmp_path, change, key):
    cfg = load_config(write(tmp_path, BASE))
    validate_config(cfg)
    with pytest.raises(ConfigError, match=key.replace(".", r"\.")):
        validate_config(replace(cfg, **change))


@pytest.mark.parametrize("name, change, message", [
    ("battery", {"control": ControlConfig(low_soc=70)}, r"^battery\.control\.low_soc"),
    ("trailer", {"control": ControlConfig(mode="parked")}, r"^batteries\.trailer\.control\.mode"),
    ("trailer", {"alerts": {"soc_low": float("inf")}}, r"^batteries\.trailer\.alerts\.soc_low"),
    ("charger", {"alerts": {"charger_hot": float("nan")}}, r"^charger\.alerts\.charger_hot"),
])
def test_validate_config_checks_every_device(tmp_path, name, change, message):
    text = BASE + '[batteries.trailer]\naddress = "AA:BB:CC:DD:EE:03"\n'
    cfg = load_config(write(tmp_path, text))
    devices = tuple(replace(d, **change) if d.name == name else d for d in cfg.devices)
    with pytest.raises(ConfigError, match=message):
        validate_config(replace(cfg, devices=devices))


def test_validate_config_checks_server(tmp_path):
    cfg = load_config(write(tmp_path, BASE))
    with pytest.raises(ConfigError, match=r"server\.port"):
        validate_config(replace(cfg, server=ServerConfig(port=0)))


# --- several devices --------------------------------------------------------------

MANY = """
[control]
mode = "storage"
low_soc = 40

[alerts]
soc_low = 30

[battery]
address = "AA:BB:CC:DD:EE:10"

[batteries.trailer]
address = "AA:BB:CC:DD:EE:11"
[batteries.trailer.control]
allow_writes = true
high_soc = 80
[batteries.trailer.alerts]
soc_low = 35
soc_urgent = 20

[chargers.solar]
address = "AA:BB:CC:DD:EE:12"
device_id = 17
battery = "trailer"
[chargers.solar.alerts]
charger_hot = 70

[chargers.alternator]
address = "AA:BB:CC:DD:EE:12"
enabled = false
"""


def test_many_devices(tmp_path):
    cfg = load_config(write(tmp_path, MANY))
    by_name = {d.name: d for d in cfg.devices}
    assert list(by_name) == ["battery", "trailer", "solar", "alternator"]
    first, trailer = by_name["battery"], by_name["trailer"]
    assert (first.control.low_soc, first.control.high_soc) == (40, 60)
    assert (trailer.control.low_soc, trailer.control.high_soc) == (40, 80)
    assert first.control.mode == trailer.control.mode == "storage"
    assert (first.control.allow_writes, trailer.control.allow_writes) == (False, True)
    assert first.alerts == {"soc_low": 30.0}
    assert trailer.alerts == {"soc_low": 35.0, "soc_urgent": 20.0}
    assert by_name["solar"].battery == "trailer" and by_name["solar"].config.device_id == 17
    assert by_name["solar"].alerts == {"soc_low": 30.0, "charger_hot": 70.0}
    assert by_name["alternator"].battery == ""  # two batteries: not guessed
    assert [d.name for d in cfg.enabled("charger")] == ["solar"]


def test_only_battery_is_linked_to_every_charger(tmp_path):
    cfg = load_config(write(tmp_path, BASE + '[chargers.second]\naddress = "AA:BB:CC:DD:EE:03"\n'))
    assert [d.battery for d in cfg.devices] == ["", "battery", "battery"]


def test_a_charger_is_not_required(tmp_path):
    cfg = load_config(write(tmp_path, '[batteries.house]\naddress = "AA:BB:CC:DD:EE:03"\n'))
    assert [d.name for d in cfg.devices] == ["house"]


@pytest.mark.parametrize("extra, message", [
    ('[batteries.charger]\naddress = "AA:BB:CC:DD:EE:03"\n', "'charger' is used more than once"),
    ('[batteries.service]\naddress = "AA:BB:CC:DD:EE:03"\n', r"batteries\.service: a device name"),
    ('[batteries."a b"]\naddress = "AA:BB:CC:DD:EE:03"\n', "a device name is"),
    ('[batteries.a]\n', r"missing required key batteries\.a\.address"),
    ('[batteries.a]\naddress = "AA:BB:CC:DD:EE:03"\nbogus = 1\n',
     r"unknown key batteries\.a\.bogus"),
    ('[batteries.a]\naddress = "aa:bb:cc:dd:ee:01"\n', "the same device as battery"),
    ('[batteries]\naddress = "AA:BB:CC:DD:EE:03"\n', r"batteries\.address: expected a table"),
    ('[batteries.a]\naddress = "AA:BB:CC:DD:EE:03"\n[batteries.a.control]\nfoo = 1\n',
     r"unknown key batteries\.a\.control\.foo"),
    ('[batteries.a]\naddress = "AA:BB:CC:DD:EE:03"\n[batteries.a.control]\nlow_soc = 70\n',
     r"batteries\.a\.control\.low_soc \(70\) must be below"),
    ('[batteries.a]\naddress = "AA:BB:CC:DD:EE:03"\n[batteries.a.control]\nmode = "x"\n',
     r"batteries\.a\.control\.mode must be one of"),
    ('[batteries.a]\naddress = "AA:BB:CC:DD:EE:03"\n[batteries.a.alerts]\nx = "y"\n',
     r"batteries\.a\.alerts\.x: expected float"),
    ('[batteries.a]\naddress = "AA:BB:CC:DD:EE:03"\n[batteries.a.alerts]\nsoc_lo = 1\n',
     r"batteries\.a\.alerts\.soc_lo: unknown"),
    ('[batteries.a]\naddress = "AA:BB:CC:DD:EE:03"\n[batteries.a.alerts]\nvoltage_mismatch = 1\n',
     "not a battery threshold"),
    ('[chargers.a]\naddress = "AA:BB:CC:DD:EE:03"\n[chargers.a.alerts]\nsoc_low = 1\n',
     "not a charger threshold"),
    ('[chargers.a]\naddress = "AA:BB:CC:DD:EE:03"\nbattery = 0\n',
     r"chargers\.a\.battery: expected str"),
    ('[chargers.a]\naddress = "AA:BB:CC:DD:EE:03"\nhold_open = true\n'
     '[chargers.b]\naddress = "aa:bb:cc:dd:ee:03"\n'
     'device_id = 17\n', "shares its address with a"),
    ('[chargers.a]\naddress = "AA:BB:CC:DD:EE:03"\nhold_open = true\n'
     '[chargers.b]\naddress = "AA:BB:CC:DD:EE:03"\n',
     "the same device as a"),
    ('[chargers.a]\naddress = "AA:BB:CC:DD:EE:03"\nbattery = "nope"\n',
     "there is no battery 'nope'"),
    ('[chargers.a]\naddress = "AA:BB:CC:DD:EE:03"\n[chargers.a.control]\nlow_soc = 1\n',
     r"unknown key chargers\.a\.control"),
])
def test_device_errors(tmp_path, extra, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, BASE + extra))


def test_commands_are_lists_of_texts(tmp_path):
    text = BASE + '\n[bluetooth]\nrecovery_command = ["systemctl", "restart", "bluetooth"]\n'
    cfg = load_config(write(tmp_path, text)).bluetooth
    assert cfg == BluetoothConfig(recovery_command=("systemctl", "restart", "bluetooth"))


@pytest.mark.parametrize("value", [
    '"systemctl reboot"', '["systemctl", ""]', '["systemctl", 1]', '["a\\u0000b"]', "true"])
def test_a_command_that_is_no_list_of_texts_is_refused(tmp_path, value):
    with pytest.raises(ConfigError, match=r"bluetooth\.reboot_command"):
        load_config(write(tmp_path, BASE + f"\n[bluetooth]\nreboot_command = {value}\n"))


@pytest.mark.parametrize("address", ["none", "AABBCCDDEE02", "TODO"])
def test_a_disabled_device_can_have_a_placeholder_for_its_address(tmp_path, address):
    text = BASE + f'\n[chargers.old]\naddress = "{address}"\nenabled = '
    cfg = load_config(write(tmp_path, text + "false\n"))
    assert [d.name for d in cfg.enabled("charger")] == ["charger"]
    with pytest.raises(ConfigError, match="chargers.old.address"):
        load_config(write(tmp_path, text + "true\n"))
    with pytest.raises(ConfigError, match="device_id"):  # the rest is checked as ever
        load_config(write(tmp_path, BASE + '\n[chargers.old]\naddress = "AA:BB:CC:DD:EE:03"\n'
                                    "enabled = false\ndevice_id = 0\n"))
