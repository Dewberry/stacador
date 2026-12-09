"""Collect collection warning records into shared STAC warning models."""

import logging
from collections.abc import Iterable, Sequence
from pathlib import Path, PurePosixPath

from stacador.constants import WARNING_COUNTS
from stacador.ops.build.inventory import CollectionFiles
from stacador.ops.build.paths import asset_key, local_asset_href
from stacador.stac import layout
from stacador.stac.items import Item, create_asset
from stacador.stac.validate import Problem
from stacador.stac.warnings import BROKEN, HECSTAC, UNTRACKED, VALIDATION, WarningsItem

LOGGER = logging.getLogger("stacador.build")


def collect_warnings(
    collection_id: str,
    collection_files: CollectionFiles,
    items: Sequence[Item],
    geometry_warnings: Sequence[dict[str, str]],
    repaired_count: int,
    broken_hrefs: Sequence[dict[str, str]],
    validation_warnings: Sequence[Problem] = (),
) -> WarningsItem | None:
    """Collect unowned files and other warnings into the collection metadata item."""
    root = collection_files.root
    unreadable_gis = collection_files.unreadable
    untracked = collection_files.untracked()
    nested_archives = collection_files.nested_archives()
    untracked.extend(_zip_in_zip(path for path in nested_archives if path not in collection_files.owned))
    hec_warnings = [record for item in items for record in item.hecstac_warnings]
    for record in unreadable_gis:
        LOGGER.warning("%s: %s", record["path"], record["message"])
    if not (
        untracked
        or hec_warnings
        or geometry_warnings
        or repaired_count
        or nested_archives
        or unreadable_gis
        or broken_hrefs
        or validation_warnings
    ):
        return None
    warning = WarningsItem.for_collection(collection_id)
    warning.warning_count = (
        len(untracked)
        + len(hec_warnings)
        + len(geometry_warnings)
        + len(nested_archives)
        + len(unreadable_gis)
        + len(broken_hrefs)
        + len(validation_warnings)
    )
    warning.properties[WARNING_COUNTS] = {
        "gis-datasets-unreadable": sum(record["kind"] == "dataset" for record in unreadable_gis),
        "gis-layers-unreadable": sum(record["kind"] == "layer" for record in unreadable_gis),
        "nested-archives": len(nested_archives),
        layout.UNTRACKED_ASSETS: len(untracked),
        layout.BROKEN_HREFS: len(broken_hrefs),
        "geometry-features-repaired": repaired_count,
    }
    if hec_warnings:
        warning.properties[WARNING_COUNTS]["hecstac-asset-warnings"] = len(hec_warnings)
    if validation_warnings:
        warning.properties[WARNING_COUNTS][layout.VALIDATION_WARNINGS] = len(validation_warnings)
    warning.reports = {
        UNTRACKED.name: untracked,
        BROKEN.name: list(broken_hrefs),
        HECSTAC.name: hec_warnings,
        VALIDATION.name: [{"path": problem.where, "message": problem.message} for problem in validation_warnings],
    }
    _add_record_assets(warning, root, [*geometry_warnings, *unreadable_gis, *_zip_in_zip(nested_archives)])
    return warning


def _zip_in_zip(paths: Iterable[str]) -> list[dict[str, str]]:
    """Describe each archive nested in another archive as a warning record."""
    return [{"path": path, "message": "zip-in-zip is not allowed"} for path in paths]


def _add_record_assets(warning: WarningsItem, root: Path, records: Sequence[dict[str, str]]) -> None:
    """Add one metadata asset for each warning record, pointing at the file it is about."""
    for record in records:
        path = record["path"]
        warning.assets[asset_key(warning.assets, path)] = create_asset(
            href=local_asset_href(root, path),
            path=path,
            title=PurePosixPath(path).name,
            role="metadata",
            description=record["message"],
        )
