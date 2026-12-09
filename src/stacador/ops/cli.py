"""Command line for `cdor`, with one subcommand per workflow."""

import argparse
import faulthandler
import logging
import signal
import sys

from stacador.ops.build.cli import BuildCommand
from stacador.ops.clear.cli import ClearCommand
from stacador.ops.promote.cli import PromoteCommand
from stacador.ops.test.cli import TestCommand
from stacador.process_mgmt.command import Command
from stacador.utils.log import configure_logging

COMMANDS: dict[str, Command] = {command.name: command for command in (BuildCommand(), ClearCommand(), PromoteCommand())}
TEST_COMMAND = TestCommand()

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


def main(argv: list[str] | None = None) -> int:
    """Parse `cdor <command> [options]` and run the command."""
    parser = argparse.ArgumentParser(
        prog="cdor",
        description="Build, clear, and promote STAC metadata for flood simulation input data",
        epilog=(
            "For command options:\n  cdor build --help\n  cdor clear --help\n  cdor promote --help\n  cdor test --help"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args[:1] == [TEST_COMMAND.name]:
        return TEST_COMMAND.run_args(raw_args[1:])
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--log-level", type=str.upper, choices=LOG_LEVELS, default="INFO", help="Logging verbosity (default: INFO)"
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")
    for name, command in COMMANDS.items():
        command.configure(
            commands.add_parser(name, help=command.description, description=command.description, parents=[common])
        )
    commands.add_parser(TEST_COMMAND.name, help=TEST_COMMAND.description, description=TEST_COMMAND.description)
    arguments = parser.parse_args(raw_args)
    configure_logging(arguments.command, getattr(logging, arguments.log_level))
    if hasattr(signal, "SIGUSR1"):
        faulthandler.register(signal.SIGUSR1, all_threads=True)
    return COMMANDS[arguments.command].run(arguments)
