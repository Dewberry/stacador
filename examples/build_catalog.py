"""Build a STAC catalog using stacador as a library rather than CLI `cdor build`. See api-example.md for details."""

import logging
import os
from dataclasses import replace
from pathlib import Path

from stacador import BuildWarningError, CatalogConfig, StacValid, build_catalog, configure_logging

CATALOG_FILE = os.path.join("tests", "data", "in", "project-root", "catalog.yaml")
OUTPUT_FORMAT = "json"
LOG_LEVEL = logging.INFO

LOGGER = logging.getLogger("stacador.build")


def main(catalog_file: Path | str = CATALOG_FILE) -> None:
    """Build the catalog, then check a stricter variation of it without writing anything."""
    # stacador only logs and never configures logging itself. This prints its records to the console like `cdor`.
    # To send them elsewhere, add your own handler to `logging.getLogger("stacador")` instead.
    configure_logging("build", LOG_LEVEL)

    # 1. Build from a catalog.yaml path. The result is the plan that was published.
    plan = build_catalog(catalog_file, output_format=OUTPUT_FORMAT)
    LOGGER.info("Wrote %d Collections under %s", len(plan.collections), plan.catalog.output.value)
    for collection in plan.collections:
        warnings = collection.warnings.total if collection.warnings else 0
        LOGGER.info("%s: %d Items, %d warnings", collection.naming.id, len(collection.items), warnings)

    # 2. Build from a configuration changed in code. `dry_run=True` plans and validates and writes nothing.
    config = replace(CatalogConfig.from_file(catalog_file), stac_valid=StacValid(fail_on_untracked_asset=True))
    try:
        build_catalog(config, dry_run=True)
        LOGGER.info("Strict dry run passed")
    except BuildWarningError as error:
        LOGGER.warning("Strict dry run rejected the build: %s", error)
        LOGGER.warning("The rejected plan has %d Collections", len(error.plan.collections))


if __name__ == "__main__":
    main()
