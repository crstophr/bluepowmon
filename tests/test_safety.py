"""What a run without a database to write into leaves for the next start: a small file beside it
with the options, which also says that the cold state is not known. Each start here is
`bluepowmon run`."""
import asyncio
import contextlib
import errno
import json
import os
import shutil
import sqlite3
import threading
from dataclasses import replace

import pytest
from test_keeper import MARK, broken, filed, lose_page, notice, system  # noqa: F401
from test_service import (
    GARBAGE,
    bat,
    chg,
    make_backup,
    run_once,
    run_until_replaced,
    write_config,
)

from bluepowmon import backup, cli, keeper, monitor, safety, service, store
from bluepowmon.control_api import ApiError, ControlApi
from bluepowmon.drivers.fake import FakeBattery, FakeCharger
from bluepowmon.monitor import cold_unknown
from bluepowmon.readings import ColdLimits
from bluepowmon.store import Store


def between():
    """A cell between trip (0) and recover (2)."""
    return FakeBattery([bat(45, on=False, temp=1.0)])


def damage_history(s):
    """In a page that nothing reads at a start: the next one opens the file as if it were
    good."""
    for i in range(30):
        s.store.add_battery("battery", replace(
            bat(), ts=5.0 + i, details={"x": (MARK if i == 15 else "x") * 300}))
    s.store.add_battery("battery", replace(
        bat(), ts=s.clock.wall() - 60, details={"x": "y" * 3000}))
    s.store._db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    lose_page(s.path, MARK)
    s.store._db.execute("PRAGMA shrink_memory")


def copy_files(folder, target):
    """As a power cut would leave them."""
    target.mkdir(parents=True)
    for path in folder.rglob("*"):
        if path.is_file() and path.suffix != ".toml":
            to = target / path.relative_to(folder)
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(path, to)


def state_of(folder, key):
    db = sqlite3.connect(folder / "x.db")
    try:
        row = db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    finally:
        db.close()
    return row and row[0]


async def start(folder, monkeypatch, battery=None):
    """(what was sent, the modes in force) of a new run with these files."""
    modes, battery = [], battery or between()
    sent = await asyncio.to_thread(
        run_once, folder, monkeypatch, battery,
        lambda svc: modes.append(svc.devices["battery"].mode.value))
    return sent, modes


async def begun(event):
    async with asyncio.timeout(20):
        while not event.is_set():
            await asyncio.sleep(0.001)


@pytest.mark.parametrize("why", ["no space", "slow copy", "read error"])
@pytest.mark.parametrize("end", ["power cut", "orderly"])
async def test_damage_that_the_next_start_does_not_notice(
        broken, tmp_path, monkeypatch, why, end):  # noqa: F811
    s = await broken(damaged=False, before=lambda s: s.svc.set_option("battery", "low_soc", 31))
    damage_history(s)
    notice(s)
    waiting, go, repair = threading.Event(), threading.Event(), None
    cut = tmp_path / "cut"
    with monkeypatch.context() as patch:
        def fails(*_args):
            raise OSError("no space") if why == "no space" else sqlite3.OperationalError("I/O")

        if why == "slow copy":
            def slow(*args, _real=backup.restore, **kwargs):
                waiting.set()
                assert go.wait(20)
                return _real(*args, **kwargs)

            patch.setattr(backup, "restore", slow)
            repair = asyncio.create_task(s.keeper.round())
            await begun(waiting)
        else:
            patch.setattr(backup, "check_space" if why == "no space" else "second_look", fails)
            await s.keeper.round()
        assert s.store.in_memory
        s.battery._script._items = [replace(bat(45, on=False, temp=-1.0), ts=s.clock.wall())]
        await s.polls(2)
        assert s.bat.controller.cold_latched
        s.svc.set_option("battery", "mode", "travel")
        if end == "power cut":
            copy_files(s.folder, cut)
        else:
            s.svc._rt.stop.set()
            if repair is not None:
                repair.cancel()
                await asyncio.gather(repair, return_exceptions=True)
        go.set()
        if end == "power cut":
            await asyncio.gather(*([] if repair is None else [repair]))
        else:
            await s.svc.shutdown()
            await s.keeper.last_try()
            copy_files(s.folder, cut)
    assert store.open_store(str(cut / "x.db")).close() is None  # it looks good
    for _ in range(2):
        assert await start(cut, monkeypatch) == ([], ["travel"])
    assert not (cut / "x.db.safety").exists()
    assert (await start(cut, monkeypatch, FakeBattery([bat(45, on=False, temp=2.0)])))[0] == [True]


class Shots:
    """The files at each step, whatever differs from the steps before in the same phase."""

    def __init__(self, folder, out):
        self.folder, self.out, self.found, self.on = folder, out, [], False
        self.phase = ""
        self._lock = threading.RLock()
        self._busy = False

    def take(self, label):
        with self._lock:
            if not self.on or self._busy:
                return
            self._busy = True
            try:
                files = {str(p.relative_to(self.folder)): p.read_bytes()
                         for p in sorted(self.folder.rglob("*")) if p.is_file()}
                if (self.phase, files) not in [(p, f) for p, _, f in self.found]:
                    self.found.append((self.phase, label, files))
            except FileNotFoundError:
                pass
            finally:
                self._busy = False

    def around(self, patch, owner, name):
        real = getattr(owner, name)

        def wrapped(*args, **kwargs):
            self.take(f"before {name}")
            result = real(*args, **kwargs)
            self.take(f"after {name}")
            return result

        patch.setattr(owner, name, wrapped)

    def write(self, files):
        folder = self.out / str(len(list(self.out.iterdir())) if self.out.exists() else 0)
        for name, data in files.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(data)
        return folder


@pytest.mark.parametrize("with_backup", [True, False])
async def test_a_process_that_ends_at_any_step_without_its_database(
        broken, tmp_path, monkeypatch, with_backup):  # noqa: F811
    """From the moment it goes on in memory until after the repair. The database looks good to
    the next start until it has been replaced."""
    s = await broken(damaged=False, before=lambda s: s.svc.set_option("battery", "low_soc", 31))
    if not with_backup:
        shutil.rmtree(s.dir)
    damage_history(s)
    notice(s)
    shots, waiting, go = Shots(s.folder, tmp_path / "shots"), threading.Event(), threading.Event()
    with monkeypatch.context() as patch:
        def slow(*args, _real=backup.restore, **kwargs):
            waiting.set()
            assert go.wait(20)
            return _real(*args, **kwargs)

        def entered(self, *args, _real=safety.Sidecar.write):
            result = _real(self, *args)
            shots.on = True
            shots.take("entered")
            return result

        patch.setattr(backup, "restore", slow)
        for name in ("replace", "remove", "unlink", "fsync"):
            shots.around(patch, os, name)
        for name in ("put", "clear_outbox", "add_event", "close", "add_rows_of", "set_state",
                     "add_battery", "outbox_add", "attach"):
            shots.around(patch, Store, name)
        shots.around(patch, backup, "_copy")
        shots.around(patch, backup, "second_look")
        patch.setattr(safety.Sidecar, "write", entered)
        shots.phase = "1 before the cold reading"
        repair = asyncio.create_task(s.keeper.round())
        await begun(waiting)
        shots.phase = "2 poll that latches"
        s.battery._script._items = [replace(bat(45, on=False, temp=-1.0), ts=s.clock.wall())]
        await s.svc.poll_once()
        assert s.bat.controller.cold_latched
        shots.phase = "3 latched"
        shots.take("latched")
        shots.phase = "4 mode being changed"
        s.svc.set_option("battery", "mode", "travel")
        shots.phase = "5 mode changed"
        shots.take("changed")
        go.set()
        await repair
        shots.phase = "6 after the repair"
        await s.svc.poll_once()
        shots.take("end")
        shots.on = False
    assert not s.store.in_memory and not os.path.exists(s.path + ".safety")
    monkeypatch.setattr(keeper, "CUT_OFF_WAIT_S", 0)
    table, wrong = {}, []
    for phase, label, files in shots.found:
        sent, modes = await start(shots.write(files), monkeypatch)
        allowed = [["storage"], ["travel"]]
        if not phase.startswith("4"):
            allowed = allowed[1:] if phase > "4" else allowed[:1]
        row = table.setdefault(phase, [0, 0, 0])
        row[0] += 1
        row[1] += sent != []
        row[2] += modes not in allowed
        if sent or modes not in allowed:
            wrong.append((phase, label, sorted(files), sent, modes))
    for phase, row in table.items():
        print("TABLE", "backup" if with_backup else "no backup", phase, *row)
    assert wrong == [] and len(table) == 6 and table["5 mode changed"][0] > 9


LIMITS = json.dumps({"trip_c": 0.0, "recover_c": 2.0})


def kept(folder, **more):
    """The file as a run leaves it that ended without its database. The first version also had
    a cold state in it: that is not believed, whatever it says."""
    path = folder / "x.db.safety"
    path.write_text(json.dumps({
        "id": "a", "state": {"controller": json.dumps({"cold_latched": "0", "mode": "travel"}),
                             "cold_seen": "none", "limits_refused": "none"},
        "options": {"battery": {"mode": "travel"}}, "changes": {}, **more}))
    return path


def warm_database(folder, **more):
    saved = Store(str(folder / "x.db"))
    saved.put({"controller": json.dumps({"cold_latched": "0", "mode": "storage",
                                         "last_calibration": "5.0"}), "cold_seen": "none",
               "limits": LIMITS,
               "options": json.dumps({"battery": {"mode": "storage", "low_soc": 41}}), **more})
    saved.close()


def cannot_open(patch):
    def fails(*_args, **_kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    for module in (cli, keeper):
        patch.setattr(module, "open_store", fails)


def cannot_keep(patch):
    def fails(self, *_args):
        raise OSError("read-only file system")

    patch.setattr(safety.Sidecar, "write", fails)


def cold(temp=-1.0):
    return FakeBattery([bat(45, on=False, temp=temp)])


def warm(**kwargs):
    return FakeBattery([bat(55, on=True, temp=20.0)], **kwargs)


def run_until_it_opens(folder, away, battery, during=None):
    """As run_once; at the end of the run the database can be opened: ``away`` is undone."""
    async def once(self, stop):
        await self.poll_once()
        if during is not None:
            during(self)
        away.undo()

    away.setattr(service.Service, "run", once)
    away.setattr(cli, "build_drivers", lambda cfg, *_: {
        "battery": battery, "charger": FakeCharger([chg()])})
    assert cli.main(["run", "--config", write_config(folder)]) == 0


@pytest.fixture
def no_wait(monkeypatch):
    monkeypatch.setattr(cli, "DATABASE_RETRY_S", 0)


# --- a start that finds the file ---------------------------------------------------------------

UNREADABLE = [b"", b"{", b"[]", b"\xff\xfe", b'{"id": 1, "options": {}, "changes": {}}',
              b'{"id": "", "options": {}, "changes": {}}',
              b'{"id": "a", "options": 3, "changes": {}}',
              b'{"id": "a", "options": null, "changes": {"battery": 1}}',
              b'{"id": "\\ud800", "options": null, "changes": {}}',
              b'{"id": "xyz", "options": {}, "changes": {}}',
              b'{"id": "a", "options": {}, "changes": {}, "batteries": "x"}',
              b'{"id": "a", "options": {}, "changes": {}, "batteries": ["cold_seen:\\ud800"]}']


@pytest.mark.parametrize("database", ["good", "garbage", "garbage with a backup", "missing",
                                      "cannot be opened"])
@pytest.mark.parametrize("text", [None, *UNREADABLE[:2]])
def test_a_start_that_finds_the_file_takes_every_battery_for_cold(
        tmp_path, monkeypatch, no_wait, database, text):
    if database in ("good", "cannot be opened"):
        warm_database(tmp_path)
    elif database != "missing":
        (tmp_path / "x.db").write_bytes(GARBAGE)
        if database != "garbage":
            make_backup(tmp_path)
    path = kept(tmp_path)
    if text is not None:
        path.write_bytes(text)
    with monkeypatch.context() as patch:
        if database == "cannot be opened":
            cannot_open(patch)
        first = between()
        run_once(tmp_path, patch, first)
        assert first.writes == []
        # a run this short does not replace a damaged one
        assert path.exists() == (database not in ("good", "missing"))
    if "garbage" in database:
        battery = between()
        run_until_replaced(tmp_path, monkeypatch, battery, polls=3)
        assert battery.writes == [] and not path.exists()
    assert run_once(tmp_path, monkeypatch, between()) == []
    assert run_once(tmp_path, monkeypatch, cold(2.0)) == [True]


@pytest.mark.parametrize("opens", [True, False])
def test_a_start_that_finds_the_file_does_not_use_older_limits(
        tmp_path, monkeypatch, no_wait, opens):
    """The battery may have reported others since, or some that were refused."""
    warm_database(tmp_path)
    kept(tmp_path)
    away = FakeBattery([bat(45, on=False, temp=20.0)], limit_failures=1000)
    with monkeypatch.context() as patch:
        if not opens:
            cannot_open(patch)
            run_until_it_opens(tmp_path, patch, away)
        else:
            run_once(tmp_path, patch, away)
    assert not (tmp_path / "x.db.safety").exists()
    assert state_of(tmp_path, "limits") is None and state_of(tmp_path, "cold_seen") == "unknown"
    assert run_once(tmp_path, monkeypatch, away) == []


def test_nor_those_of_a_damaged_database(tmp_path, monkeypatch):
    warm_database(tmp_path)
    saved = Store(str(tmp_path / "x.db"))
    saved.add_battery("battery", replace(bat(), details={"x": "NEWEST"}))
    saved.close()
    lose_page(tmp_path / "x.db", "NEWEST")
    assert backup.salvage(tmp_path / "x.db").state["limits"] == LIMITS
    kept(tmp_path)
    away = FakeBattery([bat(45, on=False, temp=20.0)], limit_failures=1000)
    run_until_replaced(tmp_path, monkeypatch, away, polls=3)
    assert away.writes == [] and state_of(tmp_path, "limits") is None


async def test_the_kept_options_win_over_a_good_database(tmp_path, monkeypatch):
    warm_database(tmp_path)
    path = kept(tmp_path)
    assert await start(tmp_path, monkeypatch) == ([], ["travel"])
    assert not path.exists()
    assert json.loads(state_of(tmp_path, "options")) == {"battery": {"mode": "travel"}}
    assert json.loads(state_of(tmp_path, "controller"))["last_calibration"] == "5.0"


async def test_changes_alone_are_added_to_the_saved_options(tmp_path, monkeypatch):
    """The run did not know the saved options."""
    warm_database(tmp_path)
    kept(tmp_path, options=None, changes={"battery": {"mode": "travel", "low_soc": None}})
    assert await start(tmp_path, monkeypatch) == ([], ["travel"])
    assert json.loads(state_of(tmp_path, "options")) == {"battery": {"mode": "travel"}}


@pytest.mark.parametrize("text", UNREADABLE)
async def test_a_file_that_cannot_be_read(tmp_path, monkeypatch, caplog, text):
    """The options are those of the database, and the owner is told."""
    warm_database(tmp_path)
    (tmp_path / "x.db.safety").write_bytes(text)
    seen = []
    assert await asyncio.to_thread(
        run_once, tmp_path, monkeypatch, between(), lambda svc: seen.append(
            (svc.devices["battery"].mode.value, svc.alerts.active()))) == []
    [(mode, [alert])] = seen
    assert mode == "storage" and (alert["key"], alert["tier"]) == (
        "kept_options_unread", "warning")
    assert "x.db.safety cannot be read" in caplog.text
    assert not (tmp_path / "x.db.safety").exists()
    seen.clear()
    await asyncio.to_thread(run_once, tmp_path, monkeypatch, between(),
                            lambda svc: seen.append(svc.alerts.active()))
    assert seen == [[]]


@pytest.mark.parametrize("mode", ["travel", "storage"])
async def test_the_warning_about_unread_options_ends_when_the_mode_is_set(
        filed, tmp_path, monkeypatch, mode):  # noqa: F811
    """Also to the one that is in force: then the owner has looked at it."""
    s = await filed()
    s.svc.set_option("battery", "mode", "storage")
    s.svc.kept_options_unread()
    api = ControlApi(s.svc, s.store, s.path, wall=s.clock.wall, mono=s.clock.mono)

    def alerts():
        return [a["key"] for a in s.svc.alerts.active()]

    s.svc.set_option("battery", "low_soc", 31)
    assert alerts() == ["kept_options_unread"]
    with pytest.raises(ApiError, match="already"):
        await api.propose("battery", "low_soc", 31)
    change = await api.propose("battery", "mode", mode)
    assert (await api.apply(change["change_id"]))["result"] == "applied"
    assert alerts() == [] and s.bat.mode.value == mode
    with pytest.raises(ApiError, match="already"):
        await api.propose("battery", "mode", mode)


def test_the_warning_is_there_without_a_battery_that_has_a_mode(tmp_path, monkeypatch):
    """Then only the end of the run ends it."""
    (tmp_path / "x.db.safety").write_bytes(b"")
    seen = []

    def look(svc):
        seen.append(svc.alerts.active())

    def during(svc):
        look(svc)
        svc.set_option("battery", "alert.soc_low", 26)
        look(svc)

    battery = warm()
    battery.controls_charge = False
    run_once(tmp_path, monkeypatch, battery, during)
    [first], [second] = seen
    assert first["key"] == "kept_options_unread" and second == first
    assert "check the options" in first["message"] and "mode" not in first["message"]
    run_once(tmp_path, monkeypatch, battery, look)
    assert seen[2] == []


def test_the_warning_stays_until_the_mode_of_each_battery_is_set(tmp_path, monkeypatch):
    (tmp_path / "x.db.safety").write_bytes(b"")
    seen, unsure = [], []

    def during(svc):
        for name in ("house", "trailer"):
            seen.append([a["key"] for a in svc.alerts.active()])
            svc.set_option(name, "mode", "travel")
            devices = ControlApi(svc, svc._store, "x.db").status()["devices"]
            unsure.append([d["mode_unsure"] for d in devices.values()])
        seen.append(svc.alerts.active())

    run_two(tmp_path, monkeypatch, {"house": warm(), "trailer": warm()}, during=during)
    assert seen == [["kept_options_unread"], ["kept_options_unread"], []]
    assert unsure == [[False, True], [False, False]]


def test_a_second_file_that_cannot_be_read_counts_too(tmp_path, monkeypatch):
    path = tmp_path / "x.db.safety"
    warm_database(tmp_path)
    for text in (b"", b""):
        path.write_bytes(text)
        assert run_once(tmp_path, monkeypatch, between()) == []
        assert run_once(tmp_path, monkeypatch, cold(2.0)) == [True]
    kept(tmp_path)

    def fails(self):
        raise OSError("I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(safety.Path, "read_bytes", fails)
        assert run_once(tmp_path, patch, between()) == []


# --- when the file goes ------------------------------------------------------------------------

def watch_removal(patch, folder, keys):
    """What another process reads in the database just before the file is removed."""
    found, real = [], safety.Sidecar._unlink

    def unlink(self):
        found.append({"file": json.loads(self.path.read_bytes())["id"],
                      **{key: state_of(folder, key) for key in keys}})
        return real(self)

    patch.setattr(safety.Sidecar, "_unlink", unlink)
    return found


def test_a_start_removes_the_file_after_its_content_is_in_the_database(tmp_path, monkeypatch):
    warm_database(tmp_path)
    kept(tmp_path)
    found = watch_removal(monkeypatch, tmp_path, ("cold_seen", "options", "safety_done"))
    run_once(tmp_path, monkeypatch, between())
    assert found == [{"file": "a", "cold_seen": "unknown", "safety_done": "a",
                      "options": json.dumps({"battery": {"mode": "travel"}})}]


def test_a_start_that_cannot_write_the_database_leaves_the_file(tmp_path, monkeypatch, no_wait):
    warm_database(tmp_path)
    path = kept(tmp_path)
    removed = []

    def fails(self, *_args, _real=Store.put, **_kwargs):
        if self.in_memory:
            return _real(self, *_args, **_kwargs)
        raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(safety.Sidecar, "_unlink", lambda self: removed.append(1))
    with monkeypatch.context() as patch:
        patch.setattr(Store, "put", fails)
        patch.setattr(Store, "add_rows_of", fails)
        run_once(tmp_path, patch, cold(), lambda svc: svc.set_option("battery", "low_soc", 44))
    assert removed == [] and path.exists()


async def test_the_run_removes_the_file_after_its_facts_are_in_the_database(
        broken, monkeypatch):  # noqa: F811
    s = await broken()
    notice(s)
    s.battery._script._items = [replace(bat(45, on=False, temp=-1.0), ts=s.clock.wall())]
    ids, real = [], safety.Sidecar.write
    monkeypatch.setattr(safety.Sidecar, "write", lambda self, facts: (
        ids.append(real(self, facts)), ids[-1])[1])
    found = watch_removal(monkeypatch, s.folder, ("controller", "options", "safety_done"))
    await s.keeper.round()
    s.svc.set_option("battery", "mode", "storage")
    await s.polls()
    assert not s.store.in_memory and len(ids) == 1
    [seen] = found
    assert seen["file"] == seen["safety_done"] == ids[0]
    assert json.loads(seen["controller"])["cold_latched"] == "0"  # of the poll before


@pytest.mark.parametrize("at", ["start", "run"])
def test_a_file_that_could_not_be_removed_gives_no_options_again(
        tmp_path, monkeypatch, no_wait, at):
    """A newer mode is in the database by then. The cold side stays careful."""
    warm_database(tmp_path)
    path = tmp_path / "x.db.safety"

    def fails(self):
        raise OSError("not permitted")

    with monkeypatch.context() as patch:
        patch.setattr(safety.Sidecar, "_unlink", fails)
        if at == "start":
            kept(tmp_path)
            run_once(tmp_path, patch, warm(),
                     lambda svc: svc.set_option("battery", "mode", "storage"))
        else:
            with monkeypatch.context() as away:
                cannot_open(away)
                run_once(tmp_path, away, warm(),
                         lambda svc: svc.set_option("battery", "mode", "travel"))
                left = path.read_bytes()
                run_until_it_opens(tmp_path, away, warm())
                assert path.read_bytes() != left
    assert path.exists()
    saved = Store(str(tmp_path / "x.db"))
    saved.set_state("options", json.dumps({"battery": {"mode": "storage"}}))
    saved.close()
    modes = []
    assert run_once(tmp_path, monkeypatch, between(), lambda svc: modes.append(
        svc.devices["battery"].mode.value)) == []
    assert modes == ["storage"] and not path.exists()


async def test_a_file_that_was_not_removed_gives_no_options_after_damage_either(
        tmp_path, monkeypatch):
    warm_database(tmp_path)
    path = kept(tmp_path)
    left = path.read_bytes()
    assert await start(tmp_path, monkeypatch) == ([], ["travel"])
    path.write_bytes(left)
    saved = Store(str(tmp_path / "x.db"))
    saved.set_state("options", json.dumps({"battery": {"mode": "storage"}}))
    saved.add_battery("battery", replace(bat(), details={"x": "NEWEST"}))
    saved.close()
    lose_page(tmp_path / "x.db", "NEWEST")
    battery = between()
    mode, _ = await asyncio.to_thread(run_until_replaced, tmp_path, monkeypatch, battery)
    assert (mode, battery.writes) == ("storage", [])


def test_changes_taken_over_before_do_not_hide_those_of_a_backup(tmp_path, monkeypatch):
    """The file could not be removed, and the options in the damaged database are gone."""
    make_backup(tmp_path, {"battery": {"mode": "travel"}})
    saved = Store(str(tmp_path / "x.db"))
    saved.set_state("safety_done", "a")
    saved.add_battery("battery", replace(bat(), details={"x": "NEWEST"}))
    saved.close()
    lose_page(tmp_path / "x.db", "NEWEST")
    kept(tmp_path, options=None, changes={"battery": {"mode": "storage"}})
    salvaged, real = [], backup.salvage

    def partly(path):
        salvaged.append(replace(real(path), state_complete=False))
        return salvaged[-1]

    monkeypatch.setattr(backup, "salvage", partly)
    mode, _ = run_until_replaced(tmp_path, monkeypatch, between())
    assert salvaged[0].state["safety_done"] == "a" and mode == "travel"


@pytest.mark.parametrize("content", [GARBAGE, b""])
async def test_the_kept_options_with_a_damaged_database(tmp_path, monkeypatch, content):
    (tmp_path / "x.db").write_bytes(content)
    kept(tmp_path)
    mode, _ = await asyncio.to_thread(run_until_replaced, tmp_path, monkeypatch, between())
    assert mode == "travel" and not (tmp_path / "x.db.safety").exists()
    assert await start(tmp_path, monkeypatch) == ([], ["travel"])


@pytest.mark.parametrize("removed", [True, False])
async def test_restore_by_hand_ends_the_kept_options(tmp_path, monkeypatch, removed):
    """The owner chose the backup, with its mode; the cold state is unknown then."""
    warm_database(tmp_path)
    make_backup(tmp_path, {"battery": {"mode": "storage"}})
    path = kept(tmp_path)

    def fails(self):
        raise OSError("read-only")

    with monkeypatch.context() as patch:
        if not removed:
            patch.setattr(safety.Sidecar, "_unlink", fails)
        assert cli.main(["restore", "--config", write_config(tmp_path)]) == 0
    assert path.exists() != removed
    assert await start(tmp_path, monkeypatch) == ([], ["storage"])


# --- runs without the database -----------------------------------------------------------------

@pytest.mark.parametrize("last", ["no database", "good old database", "garbage"])
def test_a_file_from_a_warm_run_when_nothing_can_be_written_later(
        tmp_path, monkeypatch, no_wait, last):
    """The next run sees a cold cell and can tell nobody."""
    warm_database(tmp_path)
    with monkeypatch.context() as patch:
        cannot_open(patch)
        run_once(tmp_path, patch, warm())
        cannot_keep(patch)
        latched = []
        run_once(tmp_path, patch, cold(), lambda svc: latched.append(
            svc.batteries[0].controller.cold_latched))
        assert latched == [True]
        if last == "no database":
            assert run_once(tmp_path, patch, between()) == []
    if last == "garbage":
        (tmp_path / "x.db").write_bytes(GARBAGE)
    assert run_once(tmp_path, monkeypatch, between()) == []


def test_a_card_that_fails_within_a_run_after_the_file_was_written(
        tmp_path, monkeypatch, no_wait):
    warm_database(tmp_path)
    battery = warm()

    def fails(svc):
        cannot_keep(patch)
        svc.set_option("battery", "mode", "travel")
        alerts.extend(a for a in svc.alerts.active() if a["key"] == "state_not_kept")
        battery._script._items = [bat(45, on=False, temp=-1.0)]

    alerts = []
    with monkeypatch.context() as patch:
        cannot_open(patch)
        run_once(tmp_path, patch, battery, fails)
    assert len(alerts) == 1 and "may not survive a restart" in alerts[0]["message"]
    modes = []
    assert run_once(tmp_path, monkeypatch, between(), lambda svc: modes.append(
        svc.devices["battery"].mode.value)) == []
    assert modes == ["storage"]  # only the change is lost


def test_an_older_file_goes_too_when_the_database_returns(tmp_path, monkeypatch, no_wait):
    """This run could not write one of its own. The older one still counts until then."""
    warm_database(tmp_path)
    path = kept(tmp_path)
    seen = []
    with monkeypatch.context() as away:
        cannot_open(away)
        cannot_keep(away)
        run_until_it_opens(tmp_path, away, warm(), lambda svc: seen.extend(
            a["message"] for a in svc.alerts.active() if a["key"] == "state_not_kept"))
    assert len(seen) == 1 and "may not survive" in seen[0] and "was cold" not in seen[0]
    assert not path.exists()


@pytest.mark.parametrize("known", [True, False])
def test_runs_without_the_database_one_after_the_other(tmp_path, monkeypatch, no_wait, known):
    """The card can only be read for two runs, then it works again."""
    warm_database(tmp_path)
    if known:
        kept(tmp_path)
    with monkeypatch.context() as patch:
        cannot_open(patch)
        run_once(tmp_path, patch, cold(),
                 lambda svc: svc.set_option("battery", "low_soc", 44))
        modes = []
        away = FakeBattery([bat(45, on=False, temp=1.0)], limit_failures=1000)
        run_once(tmp_path, patch, away, lambda svc: modes.append(
            (svc.devices["battery"].mode.value, svc.devices["battery"].control.low_soc)))
        assert modes == [("travel" if known else "storage", 44)]
    assert run_once(tmp_path, monkeypatch, between()) == []
    options = json.loads(state_of(tmp_path, "options"))["battery"]
    assert options == {"mode": "travel" if known else "storage", "low_soc": 44}


@pytest.mark.parametrize("what", ["cold cell", "refusal"])
def test_a_run_that_knows_nothing_does_not_end_what_the_database_knows(
        tmp_path, monkeypatch, no_wait, what):
    """It has neither the database nor the limits of the battery."""
    saved = Store(str(tmp_path / "x.db"))
    saved.put({"cold_seen": "-1"} if what == "cold cell" else {
        "controller": json.dumps({"cold_latched": "0"}), "limits": LIMITS,
        "limits_refused": LIMITS})
    saved.close()
    with monkeypatch.context() as patch:
        cannot_open(patch)
        run_once(tmp_path, patch, warm(limit_failures=1000))
    assert (tmp_path / "x.db.safety").exists()
    if what == "cold cell":
        assert run_once(tmp_path, monkeypatch, between()) == []
    else:
        run_once(tmp_path, monkeypatch, warm(limit_failures=1000))
        assert json.loads(state_of(tmp_path, "limits_refused")) == json.loads(LIMITS)


def run_two(folder, monkeypatch, batteries, returns=None, how=None, replaced=False,
            during=None):
    """`bluepowmon run` with one poll of two batteries. returns: a patch to undo after it, so
    that the end of the run finds the database again. how: the trailer is "removed" from the
    config or "disabled" there. replaced: wait for the repair of a damaged database."""
    path = folder / "two.toml"
    trailer = '[batteries.trailer]\naddress = "AA:BB:CC:DD:EE:02"\n'
    text = (f'db_path = "{(folder / "x.db").as_posix()}"\n'
                    '[control]\nmode = "storage"\nallow_writes = true\n'
                    '[batteries.house]\naddress = "AA:BB:CC:DD:EE:01"\n'
                    f'{trailer}[mcp]\nenabled = false\n[web]\nenabled = false\n')
    path.write_text(text.replace(trailer, {
        None: trailer, "removed": "", "disabled": f"{trailer}enabled = false\n"}[how]))

    async def run(self, stop):
        await self.poll_once()
        if during is not None:
            during(self)
        async with asyncio.timeout(20):
            while replaced and returns is None and self.database_error is not None:
                await asyncio.sleep(0.001)
        if returns is not None:
            returns.undo()

    with monkeypatch.context() as patch:
        patch.setattr(cli, "build_drivers", lambda cfg, *_: batteries)
        patch.setattr(service.Service, "run", run)
        assert cli.main(["run", "--config", str(path)]) == 0


@pytest.mark.parametrize("name, other", [("house", "trailer"), ("trailer", "house")])
@pytest.mark.parametrize("known", ["-1", "unknown", "refused"])
def test_two_batteries_when_the_database_returns(
        tmp_path, monkeypatch, no_wait, name, other, known):
    """What the database knows of one is not lost while the other takes over its own."""
    saved = Store(str(tmp_path / "x.db"))
    state = {f"cold_seen:{name}": "-1" if known == "refused" else known}
    if known == "refused":
        state |= {f"controller:{name}": json.dumps({"cold_latched": "0", "mode": "storage"}),
                  f"limits:{name}": LIMITS, f"limits_refused:{name}": LIMITS}
    saved.put({**state, f"cold_seen:{other}": "none"})
    saved.close()
    with monkeypatch.context() as patch:
        cannot_open(patch)
        run_two(tmp_path, monkeypatch, {other: warm(), name: warm(limit_failures=1000)}, patch)
    assert not (tmp_path / "x.db.safety").exists()
    # the more careful of the two: without the database it was not known
    assert state_of(tmp_path, f"cold_seen:{name}") in ("-1", "unknown")
    if known == "refused":
        assert json.loads(state_of(tmp_path, f"limits_refused:{name}")) == json.loads(LIMITS)
    battery = between()
    run_two(tmp_path, monkeypatch, {other: warm(), name: battery})
    assert battery.writes == []


@pytest.mark.parametrize("name, other", [("house", "trailer"), ("trailer", "house")])
def test_the_file_stays_until_both_batteries_have_taken_over(
        tmp_path, monkeypatch, no_wait, name, other):
    warm_database(tmp_path)
    seen, real = [], monitor.BatteryMonitor.adopt_saved

    def adopt(self):
        seen.append((tmp_path / "x.db.safety").exists())
        real(self)
        seen.append((tmp_path / "x.db.safety").exists())

    monkeypatch.setattr(monitor.BatteryMonitor, "adopt_saved", adopt)
    with monkeypatch.context() as patch:
        cannot_open(patch)
        run_two(tmp_path, monkeypatch, {other: warm(), name: cold()}, patch)
    assert seen == [True] * 4 and not (tmp_path / "x.db.safety").exists()
    assert json.loads(state_of(tmp_path, f"controller:{name}"))["cold_latched"] == "1"


# --- a run whose database is open but takes nothing ----------------------------------------------

def full(self, *_args, **_kwargs):
    raise sqlite3.OperationalError("database or disk is full")


def count_writes(monkeypatch):
    writes, real = [], safety.Sidecar.write

    def write(self, facts):
        writes.append(facts)
        return real(self, facts)

    monkeypatch.setattr(safety.Sidecar, "write", write)
    return writes


async def test_a_database_that_cannot_be_written_any_more(filed, tmp_path, monkeypatch):  # noqa: F811
    """It is open, so nobody goes on in memory; the next start must be careful all the same."""
    s = await filed()
    await s.polls()
    path, cut = s.folder / "x.db.safety", tmp_path / "cut"
    writes = count_writes(monkeypatch)
    with monkeypatch.context() as patch:
        for name in ("set_state", "put", "add_battery"):
            patch.setattr(Store, name, full)
        s.battery._script._items = [bat(45, on=False, temp=-1.0)]
        await s.polls()
        assert s.bat.controller.cold_latched and path.exists()
        for i in range(50):
            s.battery._script._items = [bat(45 + i % 9, on=False, temp=20.0 - i % 25)]
            await s.polls()
        assert len(writes) == 1
        copy_files(s.folder, cut)
        s.battery._script._items = [bat(45, on=False, temp=-1.0)]
    await s.polls()
    assert path.exists()
    s.svc.keep_safe(again=True)  # as the keeper does at each round
    assert not path.exists()
    assert json.loads(s.saved("controller"))["cold_latched"] == "1"
    assert (await start(cut, monkeypatch))[0] == []


async def test_a_file_that_must_stay_is_kept_up_to_date(filed, monkeypatch, caplog):  # noqa: F811
    """The database takes the states again, but not the end of the file."""
    s = await filed()
    await s.polls()
    path = s.folder / "x.db.safety"
    with monkeypatch.context() as patch:
        patch.setattr(Store, "set_state", full)
        s.battery._script._items = [bat(5, on=True, temp=-1.0)]
        await s.polls()
    writes, tries = count_writes(monkeypatch), []
    with monkeypatch.context() as patch:
        patch.setattr(Store, "put", lambda *a, **k: (tries.append(1), full(*a)))
        await s.polls(20)
        assert tries == [] and writes == []  # not at each poll
        s.svc.set_option("battery", "mode", "storage")
        assert json.loads(path.read_bytes())["options"] == {"battery": {"mode": "storage"}}
        await s.keeper.round()
        await s.polls(5)
        await s.keeper.round()
        assert len(tries) == 2 and len(writes) == 1
        assert caplog.text.count("stays there") == 1
    await s.keeper.round()
    assert not path.exists()


async def test_a_write_that_failed_is_not_taken_for_done(filed, monkeypatch):  # noqa: F811
    s = await filed()
    await s.polls()
    path = s.folder / "x.db.safety"

    def alerts():
        return [a["key"] for a in s.svc.alerts.active()]

    with monkeypatch.context() as patch:
        patch.setattr(Store, "set_state", full)
        s.battery._script._items = [bat(5, on=True, temp=-1.0)]
        await s.polls()
    with monkeypatch.context() as patch:
        patch.setattr(Store, "put", full)
        with monkeypatch.context() as both:
            cannot_keep(both)
            s.svc.set_option("battery", "mode", "storage")
            assert alerts() == ["state_not_kept"]
            await s.polls(3)
            assert alerts() == ["state_not_kept"]
        assert json.loads(path.read_bytes())["options"] == {}
        await s.keeper.round()
        assert alerts() == []
        assert json.loads(path.read_bytes())["options"] == {"battery": {"mode": "storage"}}


async def test_each_time_that_the_database_takes_nothing_the_file_is_written(
        filed, monkeypatch):  # noqa: F811
    """Also after a time in which that failed."""
    s = await filed()
    await s.polls()
    path = s.folder / "x.db.safety"
    for keeps, temp in ((False, -1.0), (True, 20.0), (True, -1.0)):
        with monkeypatch.context() as patch:
            patch.setattr(Store, "set_state", full)
            if not keeps:
                cannot_keep(patch)
            s.battery._script._items = [bat(45, on=False, temp=temp)]
            s.passes(7200)
            await s.polls(2)
            s.passes(7200)
            await s.polls(2)
            assert path.exists() == keeps
        await s.polls()
        await s.keeper.round()
        assert not path.exists() and [
            a for a in s.svc.alerts.active() if a["key"] != "backup_failed"] == []


# --- what decides whether the file is needed: each of these alone ------------------------------

def refuses(patch, *keys):
    """The open database does not take these states."""
    real, both = Store.set_state, Store.set_cold_state

    def set_state(self, key, value, **kwargs):
        if key in keys:
            raise sqlite3.OperationalError("database or disk is full")
        return real(self, key, value, **kwargs)

    def set_cold_state(self, *rows):
        if {key for key, _ in rows} & set(keys):
            raise sqlite3.OperationalError("database or disk is full")
        return both(self, *rows)

    patch.setattr(Store, "set_state", set_state)
    patch.setattr(Store, "set_cold_state", set_cold_state)


@pytest.mark.parametrize("key, battery", [
    ("cold_seen", FakeBattery([bat(45, on=False, temp=-1.0)], limit_failures=1000)),
    ("limits", FakeBattery([bat(45, on=False, temp=10.0)], limits=ColdLimits(5.0, 8.0))),
    ("limits_refused", FakeBattery([bat(45, on=False, temp=10.0)],
                                   limits=ColdLimits(95.0, 99.0))),
])
def test_one_state_of_the_cold_rule_that_the_database_refuses(
        tmp_path, monkeypatch, key, battery):
    if key == "cold_seen":
        Store(str(tmp_path / "x.db")).close()
    else:
        warm_database(tmp_path, options=None)
    with monkeypatch.context() as patch:
        refuses(patch, key)
        # nor at the end of the run
        patch.setattr(keeper.Keeper, "last_try", lambda self: asyncio.sleep(0))
        run_once(tmp_path, patch, battery)
    assert (tmp_path / "x.db.safety").exists()
    away = cold(20.0) if key != "cold_seen" else between()
    if key != "cold_seen":
        away._limit_failures = 1000
    assert run_once(tmp_path, monkeypatch, away) == []


async def test_options_that_the_database_refuses(filed, monkeypatch):  # noqa: F811
    s = await filed()
    s.svc.set_option("battery", "charging", "off")
    await s.polls()
    with monkeypatch.context() as patch:
        refuses(patch, "options")
        s.battery._script._items = [bat(5, on=True, temp=20.0)]
        await s.polls()
        assert s.bat.charging == "auto" and s.bat.options_unsaved
        assert not s.bat.safety_unsaved
        text = json.loads((s.folder / "x.db.safety").read_bytes())
        assert text["options"] == {}


async def test_saved_options_that_are_not_in_force_yet(system, monkeypatch):  # noqa: F811
    """The file has the changes until the saved ones have been read too."""
    s = system(warm(), state={"options": {"battery": {"mode": "storage", "low_soc": 40}}})
    path = s.folder.parent / "beside.safety"
    s.svc.set_option("battery", "high_soc", 70)
    real, failures = Store.get_state, [2]

    def get_state(self, key):
        if key == "options" and failures[0] and not self.in_memory:
            failures[0] -= 1
            raise sqlite3.OperationalError("disk I/O error")
        return real(self, key)

    monkeypatch.setattr(Store, "get_state", get_state)
    await s.back()
    assert s.svc.saved_options_due and not s.bat.options_unsaved and path.exists()
    await s.keeper.round()
    await s.keeper.round()
    assert s.bat.mode.value == "storage" and not path.exists()


# --- a battery that is not in the config for one start -----------------------------------------

@pytest.mark.parametrize("middle", ["good", "damaged", "damaged, only in the backup",
                                    "opens later"])
@pytest.mark.parametrize("known", ["controller", "limits", "cold_seen", "nothing"])
@pytest.mark.parametrize("how", ["removed", "disabled"])
def test_a_battery_that_is_away_for_one_start_stays_cold(
        tmp_path, monkeypatch, no_wait, middle, known, how):
    """A run without the database has seen it cold; the next start ends the file."""
    away_for_one_start(tmp_path, monkeypatch, middle, known, how)


@pytest.mark.parametrize("middle", ["good", "damaged", "damaged, only in the backup",
                                    "opens later"])
@pytest.mark.parametrize("known", ["controller", "limits", "cold_seen"])
def test_a_battery_that_is_away_when_the_file_cannot_be_read(
        tmp_path, monkeypatch, no_wait, middle, known):
    """Then only the states in the database tell that there is such a battery."""
    away_for_one_start(tmp_path, monkeypatch, middle, known, "removed", unreadable=True)


def test_a_battery_that_is_away_for_two_starts(tmp_path, monkeypatch, no_wait):
    """The first of them has no database either, and writes the file again."""
    warm_database(tmp_path)
    with monkeypatch.context() as patch:
        cannot_open(patch)
        run_two(tmp_path, monkeypatch, {"house": warm(), "trailer": cold()})
        run_two(tmp_path, monkeypatch, {"house": warm()}, how="removed",
                during=lambda svc: svc.set_option("house", "mode", "travel"))
    run_two(tmp_path, monkeypatch, {"house": warm()}, how="removed")
    assert not (tmp_path / "x.db.safety").exists()
    battery = between()
    run_two(tmp_path, monkeypatch, {"house": warm(), "trailer": battery})
    assert battery.writes == []


def away_for_one_start(tmp_path, monkeypatch, middle, known, how, unreadable=False):
    warm_state = {"controller": json.dumps({"cold_latched": "0", "mode": "storage"}),
                  "limits": LIMITS, "cold_seen": "none"}
    rows = {f"{key}:trailer": text for key, text in warm_state.items()
            if key == known or (known == "controller" and not unreadable)}
    saved = Store(str(tmp_path / "x.db"))
    saved.put({**rows, **{f"{key}:house": text for key, text in warm_state.items()}})
    saved.add_battery("house", replace(bat(), details={"x": "NEWEST"}))
    saved.close()
    if "backup" in middle:
        backup.make(str(tmp_path / "x.db"), tmp_path / "backups", 1.8e9, lambda: False)
    with monkeypatch.context() as patch:
        cannot_open(patch)
        run_two(tmp_path, monkeypatch, {"house": warm(), "trailer": cold()})
    if unreadable:
        (tmp_path / "x.db.safety").write_bytes(b"{")
    if middle.startswith("damaged"):
        lose_page(tmp_path / "x.db", "NEWEST")
        if "backup" in middle:
            real = backup.salvage
            monkeypatch.setattr(backup, "salvage", lambda path: replace(
                real(path), state={}, state_complete=False))
    with monkeypatch.context() as patch:
        if middle == "opens later":
            cannot_open(patch)
        run_two(tmp_path, monkeypatch, {"house": warm()}, how=how, replaced=True,
                returns=patch if middle == "opens later" else None)
    assert not (tmp_path / "x.db.safety").exists()
    assert state_of(tmp_path, "limits:trailer") is None
    battery = between()
    run_two(tmp_path, monkeypatch, {"house": warm(), "trailer": battery})
    assert battery.writes == []


@pytest.mark.parametrize("found", [True, False])
async def test_a_battery_that_is_not_in_the_config_when_the_database_breaks(
        broken, monkeypatch, found):  # noqa: F811
    """Its state in the damaged file is not believed, nor that in the backup."""
    if not found:  # only the backup tells that there is such a battery
        real = backup.salvage
        monkeypatch.setattr(backup, "salvage", lambda path: replace(
            real(path), state={}, state_complete=False))
    rows = {"controller:gone": json.dumps({"cold_latched": "0"}), "limits:gone": LIMITS,
            "cold_seen:gone": "none"}
    s = await broken(before=lambda s: s.store.put(rows))
    notice(s)
    await s.keeper.round()
    assert not s.store.in_memory and s.saved("cold_seen:gone") == "unknown"
    # those that were in use until the damage hold, those of a backup do not
    assert s.saved("limits:gone") == (LIMITS if found else None)


def test_a_battery_that_only_the_file_names_is_in_the_new_database_at_once(
        tmp_path, monkeypatch, no_wait):
    """The process can end right after the damaged one was replaced."""
    warm_database(tmp_path)
    saved = Store(str(tmp_path / "x.db"))
    saved.add_battery("house", replace(bat(), details={"x": "NEWEST"}))
    saved.close()
    with monkeypatch.context() as patch:
        cannot_open(patch)
        run_two(tmp_path, monkeypatch, {"house": warm(), "trailer": cold()})
    lose_page(tmp_path / "x.db", "NEWEST")
    seen, real = [], backup.restore

    def restore(*args, **kwargs):
        aside = real(*args, **kwargs)
        seen.append(state_of(tmp_path, "cold_seen:trailer"))
        return aside

    monkeypatch.setattr(backup, "restore", restore)
    run_two(tmp_path, monkeypatch, {"house": warm()}, how="removed", replaced=True)
    assert seen == ["unknown"]


# --- a battery about which nothing at all is saved ----------------------------------------------

def world_new(folder, patch):
    """A brand-new install."""


def world_restart(folder, patch):
    """A restart with everything saved. The latch of the run before is in it."""
    run_two(folder, patch, {"house": warm(), "trailer": cold()})


def world_unreadable_file(folder, patch):
    """The file cannot be read, the battery is not in it, and the database has no rows."""
    run_two(folder, patch, {"house": warm()}, how="removed")
    (folder / "x.db.safety").write_bytes(b"{")


def world_file_without_it(folder, patch):
    """The file can be read, and the start that ends it does not have the battery."""
    run_two(folder, patch, {"house": warm()}, how="removed")
    (folder / "x.db.safety").write_text(json.dumps(
        {"id": "a", "options": {}, "changes": {}, "batteries": ["cold_seen:house"]}))
    run_two(folder, patch, {"house": warm()}, how="removed")


def world_backup_from_before(folder, patch):
    """`bluepowmon restore` from a backup that does not have the battery, by a config file that
    does not have it either at that moment."""
    run_two(folder, patch, {"house": warm()}, how="removed")
    backup.make(str(folder / "x.db"), folder / "backups", 1.8e9, lambda: False)
    run_two(folder, patch, {"house": warm(), "trailer": cold()})
    run_two(folder, patch, {"house": warm()}, how="removed")
    assert cli.main(["restore", "--config", str(folder / "two.toml")]) == 0


def world_renamed(folder, patch):
    """The section of the battery had another name."""
    run_two(folder, patch, {"house": warm(), "trailer": cold()})
    db = sqlite3.connect(folder / "x.db")
    db.execute("UPDATE state SET key = replace(key, ':trailer', ':before')")
    db.commit()
    db.close()


def world_lost_database(folder, patch):
    """The database is gone, and there is the file."""
    run_two(folder, patch, {"house": warm(), "trailer": cold()})
    for path in folder.glob("x.db*"):
        path.unlink()
    kept(folder, options={}, batteries=["cold_seen:house"])


@pytest.mark.parametrize("world", [
    world_new, world_restart, world_unreadable_file, world_file_without_it,
    world_backup_from_before, world_renamed, world_lost_database])
def test_no_battery_is_charged_between_trip_and_recover_whatever_is_lost(
        tmp_path, monkeypatch, world):
    """And a warm one is, after its first good reading."""
    real = service.Service.poll_once
    for temp, polls, expected in (
            (1.0, 5, []), (1.9, 5, []), (None, 5, []), (2.0, 1, [True]), (20.0, 1, [True])):
        folder = tmp_path / str(temp)
        folder.mkdir()
        with monkeypatch.context() as patch:
            world(folder, patch)
        battery = FakeBattery([bat(45, on=False, temp=temp)])
        after = []

        def during(svc, after=after, battery=battery, polls=polls):
            after.append(list(battery.writes))

        async def several(self, polls=polls):
            for _ in range(polls):
                await real(self)

        with monkeypatch.context() as patch:
            patch.setattr(service.Service, "poll_once", several)
            run_two(folder, patch, {"house": warm(), "trailer": battery}, during=during)
        print("TABLE", world.__name__, temp, polls, "polls:", after[0], "whole run:",
              battery.writes)
        assert after == [expected] and battery.writes[:1] == expected
        assert expected or battery.writes == []  # nor at the end


@pytest.mark.parametrize("new", [True, False], ids=["new install", "new battery"])
def test_the_status_says_what_a_battery_waits_for_about_which_nothing_is_saved(
        tmp_path, monkeypatch, no_wait, new):
    seen = []

    def look(svc):
        device = ControlApi(svc, svc._store, "x.db").status()["devices"]["battery"]
        seen.append(device["decision"]["reason"])

    first = ("held back until the first reading at or above the battery's recover temperature "
             "(2 C), because nothing is saved about this battery yet")
    cool = tmp_path / "cool"
    if not new:
        Store(str(tmp_path / "x.db")).close()
    assert run_once(tmp_path, monkeypatch, between(), look) == []
    assert first in seen[0]
    # afterwards the latch is saved, as that of any cold battery
    assert run_once(tmp_path, monkeypatch, between(), look) == []
    assert "held back because the cells are too cold" in seen[1] and first not in seen[1]
    cool.mkdir()
    run_once(cool, monkeypatch, FakeBattery([bat(45, on=False, temp=2.0)]), look)
    assert "held back" not in seen[2]
    with monkeypatch.context() as patch:  # then it is not known what is saved
        cannot_open(patch)
        run_once(cool, patch, between(), look)
    assert "held back because the cells are too cold" in seen[3] and first not in seen[3]


# --- the latch and the command -----------------------------------------------------------------

@pytest.mark.parametrize("database", ["good", "refuses", "away"])
async def test_the_latch_is_saved_before_a_command_is_sent(
        filed, broken, tmp_path, monkeypatch, database):  # noqa: F811
    """The send can take 45 s, and the process can end in it."""
    s = await (broken() if database == "away" else filed())
    s.battery._script._items = [bat(90, on=True, temp=20.0)]
    await s.polls(2)
    s.svc.set_option("battery", "mode", "storage")  # so "off" is wanted at the next poll
    if database == "away":
        notice(s)

        def fails(*_args):
            raise OSError("no space")

        monkeypatch.setattr(backup, "check_space", fails)
        await s.keeper.round()
        assert s.store.in_memory
    writes, real, sending = [], Store.set_state, asyncio.Event()

    def set_state(self, key, value, **kwargs):
        writes.append((key, kwargs.get("durable")))
        if database == "refuses":
            full(self)
        return real(self, key, value, **kwargs)

    async def never(on):
        assert not on and s.bat.controller.cold_latched
        sending.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(Store, "set_state", set_state)
    monkeypatch.setattr(s.battery, "set_charge_mos", never)
    s.battery._script._items = [replace(bat(90, on=True, temp=-1.0), ts=s.clock.wall())]
    poll = asyncio.create_task(s.svc.poll_once())
    try:
        await begun(sending)
        cut = tmp_path / "cut"
        copy_files(s.folder, cut)
    finally:
        poll.cancel()
        await asyncio.gather(poll, return_exceptions=True)
    monkeypatch.undo()
    if database == "away":
        make_readable(cut)
    assert (await start(cut, monkeypatch))[0] == []
    assert writes[0] == ("controller", True)


def make_readable(folder):
    """The damage is not what matters here: the state in the file, which says "warm"."""
    state = backup.salvage(folder / "x.db").state
    for end in ("", "-wal", "-shm"):
        (folder / f"x.db{end}").unlink(missing_ok=True)
    saved = Store(str(folder / "x.db"))
    saved.put(state)
    saved.close()


async def test_a_command_without_a_new_latch_writes_nothing_before_it(filed, monkeypatch):  # noqa: F811
    s = await filed()
    s.battery._script._items = [bat(90, on=True, temp=-1.0)]
    await s.polls(2)
    s.svc.set_option("battery", "mode", "storage")
    writes, sent, real = [], [], Store.set_state
    monkeypatch.setattr(Store, "set_state", lambda self, key, *a, **k: (
        writes.append(key), real(self, key, *a, **k))[1])

    async def send(on):
        sent.append((on, list(writes)))

    monkeypatch.setattr(s.battery, "set_charge_mos", send)
    s.battery._script._items = [bat(90, on=True, temp=-1.0)]
    await s.polls()
    assert sent == [(False, [])]


async def test_a_latch_of_the_last_reading_is_saved_at_the_end(filed, tmp_path, monkeypatch):  # noqa: F811
    """The reading at the shutdown is the first cold one."""
    s = await filed()
    s.svc.set_option("battery", "mode", "storage")
    s.battery._script._items = [bat(45, on=False, temp=20.0)]
    await s.polls()
    s.battery.writes.clear()
    s.battery._charge_on = None
    s.battery._script._items = [bat(45, on=False, temp=-1.0)]
    await s.bat.shutdown()  # nothing after this is needed
    copy_files(s.folder, tmp_path / "cut")
    assert s.battery.writes == []
    assert (await start(tmp_path / "cut", monkeypatch))[0] == []


# --- a file that cannot be removed ---------------------------------------------------------------

def cannot_remove(patch):
    def fails(self):
        raise PermissionError("not permitted")

    patch.setattr(safety.Sidecar, "_unlink", fails)


def test_an_old_mode_does_not_come_back_from_a_file_that_could_not_be_removed(
        tmp_path, monkeypatch, no_wait):
    warm_database(tmp_path)
    seen = []

    def look(svc):
        seen.append((svc.batteries[0].mode.value, {a["key"] for a in svc.alerts.active()}))

    with monkeypatch.context() as stuck:
        cannot_remove(stuck)
        with monkeypatch.context() as patch:
            cannot_open(patch)
            run_once(tmp_path, patch, warm(),
                     lambda svc: svc.set_option("battery", "mode", "travel"))
        run_once(tmp_path, monkeypatch, warm(),
                 lambda svc: (look(svc), svc.set_option("battery", "mode", "storage")))
        run_once(tmp_path, monkeypatch, warm(), look)
        with monkeypatch.context() as patch:
            cannot_open(patch)
            run_once(tmp_path, patch, warm(), look)
        run_once(tmp_path, monkeypatch, warm(), look)
    run_once(tmp_path, monkeypatch, warm(), look)
    run_once(tmp_path, monkeypatch, warm(), look)
    stuck_alert = {"kept_file_not_removed"}
    assert [mode for mode, _ in seen] == ["travel"] + ["storage"] * 5
    assert seen[0][1] == seen[1][1] == seen[3][1] == stuck_alert
    assert seen[4][1] == seen[5][1] == set() and not (tmp_path / "x.db.safety").exists()


async def test_the_removal_is_tried_again_each_round(filed, monkeypatch):  # noqa: F811
    s = await filed()
    await s.polls()
    path = s.folder / "x.db.safety"
    tries = []

    def fails(self):
        tries.append(1)
        raise PermissionError("not permitted")

    def alerts():
        return [a["key"] for a in s.svc.alerts.active()]

    with monkeypatch.context() as patch:
        refuses(patch, "controller")
        s.battery._script._items = [bat(45, on=False, temp=-1.0)]
        await s.polls()
    with monkeypatch.context() as patch:
        patch.setattr(safety.Sidecar, "_unlink", fails)
        await s.polls()
        await s.keeper.round()
        assert alerts() == ["kept_file_not_removed"] and len(tries) == 1
        await s.polls(3)
        await s.keeper.round()
        assert len(tries) == 2 and path.exists()
    await s.keeper.round()
    assert alerts() == [] and not path.exists()


async def test_a_database_that_refuses_now_and_then(filed, monkeypatch):  # noqa: F811
    s = await filed()
    await s.polls()
    writes, removed, real = count_writes(monkeypatch), [], safety.Sidecar.remove
    monkeypatch.setattr(safety.Sidecar, "remove", lambda self, *a: (
        removed.append(1), real(self, *a))[1])
    for i in range(100):
        with monkeypatch.context() as patch:
            if i % 2 == 0:
                refuses(patch, "controller")
            s.battery._script._items = [bat(45, on=False, temp=20.0 if i // 2 % 2 else -1.0)]
            s.passes(3700 if i % 2 else 0)
            await s.polls()
    assert len(writes) == 1 and removed == []
    await s.keeper.round()
    assert len(removed) == 1 and not (s.folder / "x.db.safety").exists()


async def kept_with_the_database_back(s, monkeypatch):
    """The database takes everything again, and the next round is not due yet."""
    await s.polls()
    s.svc.set_option("battery", "mode", "travel")
    with monkeypatch.context() as patch:
        refuses(patch, "controller")
        s.battery._script._items = [bat(45, on=True, temp=-1.0)]
        await s.polls()
    await s.polls()
    path = s.folder / "x.db.safety"
    assert json.loads(path.read_bytes())["options"] == {"battery": {"mode": "travel"}}
    return path


@pytest.mark.parametrize("removable", [True, False])
async def test_a_mode_that_only_the_database_takes_is_not_undone_by_the_old_file(
        filed, tmp_path, monkeypatch, removable):  # noqa: F811
    s, cut = await filed(), tmp_path / "cut"
    path = await kept_with_the_database_back(s, monkeypatch)
    with monkeypatch.context() as patch:
        cannot_keep(patch)
        if not removable:
            cannot_remove(patch)
        s.svc.set_option("battery", "mode", "storage")
        assert path.exists() != removable
        assert [a["key"] for a in s.svc.alerts.active()] == (
            [] if removable else ["kept_file_not_removed"])
        copy_files(s.folder, cut)  # the power goes
    assert await start(cut, monkeypatch) == ([], ["storage"])
    assert json.loads(state_of(cut, "options")) == {"battery": {"mode": "storage"}}


async def test_nor_if_the_old_file_cannot_be_read_at_that_moment(
        filed, tmp_path, monkeypatch):  # noqa: F811
    s, cut = await filed(), tmp_path / "cut"
    await kept_with_the_database_back(s, monkeypatch)
    with monkeypatch.context() as patch:
        cannot_keep(patch)
        cannot_remove(patch)
        patch.setattr(safety.Sidecar, "read", lambda self: safety.Kept())
        patch.setattr(safety.Sidecar, "_empty", lambda self: None)
        s.svc.set_option("battery", "mode", "storage")
        copy_files(s.folder, cut)
    assert await start(cut, monkeypatch) == ([], ["storage"])


async def test_a_file_that_somebody_removed_is_not_missed(filed, monkeypatch):  # noqa: F811
    s = await filed()
    (await kept_with_the_database_back(s, monkeypatch)).unlink()
    with monkeypatch.context() as patch:
        cannot_keep(patch)
        s.svc.set_option("battery", "mode", "storage")
    assert s.svc.alerts.active() == []


@pytest.mark.parametrize("writable", [False, True])
@pytest.mark.parametrize("starts", [1, 2])
@pytest.mark.parametrize("returns", ["in the run", "at the next start"])
def test_an_old_file_that_cannot_be_deleted_does_not_make_its_mode_the_saved_one(
        tmp_path, monkeypatch, no_wait, returns, starts, writable):
    """It cannot be emptied either, and there are starts without the database."""
    warm_database(tmp_path, options=json.dumps({"battery": {"mode": "storage", "low_soc": 41}}),
                  safety_done="a")
    path = kept(tmp_path, options={"battery": {"mode": "travel", "high_soc": 71}})
    modes = []

    def look(svc):
        modes.append(svc.batteries[0].mode.value)

    def change(svc):
        look(svc)
        svc.set_option("battery", "calibration_days", 40 + len(modes))

    with monkeypatch.context() as patch:
        cannot_open(patch)
        if not writable:
            cannot_keep(patch)
        for _ in range(starts - 1):
            run_once(tmp_path, patch, warm(), change)
        if returns == "in the run":
            run_until_it_opens(tmp_path, patch, warm(), change)
        else:
            run_once(tmp_path, patch, warm(), change)
    assert modes == ["travel"] * starts  # nobody can tell yet that it is an old one
    # without a file to write, what was changed in a run is lost with it
    changed = {"calibration_days": 40 + starts} if returns == "in the run" or writable else {}
    for _ in range(2):
        run_once(tmp_path, monkeypatch, warm(), look)
    assert modes[starts:] == ["storage"] * 2
    assert json.loads(state_of(tmp_path, "options"))["battery"] == {
        "mode": "storage", "low_soc": 41, **changed}
    assert not path.exists()


def old_file_and_newer_database(folder):
    """The file was taken over, and it could be neither removed nor emptied."""
    warm_database(folder, safety_done="a")
    kept(folder, options={"battery": {"mode": "travel"}})


def after_the_return(patch, look):
    """Call it once the run has the database again."""
    real = service.Service.database_returned

    def returned(self):
        real(self)
        look(self)

    patch.setattr(service.Service, "database_returned", returned)


def mode_state(svc):
    battery = ControlApi(svc, svc._store, "x.db").status()["devices"]["battery"]
    return battery["mode"], battery["mode_unsure"], [
        a["key"] for a in svc.alerts.active() if a["key"] != "database_unavailable"]


def set_mode(svc, mode):
    """As the page does it."""
    api = ControlApi(svc, svc._store, "x.db")

    async def change():
        found = await api.propose("battery", "mode", mode)
        return (await api.apply(found["change_id"]))["result"]

    coro = change()  # nothing in it waits for an option
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    raise AssertionError("it waits")


def test_the_old_mode_can_be_confirmed_while_the_database_is_away(
        tmp_path, monkeypatch, no_wait):
    old_file_and_newer_database(tmp_path)
    seen = []

    def confirm(svc):
        seen.append(mode_state(svc))
        assert set_mode(svc, "travel") == "applied"
        seen.append(mode_state(svc))
        with pytest.raises(ApiError, match="already"):
            set_mode(svc, "travel")

    with monkeypatch.context() as patch:
        after_the_return(monkeypatch, lambda svc: seen.append(mode_state(svc)))
        cannot_open(patch)
        run_until_it_opens(tmp_path, patch, warm(), confirm)
    assert seen == [("travel", True, []), ("travel", False, []), ("travel", False, [])]
    assert json.loads(state_of(tmp_path, "options"))["battery"]["mode"] == "travel"


def test_the_mode_can_be_confirmed_once_more_if_the_options_cannot_be_read_when_it_opens(
        tmp_path, monkeypatch, no_wait):
    """That saves it at once, although it has been set while the database was away."""
    old_file_and_newer_database(tmp_path)
    seen, real = [], service.Service._read_options

    def look(svc):
        monkeypatch.setattr(service.Service, "_read_options", real)
        seen.append(mode_state(svc)[:2])
        assert set_mode(svc, "travel") == "applied"
        seen.append(json.loads(svc._store.get_state("options"))["battery"])

    def fails(self):
        raise sqlite3.OperationalError("disk I/O error")

    after_the_return(monkeypatch, look)
    with monkeypatch.context() as patch:
        cannot_open(patch)
        run_until_it_opens(tmp_path, patch, warm(), lambda svc: (
            set_mode(svc, "travel"), monkeypatch.setattr(service.Service, "_read_options", fails)))
    assert seen == [("travel", True), {"mode": "travel", "low_soc": 41}]


@pytest.mark.parametrize("mode", ["storage", "travel"])
def test_a_mode_that_changes_when_the_database_opens_is_told(
        tmp_path, monkeypatch, no_wait, mode):
    """Nobody has asked for it. It ends when the mode is set, also to the one in force."""
    old_file_and_newer_database(tmp_path)
    seen = []

    def look(svc):
        seen.append(mode_state(svc))
        [text] = [a["message"] for a in svc.alerts.active() if a["key"] == "mode_changed_back"]
        assert "battery: from travel to storage" in text
        svc.set_option("battery", "low_soc", 42)
        seen.append(mode_state(svc))
        assert set_mode(svc, mode) == "applied"
        seen.append(mode_state(svc))

    after_the_return(monkeypatch, look)
    with monkeypatch.context() as patch:
        cannot_open(patch)
        run_until_it_opens(tmp_path, patch, warm())
    told = ("storage", True, ["mode_changed_back"])
    assert seen == [told, told, (mode, False, [])]
    assert json.loads(state_of(tmp_path, "options"))["battery"]["mode"] == mode
    with contextlib.closing(sqlite3.connect(tmp_path / "x.db")) as db:
        events = [kind for (kind,) in db.execute(
            "SELECT kind FROM events WHERE key = 'mode_changed_back' ORDER BY rowid")]
    assert events == ["raised", "cleared"]


def test_a_mode_from_a_file_that_the_database_needs_changes_nothing_when_it_opens(
        tmp_path, monkeypatch, no_wait):
    warm_database(tmp_path, safety_done="b")
    kept(tmp_path, options={"battery": {"mode": "travel"}})
    seen = []
    after_the_return(monkeypatch, lambda svc: seen.append(mode_state(svc)))
    with monkeypatch.context() as patch:
        cannot_open(patch)
        run_until_it_opens(tmp_path, patch, warm(), lambda svc: seen.append(mode_state(svc)))
    assert seen == [("travel", True, []), ("travel", False, [])]  # it cannot know before


@pytest.mark.parametrize("change", [("low_soc", 33), ("mode", "travel")])
def test_a_change_of_an_earlier_run_without_the_database_is_kept_when_it_opens(
        tmp_path, monkeypatch, no_wait, change):
    """Although the file which that run began with is older than the database."""
    old_file_and_newer_database(tmp_path)
    seen = []
    after_the_return(monkeypatch, lambda svc: seen.append(mode_state(svc)[2]))
    with monkeypatch.context() as patch:
        cannot_open(patch)
        run_once(tmp_path, patch, warm(), lambda svc: svc.set_option("battery", *change))
        run_until_it_opens(tmp_path, patch, warm())
    expected = {"mode": "storage", "low_soc": 41, **dict([change])}
    assert json.loads(state_of(tmp_path, "options"))["battery"] == expected
    assert seen == [[] if change[0] == "mode" else ["mode_changed_back"]]


def test_a_new_file_wins_also_after_starts_without_the_database(tmp_path, monkeypatch, no_wait):
    """The database has not taken over the first one."""
    warm_database(tmp_path, safety_done="b")
    kept(tmp_path, options={"battery": {"mode": "travel", "high_soc": 71}})
    with monkeypatch.context() as patch:
        cannot_open(patch)
        for soc in (31, 32):
            run_once(tmp_path, patch, warm(),
                     lambda svc, soc=soc: svc.set_option("battery", "low_soc", soc))
    run_once(tmp_path, monkeypatch, warm())
    assert json.loads(state_of(tmp_path, "options"))["battery"] == {
        "mode": "travel", "high_soc": 71, "low_soc": 32}


# --- the writing ---------------------------------------------------------------------------------

async def test_it_is_written_only_when_an_option_changes(broken, monkeypatch):  # noqa: F811
    s = await broken()
    notice(s)

    def fails(*_args):
        raise OSError("no space")

    monkeypatch.setattr(backup, "check_space", fails)
    writes = count_writes(monkeypatch)
    await s.keeper.round()
    assert len(writes) == 1
    s.battery._script._items = [bat(45, on=False, temp=-1.0)]
    await s.polls(5)
    refused = iter(range(90, 200))

    async def limits():
        return ColdLimits(trip_c=float(next(refused)), recover_c=1.0)

    monkeypatch.setattr(s.battery, "read_cold_limits", limits)
    s.bat.forget_cold_limits()
    await s.polls(10)
    assert next(refused) > 98  # each poll has read others
    await s.keeper.round()
    assert len(writes) == 1
    s.svc.set_option("battery", "mode", "storage")
    assert len(writes) == 2
    text = json.loads((s.folder / "x.db.safety").read_bytes())
    assert set(text) == {"id", "options", "changes", "batteries"}  # nothing about the cold side
    monkeypatch.undo()
    await s.keeper.round()
    assert not s.store.in_memory and not (s.folder / "x.db.safety").exists()


async def test_it_is_written_at_once_also_if_the_options_are_not_known(
        broken, monkeypatch):  # noqa: F811
    s = await broken()
    notice(s)

    def fails(*_args):
        raise OSError("no space")

    monkeypatch.setattr(backup, "check_space", fails)
    s.svc._options_unread = True
    await s.keeper.round()
    text = json.loads((s.folder / "x.db.safety").read_bytes())
    assert (text["options"], text["changes"]) == (None, {})


async def test_a_warning_if_it_cannot_be_written(broken, monkeypatch):  # noqa: F811
    s = await broken()
    notice(s)

    def fails(*_args):
        raise OSError("no space")

    real, tries = safety.Sidecar.write, []

    def write(self, facts):
        tries.append(1)
        fails()

    monkeypatch.setattr(backup, "check_space", fails)
    monkeypatch.setattr(safety.Sidecar, "write", write)
    s.rig.rec.events.clear()
    await s.keeper.round()
    await s.polls(5)
    assert len(tries) == 1  # not at each poll
    [text] = [a["message"] for a in s.svc.alerts.active() if a["key"] == "state_not_kept"]
    assert "may not survive a restart" in text and "that a cell was cold" in text
    s.passes(2 * 86400)
    await s.keeper.round()
    await s.svc.deliver()
    assert len(tries) == 2 and s.events("state_not_kept") == ["raised"]
    monkeypatch.setattr(safety.Sidecar, "write", real)
    await s.keeper.round()
    await s.svc.deliver()
    assert s.events("state_not_kept") == ["raised", "cleared"]


FACTS = safety.Kept(options={"battery": {"mode": "travel"}})


def test_the_file_is_on_the_disk_before_it_gets_its_name(tmp_path, monkeypatch):
    done, fsync, replace_ = [], os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (done.append("sync"), fsync(fd)))
    monkeypatch.setattr(os, "replace", lambda a, b: (done.append("name"), replace_(a, b)))
    side = safety.Sidecar(str(tmp_path / "x.db"))
    monkeypatch.setattr(side, "_sync_folder", lambda: done.append("folder"))
    side.write(FACTS)
    assert done == ["sync", "name", "folder"]
    before = side.path.read_bytes()

    def fails(*_args):
        raise OSError("no space")

    monkeypatch.setattr(os, "fsync", fails)
    with pytest.raises(OSError):
        side.write(safety.Kept(options={}))
    assert side.path.read_bytes() == before and len(list(tmp_path.iterdir())) == 1
    side.remove()
    assert done[3:] == ["folder"] and not side.path.exists()


def test_the_folder_is_synced(tmp_path, monkeypatch):
    """Windows cannot, so this looks at the calls."""
    calls = []
    monkeypatch.setattr(safety, "FOLDER_SYNC", True)
    monkeypatch.setattr(os, "open", lambda path, flags: calls.append(("open", path)) or 77)
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(("sync", fd)))
    monkeypatch.setattr(os, "close", lambda fd: calls.append(("close", fd)))
    safety.Sidecar(str(tmp_path / "x.db"))._sync_folder()
    assert calls == [("open", tmp_path), ("sync", 77), ("close", 77)]


@pytest.mark.parametrize("code, counts", [(errno.EIO, True), (errno.EINVAL, False)])
def test_a_folder_that_cannot_be_synced(tmp_path, monkeypatch, code, counts):
    """An error is one, but some file systems cannot do it at all."""
    def fails(fd):
        raise OSError(code, "no")

    monkeypatch.setattr(safety, "FOLDER_SYNC", True)
    monkeypatch.setattr(os, "open", lambda path, flags: 77)
    monkeypatch.setattr(os, "close", lambda fd: None)
    monkeypatch.setattr(os, "fsync", fails)
    if counts:
        with pytest.raises(OSError):
            safety.Sidecar(str(tmp_path / "x.db"))._sync_folder()
    else:
        safety.Sidecar(str(tmp_path / "x.db"))._sync_folder()


async def test_a_file_whose_name_may_be_lost_does_not_count_as_kept(filed, monkeypatch):  # noqa: F811
    s = await filed()
    await s.polls()
    path = s.folder / "x.db.safety"

    def fails(self):
        raise OSError(errno.EIO, "no")

    def alerts():
        return [a["key"] for a in s.svc.alerts.active()]

    with monkeypatch.context() as patch:
        refuses(patch, "controller")
        with monkeypatch.context() as unsynced:
            unsynced.setattr(safety.Sidecar, "_sync_folder", fails)
            s.battery._script._items = [bat(45, on=False, temp=-1.0)]
            await s.polls()
            assert alerts() == ["state_not_kept"] and path.exists()
        s.svc.keep_safe(again=True)
        assert alerts() == []
        with monkeypatch.context() as unsynced:
            unsynced.setattr(safety.Sidecar, "_sync_folder", fails)
            s.svc.set_option("battery", "mode", "storage")
            assert alerts() == ["state_not_kept"]
    await s.polls()
    s.svc.keep_safe(again=True)  # it is there, so it must go
    assert alerts() == [] and not path.exists()
    assert json.loads(s.saved("options")) == {
        "battery": {"mode": "storage"}}


# --- a lost database ---------------------------------------------------------------------------

@pytest.mark.parametrize("with_backup", [True, False])
@pytest.mark.parametrize("kind", ["empty", "foreign"])
def test_a_file_without_our_tables_is_a_lost_database(tmp_path, monkeypatch, kind, with_backup):
    path = tmp_path / "x.db"
    path.write_bytes(b"")
    if kind == "foreign":
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE z (a)")
        db.commit()
        db.close()
    if with_backup:
        taken = make_backup(tmp_path)
    cold = between()
    _, facts = run_until_replaced(tmp_path, monkeypatch, cold, polls=3)
    assert cold.writes == []
    assert facts["restored"]["backup"] == (backup.taken_at(taken) if with_backup else None)
    assert run_once(tmp_path, monkeypatch, between()) == []
    db = sqlite3.connect(path)
    try:
        assert db.execute("SELECT COUNT(*) FROM events WHERE key = 'database_repaired'"
                          ).fetchone() == (1,)
    finally:
        db.close()


def test_the_second_look_does_not_accept_an_empty_file(tmp_path):
    (tmp_path / "x.db").write_bytes(b"")
    assert backup.second_look(str(tmp_path / "x.db"), lambda: False) is not None
    assert (tmp_path / "x.db").read_bytes() == b""


async def test_a_lost_database_does_not_push_out_the_old_backups(filed):  # noqa: F811
    s = await filed(keep=2)
    old = {s.earlier(days=d) for d in (9, 2)}
    s.store.close()
    os.remove(s.path)
    s.store = store.open_store(s.path, new=cold_unknown(s.svc.config.devices))
    s.restart()
    for _ in range(4):
        s.passes(7 * 86400)
        await s.round()
    assert old < set(s.files()) and len(s.files()) == 4
