"""The base class of an `cdor` subcommand, so build, clear, and promote share one shape."""

import argparse
import logging
import signal
from typing import ClassVar

from stacador.constants import CLI_ERRORS
from stacador.process_mgmt.interrupts import RunInterrupted, handled_signals, signal_exit_status
from stacador.process_mgmt.summary import OperationSummary, run_with_summary

COLLECTION_HELP = "A collection_solo_roots entry or collection_groups name, copied exactly from catalog.yaml"


class Command:
    """One `cdor` subcommand: its arguments, and what it does with them.

    Subclass it, set `name`, `description`, and `logger`, override `add_arguments` and `execute`, and add an
    instance to `stacador.ops.cli.COMMANDS`.

    Attributes:
        name: The word typed after `cdor`.
        description: The one-line help for the command.
        logger: Where the command logs its failure line and Summary of Operation.
        errors: The exception types `run` reports as one failure line instead of a traceback.
    """

    name: ClassVar[str]
    description: ClassVar[str]
    logger: ClassVar[logging.Logger]
    errors: ClassVar[tuple[type[BaseException], ...]] = CLI_ERRORS

    def configure(self, parser: argparse.ArgumentParser) -> None:
        """Add the `catalog_path` argument every command takes, then the command's own."""
        parser.add_argument("catalog_path", help="Local path or s3:// URI to catalog.yaml")
        self.add_arguments(parser)

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add the command's own arguments."""

    @staticmethod
    def add_collection_argument(parser: argparse._ActionsContainer) -> None:  # noqa: SLF001
        """Add `--collection`, which selects one root or group."""
        parser.add_argument("--collection", help=COLLECTION_HELP)

    @staticmethod
    def add_dryrun_argument(parser: argparse._ActionsContainer, help: str) -> None:  # noqa: A002, SLF001
        """Add `--dryrun`, which `status` reports as `validated`."""
        parser.add_argument("--dryrun", action="store_true", help=help)

    def execute(self, arguments: argparse.Namespace, summary: OperationSummary) -> str:
        """Do the work and return the operation's status: `completed` or `validated`."""
        raise NotImplementedError

    @staticmethod
    def status(arguments: argparse.Namespace) -> str:
        """Return `validated` for a dry run and `completed` otherwise."""
        return "validated" if getattr(arguments, "dryrun", False) else "completed"

    def run(self, arguments: argparse.Namespace) -> int:
        """Run the command, logging one failure line on error and always a Summary of Operation.

        SIGINT, SIGTERM, and SIGHUP end the run as a recorded failure with exit code 130.
        """
        with handled_signals(self.logger):
            try:
                return run_with_summary(
                    self.name, lambda summary: self.execute(arguments, summary), self.logger, self.errors
                )
            except RunInterrupted:
                return signal_exit_status(signal.SIGINT)
