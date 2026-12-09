"""Promote an already-built catalog into a new tier using stacador as a library rather than CLI `cdor promote`. See api-example.md for details."""

import logging
import os
from pathlib import Path

from stacador import OperationSummary, PromotionError, configure_logging, promote_catalog

CATALOG_FILE = os.path.join("tests", "data", "in", "project-root", "catalog.yaml")
TIER = "test"  # The `title` of a tier under `promotion` in catalog.yaml.
LOG_LEVEL = logging.INFO

LOGGER = logging.getLogger("stacador.promote")  # Your own code can log through the same logger.


def main(catalog_file: Path | str = CATALOG_FILE) -> None:
    """Plan a promotion, promote for real, and promote again to see nothing new is published."""
    configure_logging("promote", LOG_LEVEL)  # stacador only logs. This prints its records like `cdor`.

    try:
        # A dry run plans and reports without taking the lock or writing anything.
        plan = promote_catalog(catalog_file, tier_title=TIER, dry_run=True)
        LOGGER.info("A promotion would copy %s bytes for %s", plan.counts["bytes copied"], list(plan.promoted))

        # An OperationSummary collects the run's results. Logging its text is what `cdor` does when a run finishes.
        summary = OperationSummary("promote")
        result = promote_catalog(catalog_file, tier_title=TIER, summary=summary)
        summary.status = "completed"
        LOGGER.info(summary.render())
    except PromotionError as error:
        LOGGER.error("Promotion stopped: %s", error)
        return
    LOGGER.info("Promoted tier %s to version %s", result.tier, result.counts["version"])
    LOGGER.info(
        "%s Collections, %s bytes copied",
        result.counts["collections promoted"],
        result.counts["bytes copied"],
    )

    # A second run finds nothing new, so it publishes nothing and uses no version.
    again = promote_catalog(catalog_file, tier_title=TIER)
    LOGGER.info("Second run changed anything: %s", again.changed)


if __name__ == "__main__":
    main()
