"""The `cdor clear` subcommand."""

import argparse
import logging

from stacador.ops.clear.run import clear
from stacador.process_mgmt.command import Command
from stacador.process_mgmt.summary import OperationSummary

LOGGER = logging.getLogger("stacador.clear")


def _confirm_clear() -> None:
    """Ask the user to type `clear`, and refuse when there is no terminal to ask."""
    try:
        if input("This permanently deletes generated Collection and Item outputs. Type clear to continue: ") != "clear":
            raise ValueError("Clear canceled")
    except EOFError:
        raise ValueError("Confirmation required. Use --yes or --dryrun") from None


class ClearCommand(Command):
    """`cdor clear`: clear configured Collections and initialize empty version 0.1 outputs."""

    name = "clear"
    description = "Clear configured Collections and initialize empty version 0.1 outputs"
    logger = LOGGER

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add the clear arguments."""
        selection = parser.add_mutually_exclusive_group(required=True)
        selection.add_argument(
            "--all", action="store_true", help="Clear all configured Collections and declared children"
        )
        self.add_collection_argument(selection)
        self.add_dryrun_argument(parser, "List affected outputs without making changes")
        parser.add_argument("--yes", action="store_true", help="Confirm deletion without an interactive prompt")

    def execute(self, arguments: argparse.Namespace, summary: OperationSummary) -> str:
        """Clear the selected Collections, asking first unless --yes or --dryrun is given."""
        clear(
            arguments.catalog_path,
            all_collections=arguments.all,
            collection=arguments.collection,
            dry_run=arguments.dryrun,
            confirm=None if arguments.yes or arguments.dryrun else _confirm_clear,
            summary=summary,
        )
        return self.status(arguments)
