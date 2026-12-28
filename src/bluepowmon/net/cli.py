"""The ``bluepowmon net`` commands: the Wi-Fi service, its state and the hotspot password."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import sys

from .client import WifiClient, WifiTimeout, WifiUnavailable


def add_parser(commands) -> None:
    net = commands.add_parser("net", help="the Wi-Fi service")
    actions = net.add_subparsers(dest="net_command", required=True)
    run = actions.add_parser("run", help="the service")
    actions.add_parser("status", help="print what the Wi-Fi is doing")
    password = actions.add_parser("hotspot-password", help="set the password of the hotspot")
    password.add_argument("--remove", action="store_true", help="make the hotspot open")
    for command in (net, run):  # status and the password only use the socket
        # without a default, which would replace one given before the command
        command.add_argument("--config", default=argparse.SUPPRESS, help="path of config.toml")


def main(args: argparse.Namespace) -> int:
    if args.net_command == "run":
        from . import server

        try:
            return asyncio.run(server.run(args.config, server.STATE_DIR))
        except KeyboardInterrupt:
            return 0
    if args.net_command == "status":
        return _status()
    return _hotspot_password(args.remove)


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 1


def _ask(op: str, **fields: object) -> dict | None:
    """The answer of the service; None after saying why there is none."""
    try:
        answer = asyncio.run(WifiClient().request(op, **fields))
    except WifiTimeout:
        _fail("the Wi-Fi service did not answer in time"
              + ("" if op == "state" else "; the change may still have been made"))
        return None
    except WifiUnavailable as error:
        _fail("no permission to reach the Wi-Fi service: run the command with sudo"
              if isinstance(error.__cause__, PermissionError)
              else "the Wi-Fi service is not running")
        return None
    if not answer.get("ok"):
        _fail(f"error: {answer.get('error')}")
        return None
    return answer


def _status() -> int:
    answer = _ask("state")
    if answer is None:
        return 1
    state, hotspot = answer["state"], answer["hotspot"]
    lines = [("state", state["phase"]), ("network", state["ssid"])]
    lines += [("address", address.partition("/")[0]) for address in state["addresses"]]
    if state["signal"] is not None:
        lines.append(("signal", f"{state['signal']}%"))
    if state["phase"] == "hotspot" and state["hotspot_clients"] is not None:
        lines.append(("devices on the hotspot", state["hotspot_clients"]))
    if state["trial_left_s"] is not None:
        lines.append(("confirm within", f"{state['trial_left_s']} s"))
    last = state["last_join"]
    if last:
        result = "joined" if last["ok"] else last["reason"]
        lines.append(("last join", f"{last['ssid']}: {result}" if last["ssid"] else result))
    lines.append(("hotspot", f"{hotspot['name']} ({'password' if hotspot['secured'] else 'open'})"))
    for network in answer["networks"]:
        notes = [note for note, true in (
            ("in range", network["in_range"]), ("connected", network["current"]),
            ("does not join by itself", not network["autoconnect"] and not network["current"]),
        ) if true]
        lines.append(("saved", network["ssid"] + (f" ({', '.join(notes)})" if notes else "")))
    lines += [("changes from the page", "on" if answer["allow_changes"] else "off"),
              ("Wi-Fi country", answer["country"] or "not set")]
    lines += [(label, text) for label, text in (
        ("problem", state["problem"]), ("config", answer["problem"])) if text]
    for label, value in lines:
        if value != "":
            print(f"{label}: {value}")
    return 0


def _hotspot_password(remove: bool) -> int:
    password = ""
    if not remove:
        try:
            password = getpass.getpass("Hotspot password (empty = open): ")
            again = getpass.getpass("Again: ")
        except (EOFError, KeyboardInterrupt):
            return _fail("\nnothing changed")
        if password != again:
            return _fail("the two are not the same; nothing changed")
        if password and not 8 <= len(password) <= 63:
            return _fail("a password has 8 to 63 characters; nothing changed")
    if _ask("hotspot", password=password) is None:
        return 1
    print("the hotspot has a password now" if password else "the hotspot is open now")
    return 0
