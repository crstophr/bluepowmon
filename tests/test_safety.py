"""What must not be forgotten while there is no database to write it into: the cold state and
the options, in the small file beside it. Each start here is `bluepowmon run`."""
import asyncio
import json
import os
import shutil
import sqlite3
import threading
from dataclasses import replace

import pytest
from test_keeper import MARK, broken, filed, lose_page, notice, system  # noqa: F401
from test_service import GARBAGE, bat, make_backup, run_once, run_until_replaced, write_config

from bluepowmon import backup, cli, keeper, safety, service, store
from bluepowmon.drivers.fake import FakeBattery
from bluepowmon.monitor import cold_unknown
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
    """The files at each step of a repair, whatever differs from the step before."""

    def __init__(self, folder, out):
        self.folder, self.out, self.found, self.on = folder, out, {}, False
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
                if files not in [f for _, f in self.found.values()]:
                    self.found[len(self.found)] = label, files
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
async def test_a_process_that_ends_at_any_step_of_a_repair(
        broken, tmp_path, monkeypatch, with_backup):  # noqa: F811
    """The database looks good to the next start until it has been replaced."""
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

        patch.setattr(backup, "restore", slow)
        for name in ("replace", "remove", "unlink", "fsync"):
            shots.around(patch, os, name)
        for name in ("put", "clear_outbox", "add_event", "close", "add_rows_of", "set_state",
                     "outbox_add", "attach"):
            shots.around(patch, Store, name)
        shots.around(patch, backup, "_copy")
        repair = asyncio.create_task(s.keeper.round())
        await begun(waiting)
        s.battery._script._items = [replace(bat(45, on=False, temp=-1.0), ts=s.clock.wall())]
        await s.svc.poll_once()
        assert s.bat.controller.cold_latched
        s.svc.set_option("battery", "mode", "travel")
        shots.on = True
        shots.take("cold")
        go.set()
        await repair
        shots.take("end")
        shots.on = False
    assert not s.store.in_memory and len(shots.found) > 9
    monkeypatch.setattr(keeper, "CUT_OFF_WAIT_S", 0)
    wrong = []
    for label, files in shots.found.values():
        sent, modes = await start(shots.write(files), monkeypatch)
        if sent or modes != ["travel"]:
            wrong.append((label, sorted(files), sent, modes))
    assert wrong == []


def kept(folder, latched="1", **more):
    """The file as a run leaves it that ended without its database."""
    side = safety.Sidecar(str(folder / "x.db"))
    side.write(safety.Kept(
        state={"controller": json.dumps({"cold_latched": latched, "mode": "travel"}),
               "cold_seen": "none"}, **{"options": {"battery": {"mode": "travel"}}, **more}))
    return folder / "x.db.safety"


def warm_database(folder):
    saved = Store(str(folder / "x.db"))
    saved.put({"controller": json.dumps({"cold_latched": "0", "mode": "storage",
                                         "last_calibration": "5.0"}), "cold_seen": "none",
               "limits": json.dumps({"trip_c": 0.0, "recover_c": 2.0}),
               "options": json.dumps({"battery": {"mode": "storage", "low_soc": 41}})})
    saved.close()


async def test_the_kept_state_wins_over_a_good_database(tmp_path, monkeypatch):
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


@pytest.mark.parametrize("text", [b"", b"{", b"[]", b"\xff\xfe", b'{"state": {"controller": 1}}',
                                  b'{"state": {}, "options": 3}'])
async def test_a_file_that_cannot_be_read_counts_as_cold(tmp_path, monkeypatch, caplog, text):
    warm_database(tmp_path)
    (tmp_path / "x.db.safety").write_bytes(text)
    assert await start(tmp_path, monkeypatch) == ([], ["storage"])
    assert "x.db.safety cannot be read" in caplog.text
    assert not (tmp_path / "x.db.safety").exists()
    assert (await start(tmp_path, monkeypatch))[0] == []


async def test_a_file_that_could_not_be_removed_is_not_used_again(tmp_path, monkeypatch):
    """By then the database can know of a colder cell."""
    warm_database(tmp_path)
    path = kept(tmp_path, latched="0")

    def fails(self):
        raise OSError("read-only")

    with monkeypatch.context() as patch:
        patch.setattr(safety.Sidecar, "_unlink", fails)
        cold = FakeBattery([bat(45, on=False, temp=-1.0)])
        assert await start(tmp_path, monkeypatch, cold) == ([], ["travel"])
    assert path.exists()
    assert await start(tmp_path, monkeypatch) == ([], ["travel"])
    assert not path.exists()


@pytest.mark.parametrize("content", [GARBAGE, b""])
async def test_the_kept_options_with_a_damaged_database(tmp_path, monkeypatch, content):
    (tmp_path / "x.db").write_bytes(content)
    kept(tmp_path)
    mode, _ = await asyncio.to_thread(run_until_replaced, tmp_path, monkeypatch, between())
    assert mode == "travel" and not (tmp_path / "x.db.safety").exists()
    assert await start(tmp_path, monkeypatch) == ([], ["travel"])


@pytest.mark.parametrize("known", [True, False])
def test_runs_without_the_database_one_after_the_other(tmp_path, monkeypatch, known):
    """The card can only be read for two runs, then it works again."""
    warm_database(tmp_path)
    if known:
        kept(tmp_path)
    monkeypatch.setattr(cli, "DATABASE_RETRY_S", 0)
    with monkeypatch.context() as patch:
        def fails(*_args, **_kwargs):
            raise sqlite3.OperationalError("unable to open database file")

        for module in (cli, keeper):
            patch.setattr(module, "open_store", fails)
        cold = FakeBattery([bat(45, on=False, temp=-1.0)])
        run_once(tmp_path, patch, cold,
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
        tmp_path, monkeypatch, what):
    """It has neither the database nor the limits of the battery."""
    saved = Store(str(tmp_path / "x.db"))
    limits = json.dumps({"trip_c": 0.0, "recover_c": 2.0})
    saved.put({"cold_seen": "-1"} if what == "cold cell" else {
        "controller": json.dumps({"cold_latched": "0"}), "limits": limits,
        "limits_refused": limits})
    saved.close()
    monkeypatch.setattr(cli, "DATABASE_RETRY_S", 0)
    with monkeypatch.context() as patch:
        def fails(*_args, **_kwargs):
            raise sqlite3.OperationalError("unable to open database file")

        for module in (cli, keeper):
            patch.setattr(module, "open_store", fails)
        run_once(tmp_path, patch, FakeBattery([bat(45, temp=20.0)], limit_failures=1000))
    assert (tmp_path / "x.db.safety").exists()
    if what == "cold cell":
        assert run_once(tmp_path, monkeypatch, between()) == []
    else:
        run_once(tmp_path, monkeypatch, FakeBattery([bat(45, temp=20.0)], limit_failures=1000))
        assert json.loads(state_of(tmp_path, "limits_refused")) == json.loads(limits)


async def test_a_database_that_cannot_be_written_any_more(filed, tmp_path, monkeypatch):  # noqa: F811
    """It is open, so nobody goes on in memory; the latch must be kept all the same."""
    s = await filed()
    await s.polls()
    path, cut = s.folder / "x.db.safety", tmp_path / "cut"

    def full(self, *_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "set_state", full)
        s.battery._script._items = [bat(45, on=False, temp=-1.0)]
        await s.polls()
        assert s.bat.controller.cold_latched and path.exists()
        written = path.read_bytes()
        await s.polls(3)
        assert path.read_bytes() == written  # not at each poll
        copy_files(s.folder, cut)
    await s.polls()
    assert not path.exists()
    assert json.loads(s.saved("controller"))["cold_latched"] == "1"
    assert (await start(cut, monkeypatch))[0] == []


async def test_a_file_that_must_stay_is_kept_up_to_date(filed, monkeypatch):  # noqa: F811
    """The database takes the state again, but not the mark that ends the file."""
    s = await filed()
    await s.polls()
    path = s.folder / "x.db.safety"

    def fails(self, *_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    def latched():
        return json.loads(json.loads(path.read_bytes())["state"]["controller"])["cold_latched"]

    with monkeypatch.context() as patch:
        patch.setattr(Store, "set_state", fails)
        s.battery._script._items = [bat(5, on=True, temp=20.0)]
        await s.polls()
        s.bat.save_options()
        assert latched() == "0"
    with monkeypatch.context() as patch:
        patch.setattr(Store, "put", fails)
        s.battery._script._items = [bat(45, on=False, temp=-1.0)]
        await s.polls()
        assert latched() == "1"
    await s.polls()
    assert not path.exists()


async def test_it_is_written_only_when_something_changes(broken, monkeypatch):  # noqa: F811
    s = await broken()
    notice(s)

    def fails(*_args):
        raise OSError("no space")

    monkeypatch.setattr(backup, "check_space", fails)
    writes = []
    real = safety.Sidecar.write

    def write(self, facts):
        writes.append(facts)
        return real(self, facts)

    monkeypatch.setattr(safety.Sidecar, "write", write)
    await s.keeper.round()
    assert len(writes) == 1
    await s.polls(5)
    await s.keeper.round()
    assert len(writes) == 1
    s.battery._script._items = [bat(45, on=False, temp=-1.0)]
    await s.polls(5)
    assert len(writes) == 2
    monkeypatch.undo()
    await s.keeper.round()
    assert not s.store.in_memory and not (s.folder / "x.db.safety").exists()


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
    s.passes(2 * 86400)
    await s.keeper.round()
    await s.svc.deliver()
    assert len(tries) == 2 and s.events("state_not_kept") == ["raised"]
    monkeypatch.setattr(safety.Sidecar, "write", real)
    await s.keeper.round()
    await s.svc.deliver()
    assert s.events("state_not_kept") == ["raised", "cleared"]


async def test_a_file_that_was_not_removed_does_not_count_after_damage_either(
        tmp_path, monkeypatch):
    warm_database(tmp_path)
    path = kept(tmp_path, latched="0")
    left = path.read_bytes()
    assert await start(tmp_path, monkeypatch) == ([True], ["travel"])
    path.write_bytes(left)
    saved = Store(str(tmp_path / "x.db"))
    saved.set_state("options", json.dumps({"battery": {"mode": "storage"}}))
    saved.add_battery("battery", replace(bat(), details={"x": "NEWEST"}))
    saved.close()
    lose_page(tmp_path / "x.db", "NEWEST")
    cold = between()
    mode, _ = await asyncio.to_thread(run_until_replaced, tmp_path, monkeypatch, cold)
    assert (mode, cold.writes) == ("storage", [])


def test_the_file_is_on_the_disk_before_it_gets_its_name(tmp_path, monkeypatch):
    done, fsync, replace_ = [], os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (done.append("sync"), fsync(fd)))
    monkeypatch.setattr(os, "replace", lambda a, b: (done.append("name"), replace_(a, b)))
    path = kept(tmp_path)
    before = path.read_bytes()
    assert done[:2] == ["sync", "name"]

    def fails(*_args):
        raise OSError("no space")

    monkeypatch.setattr(os, "fsync", fails)
    with pytest.raises(OSError):
        kept(tmp_path, latched="0")
    assert path.read_bytes() == before and len(list(tmp_path.iterdir())) == 1


def test_what_a_kept_controller_takes_from_the_database():
    old = json.dumps({"mode": "storage", "storage_on": "1", "last_calibration": "5.0"})

    def merged(mode):
        rows = safety.Kept({"controller:a": json.dumps({"mode": mode})}).over({"controller:a": old})
        return json.loads(rows["controller:a"])

    assert merged("storage") == json.loads(old)
    assert merged("travel") == {"mode": "travel", "last_calibration": "5.0"}


def test_the_progress_of_a_calibration_is_no_reason_to_write():
    def facts(**state):
        return service._lasting(safety.Kept({"controller": json.dumps(state)}))

    assert facts(cold_latched="0", calibration_elapsed_s="600") == facts(cold_latched="0")
    assert facts(cold_latched="0") != facts(cold_latched="1")


@pytest.mark.parametrize("removed", [True, False])
async def test_restore_by_hand_ends_the_kept_state(tmp_path, monkeypatch, removed):
    """The owner chose the backup, with its mode; the cold state is unknown then."""
    warm_database(tmp_path)
    make_backup(tmp_path, {"battery": {"mode": "storage"}})
    path = kept(tmp_path, latched="0")

    def fails(self):
        raise OSError("read-only")

    with monkeypatch.context() as patch:
        if not removed:
            patch.setattr(safety.Sidecar, "_unlink", fails)
        assert cli.main(["restore", "--config", write_config(tmp_path)]) == 0
    assert path.exists() != removed
    assert await start(tmp_path, monkeypatch) == ([], ["storage"])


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
