"""The socket of the Wi-Fi service, its client and its run loop."""
import asyncio
import contextlib
import json
import logging
import os
import stat
import sys
import types

import pytest

from bluepowmon.net import server
from bluepowmon.net.client import WifiClient, WifiTimeout, WifiUnavailable
from bluepowmon.net.fake import FakeNm

unix = pytest.mark.skipif(sys.platform == "win32", reason="needs Unix sockets")
PASSWORD = "hunter2secret"


@contextlib.asynccontextmanager
async def serving(tmp_path, nm=None, config=""):
    """The service on a socket in tmp_path, until the block ends."""
    (tmp_path / "config.toml").write_text(config)
    path, stop = str(tmp_path / "s"), asyncio.Event()
    task = asyncio.create_task(server.run(
        str(tmp_path / "config.toml"), tmp_path / "state", path, nm or FakeNm(), stop))
    try:
        async with asyncio.timeout(5):
            while not os.path.exists(path) or not stat.S_IMODE(os.stat(path).st_mode) == 0o660:
                assert not task.done(), task.result()
                await asyncio.sleep(0.01)
        yield path
    finally:
        stop.set()
        async with asyncio.timeout(5):
            assert await task == 0
    assert not os.path.exists(path)


async def raw(path, data):
    """Everything the service says to these bytes."""
    reader, writer = await asyncio.open_unix_connection(path)
    writer.write(data)
    writer.write_eof()
    async with asyncio.timeout(5):
        said = await reader.read()
    writer.close()
    return said


@unix
async def test_round_trip_over_the_socket(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    async with serving(tmp_path) as path:
        client = WifiClient(path)
        added = await client.request("add", ssid="Camp", password=PASSWORD, join=False)
        answer = await client.request("state")
    assert added["ok"] and [n["ssid"] for n in answer["networks"]] == ["Camp"]
    assert stat.S_IMODE(os.stat(tmp_path / "state").st_mode) == 0o700
    assert PASSWORD not in caplog.text
    assert caplog.text.count("The hotspot is open") == 1
    assert "sudo /opt/bluepowmon/.venv/bin/bluepowmon net hotspot-password" in caplog.text


@unix
@pytest.mark.parametrize("line", [b"not json\n", b"[1]\n", b"x" * 70000 + b"\n", b""])
async def test_rubbish_gets_one_error_and_the_service_lives(tmp_path, line):
    async with serving(tmp_path) as path:
        said = await raw(path, line)
        [answer] = said.splitlines()
        assert json.loads(answer)["code"] == "invalid"
        assert (await WifiClient(path).request("state"))["ok"]


@unix
async def test_a_peer_that_is_not_root_is_not_trusted(tmp_path, monkeypatch):
    async with serving(tmp_path, config="[wifi]\nallow_changes = false\n") as path:
        answer = await WifiClient(path).request("hotspot", password=PASSWORD)
    assert answer["ok"] == (os.getuid() == 0)


@unix
async def test_a_config_problem_does_not_stop_the_service(tmp_path):
    async with serving(tmp_path, config="[wifi]\nmode = 3\n") as path:
        answer = await WifiClient(path).request("state")
    assert "wifi.mode" in answer["problem"] and answer["allow_changes"] is False


@unix
async def test_socket_mode_is_0660(tmp_path):
    async with serving(tmp_path) as path:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o660


@unix
async def test_a_socket_left_behind_is_replaced(tmp_path):
    left = await asyncio.start_unix_server(lambda *_: None, str(tmp_path / "s"))
    left.close()
    async with serving(tmp_path) as path:
        assert (await WifiClient(path).request("state"))["ok"]


@unix
async def test_systemd_is_told_at_start_and_at_each_tick(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(server, "_notify", sent.append)
    monkeypatch.setattr(server, "TICK_S", 0.01)
    nm = FakeNm()
    async with serving(tmp_path, nm=nm):
        async with asyncio.timeout(5):
            while len(sent) < 3:
                await asyncio.sleep(0.01)
    assert sent[:3] == ["READY=1", "WATCHDOG=1", "WATCHDOG=1"]


async def test_client_says_unavailable_when_nothing_listens(tmp_path):
    with pytest.raises(WifiUnavailable):
        await WifiClient(str(tmp_path / "nothing")).request("state")


@unix
@pytest.mark.parametrize("reply", [b"", b"not json\n", b"[1]\n", None])
async def test_client_says_unavailable_without_a_proper_answer(tmp_path, reply):
    async def answer(reader, writer):
        await reader.readline()
        if reply is None:
            await asyncio.sleep(1)  # longer than the client waits
        else:
            writer.write(reply)
        writer.close()

    listener = await asyncio.start_unix_server(answer, str(tmp_path / "s"))
    async with listener:
        with pytest.raises(WifiUnavailable) as error:
            await WifiClient(str(tmp_path / "s"), timeout_s=0.1).request("state")
        assert isinstance(error.value, WifiTimeout) == (reply is None)


async def test_the_client_gives_a_scan_more_time(monkeypatch):
    waits = []

    def timeout(seconds):
        waits.append(seconds)
        raise TimeoutError

    monkeypatch.setattr(asyncio, "timeout", timeout)
    for op in ("state", "scan"):
        with pytest.raises(WifiTimeout):
            await WifiClient().request(op)
    assert waits == [10.0, 30.0]


@pytest.mark.parametrize("group", [True, False])
def test_the_socket_and_its_directory_go_to_the_group(tmp_path, monkeypatch, group):
    # the directory is made by systemd for root only, and without it nobody gets to the socket
    def getgrnam(name):
        if not group:
            raise KeyError(name)
        assert name == "bluepowmon"
        return types.SimpleNamespace(gr_gid=4321)

    changed = []
    monkeypatch.setitem(sys.modules, "grp", types.SimpleNamespace(getgrnam=getgrnam))
    monkeypatch.setattr(os, "chmod", lambda path, mode: changed.append(("chmod", path, mode)))
    monkeypatch.setattr(os, "chown", lambda path, uid, gid: changed.append(
        ("chown", os.fspath(path), uid, gid)), raising=False)
    path = str(tmp_path / "s")
    server._share(path)
    owned = [("chown", path, -1, 4321), ("chown", str(tmp_path), -1, 4321)]
    assert changed == [("chmod", path, 0o660), *(owned if group else [])]
