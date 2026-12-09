"""Clear old versions of a Collection using stacador as a library rather than CLI `cdor clear`. See api-example.md for details."""

import logging
import os
from pathlib import Path

from stacador import clear_catalog, configure_logging

CATALOG_FILE = os.path.join("tests", "data", "in", "project-root", "catalog.yaml")
COLLECTION = "locations/"
LOG_LEVEL = logging.INFO

LOGGER = logging.getLogger("stacador.clear")


def main(catalog_file: Path | str = CATALOG_FILE) -> None:
    """Preview a clear, then clear one Collection."""
    # stacador only logs and never configures logging itself. This prints its records to the console like `cdor`.
    configure_logging("clear", LOG_LEVEL)

    # `dry_run=True` logs what would be deleted and changes nothing.
    preview = clear_catalog(catalog_file, collection=COLLECTION, dry_run=True)
    LOGGER.info("A clear would reset %s", [result.collection_id for result in preview])

    # The library never prompts. Pass `confirm` (a callable that raises to cancel) to ask first, as the CLI does.
    cleared = clear_catalog(catalog_file, collection=COLLECTION)
    for result in cleared:
        LOGGER.info("Cleared %s: %s", result.collection_id, dict(result.counts))


if __name__ == "__main__":
    main()
