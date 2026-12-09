"""The `cdor build` subcommand."""

import argparse
import logging

from stacador.ops.build.run import build
from stacador.process_mgmt.command import Command
from stacador.process_mgmt.summary import OperationSummary

LOGGER = logging.getLogger("stacador.build")


class BuildCommand(Command):
    """`cdor build`: build STAC metadata from catalog.yaml."""

    name = "build"
    description = "Build STAC metadata from catalog.yaml"
    logger = LOGGER

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add the build arguments."""
        parser.add_argument("--format", choices=("json", "parquet"), default="parquet")
        self.add_collection_argument(parser)
        self.add_dryrun_argument(parser, "Validate without writing output")
        parser.add_argument("--overwrite-current-no-increment", action="store_true")

    def execute(self, arguments: argparse.Namespace, summary: OperationSummary) -> str:
        """Build the catalog and return the operation's status."""
        plan = build(
            arguments.catalog_path,
            output_format=arguments.format,
            collection=arguments.collection,
            dry_run=arguments.dryrun,
            overwrite_current_no_increment=arguments.overwrite_current_no_increment,
            summary=summary,
        )
        LOGGER.info("Validated %d configured collections", len(plan.collections))
        return self.status(arguments)
