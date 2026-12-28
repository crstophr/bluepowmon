"""The ``bluepowmon`` command. It loads only what the command asked for needs.

``net`` is the way back into a camper's Pi, so it must start when a library of the
main service is broken or half upgraded. All else is ``bluepowmon.cli``'s.
"""
from __future__ import annotations

import argparse
import logging
import sys


def _command(argv: list[str]) -> str:
    """The first argument that is neither an option nor the path of --config."""
    args = iter(argv)
    for arg in args:
        if arg == "--config":
            next(args, None)
        elif not arg.startswith("-"):
            return arg
    return ""


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if _command(argv) != "net":
        from bluepowmon import cli

        return cli.main(argv)
    from bluepowmon.net import cli as net_cli

    parser = argparse.ArgumentParser(prog="bluepowmon")
    parser.add_argument("--config", help="path of config.toml; for net run")
    commands = parser.add_subparsers(dest="command", required=True)
    net_cli.add_parser(commands)
    args = parser.parse_args(argv)
    if args.net_command == "run" and args.config is None:
        parser.error("the following arguments are required: --config")
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    return net_cli.main(args)
