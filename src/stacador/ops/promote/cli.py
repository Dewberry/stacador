"""The `cdor promote` subcommand."""

import argparse
import logging

from stacador.constants import CLI_ERRORS, PROMOTION_WORKERS_DEFAULT, PROMOTION_WORKERS_MAX, PROMOTION_WORKERS_MIN
from stacador.ops.promote.history import PromotionError
from stacador.ops.promote.run import promote
from stacador.process_mgmt.command import Command
from stacador.process_mgmt.summary import OperationSummary

LOGGER = logging.getLogger("stacador.promote")


class PromoteCommand(Command):
    """`cdor promote`: promote a built catalog into a promotion tier from catalog.yaml."""

    name = "promote"
    description = "Promote a built catalog into a promotion tier from catalog.yaml"
    logger = LOGGER
    errors = (*CLI_ERRORS, PromotionError)

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add the promote arguments."""
        parser.add_argument("--tier", required=True, help="Tier title from the catalog.yaml promotion list")
        self.add_collection_argument(parser)
        self.add_dryrun_argument(parser, "Plan and report without writing anything")
        parser.add_argument(
            "--allow-data-overwrite",
            action="store_true",
            help="Overwrite target data files whose bytes differ from the source",
        )
        parser.add_argument(
            "--workers",
            type=int,
            choices=range(PROMOTION_WORKERS_MIN, PROMOTION_WORKERS_MAX + 1),
            metavar="N",
            default=PROMOTION_WORKERS_DEFAULT,
            help="Data files to copy at once (default: %(default)s)",
        )

    def execute(self, arguments: argparse.Namespace, summary: OperationSummary) -> str:
        """Promote into one tier and put the run's counts in the summary."""
        result = promote(
            arguments.catalog_path,
            tier_title=arguments.tier,
            collection=arguments.collection,
            dry_run=arguments.dryrun,
            allow_data_overwrite=arguments.allow_data_overwrite,
            workers=arguments.workers,
            summary=summary,
        )
        summary.details = [_detail(key, value) for key, value in result.counts.items()]
        return self.status(arguments)


def _detail(key: str, value: object) -> str:
    """Format one entry of the promotion counts as a line of the summary."""
    if isinstance(value, dict):
        value = ", ".join(f"{name}: {count}" for name, count in value.items())
    return f"{key.title()}: {value}"
