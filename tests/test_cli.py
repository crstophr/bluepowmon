import dataclasses

from bluepowmon import cli
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.readings import BatteryReading, ChargerReading


def bat():
    return BatteryReading(
        ts=1.0, soc=55, voltage=13.2, current=0.0, cell_voltages=(3.3,) * 4, cell_temp_c=20.0,
        mos_temp_c=25.0, pcb_temp_c=25.0, remaining_ah=55.0, full_ah=100.0, design_ah=100.0,
        cycles=7, charge_mos_on=True, discharge_mos_on=True, protections=(), faults=(),
        warnings=(),
    )


def chg():
    return ChargerReading(
        ts=1.0, battery_voltage=13.2, charge_current=0.0, controller_temp_c=25,
        battery_temp_c=20, alternator_voltage=0.0, alternator_current=0.0, pv_voltage=0.0,
        pv_current=0.0, charging_state=0, fault_bits=0, model="TEST-MODEL",
    )


def write_config(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        f'db_path = "{(tmp_path / "x.db").as_posix()}"\n'
        '[battery]\naddress = "AA:BB:CC:DD:EE:01"\n'
        '[charger]\naddress = "AA:BB:CC:DD:EE:02"\n'
    )
    return str(path)


CHARGER_SETTINGS = {
    0xE001: [3000, 200, 3084, 4],
    0xE034: [0, 0, 0, 0, 700],
}


def run(tmp_path, monkeypatch, b, c, *flags):
    monkeypatch.setattr(cli, "build_drivers", lambda cfg: (b, c))
    return cli.main(["snapshot", "--config", write_config(tmp_path), *flags])


def test_snapshot_full_prints_settings(tmp_path, monkeypatch, capsys):
    b = FakeBattery([bat()], settings={30: b"\x00\x01"})
    c = FakeCharger([dataclasses.replace(chg(), registers=(0,) * 37)], settings=CHARGER_SETTINGS)
    assert run(tmp_path, monkeypatch, b, c, "--full") == 0
    out = capsys.readouterr().out
    assert "max charging current = 30.00 A" in out
    assert "DP 30 = 0001" in out
    assert "[charger live]" in out
    assert b.settings_reads == 1 and c.settings_reads == 1


def test_snapshot_without_full_unchanged(tmp_path, monkeypatch, capsys):
    b = FakeBattery([bat()])
    c = FakeCharger([chg()])
    assert run(tmp_path, monkeypatch, b, c) == 0
    out = capsys.readouterr().out
    assert "max charging current" not in out and "settings" not in out
    assert b.settings_reads == 0 and c.settings_reads == 0


def test_snapshot_full_settings_failure_exits_1(tmp_path, monkeypatch, capsys):
    b = FakeBattery([bat()], settings_failures=1)
    assert run(tmp_path, monkeypatch, b, None, "--full") == 1
    assert "settings read failed" in capsys.readouterr().err


def test_build_drivers_passes_hold_open(tmp_path):
    from bluepowmon.config import load_config

    cfg = load_config(write_config(tmp_path))
    assert cli.build_drivers(cfg)[1]._hold_open is False
    held = dataclasses.replace(cfg, charger=dataclasses.replace(cfg.charger, hold_open=True))
    assert cli.build_drivers(held)[1]._hold_open is True


def test_snapshot_never_holds_the_charger_open(tmp_path, monkeypatch, capsys):
    seen = []

    def fake_build(cfg):
        seen.append(cfg.charger.hold_open)
        return FakeBattery([bat()]), FakeCharger([chg()])

    path = write_config(tmp_path)
    with open(path, "a") as f:
        f.write("hold_open = true\n")
    monkeypatch.setattr(cli, "build_drivers", fake_build)
    assert cli.main(["snapshot", "--config", path]) == 0
    assert seen == [False]
