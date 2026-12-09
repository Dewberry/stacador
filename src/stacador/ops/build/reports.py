"""Publish the warning report CSVs and describe a published collection for the summary."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from stacador.ops.build.plan import PlannedCollection
from stacador.ops.configs.catalog import Location
from stacador.process_mgmt.summary import CollectionResult
from stacador.semver import SemVer
from stacador.stac import layout
from stacador.stac.items import Item, report_asset
from stacador.stac.serialize import warnings_csv
from stacador.stac.warnings import REPORTS, WarningsItem


@dataclass
class CollectionSummary:
    """What was published for one Collection, for the Summary of Operation."""

    result: CollectionResult
    collection_path: Path
    input_paths: Sequence[str]
    previous_version: SemVer | None
    current_version: SemVer
    warning_counts: Mapping[str, int]
    report_paths: Mapping[str, Path]
    prebuilt_sources: Sequence[str]


def stage_reports(
    item: Item,
    directory: Path,
    version: SemVer,
    staged: dict[Path, bytes],
    output_root: Path,
    published_output: Location,
) -> None:
    """Stage warning CSV assets belonging to a Warnings Item."""
    if not isinstance(item, WarningsItem):
        return
    warnings = item
    for report in REPORTS:
        records = warnings.records(report)
        if records:
            path = directory / layout.report_file(item.id, version, report.name)
            staged[path] = warnings_csv(records)
            href = (
                f"{published_output.value.rstrip('/')}/{path.relative_to(output_root).as_posix()}"
                if published_output.is_s3
                else path.resolve().as_uri()
            )
            item.assets[f"{report.name}.csv"] = report_asset(href, report.title, report.description)


def summary(
    collection: PlannedCollection,
    collection_path: Path,
    output_root: Path,
    version: SemVer,
    previous_version: SemVer | None,
) -> CollectionSummary:
    """Find the published collection path, source roots, and warning report paths."""
    directory = collection_path.parent
    warnings = collection.warnings
    report_paths = {
        report.name: (directory / layout.report_file(warnings.id, version, report.name)).relative_to(output_root)
        for report in REPORTS
        if warnings and warnings.records(report)
    }
    return CollectionSummary(
        collection.result,
        collection_path.relative_to(output_root),
        collection.source_roots,
        previous_version,
        version,
        warnings.counts if warnings else {},
        report_paths,
        collection.prebuilt_sources,
    )


def _published_path(path: Path, output: Location) -> str:
    """Resolve an output-relative path to its published local path or S3 URI."""
    if output.is_s3:
        return f"{output.value.rstrip('/')}/{path.as_posix()}"
    return str(output.local_path / path)


def collection_result(collection: CollectionSummary, output: Location) -> CollectionResult:
    """Add the published inputs, outputs, reports, prebuilt sources, and version to a collection's result."""
    lines = ["    Inputs:", *(f"        {path}" for path in collection.input_paths)]
    lines.append(f"    Outputs: {_published_path(collection.collection_path, output)}")
    report = collection.report_paths.get(layout.UNTRACKED_ASSETS)
    if report:
        lines.append(f"        Untracked Assets CSV: {_published_path(report, output)}")
    for key, count in collection.warning_counts.items():
        if key == layout.UNTRACKED_ASSETS or not count:
            continue
        report_name = {
            "hecstac-asset-warnings": layout.HECSTAC_WARNINGS,
            layout.BROKEN_HREFS: layout.BROKEN_HREFS,
            layout.VALIDATION_WARNINGS: layout.VALIDATION_WARNINGS,
        }.get(key)
        report = collection.report_paths.get(report_name) if report_name else None
        suffix = f" (See: {_published_path(report, output)})" if report else ""
        if key == "geometry-features-repaired":
            suffix += " (not counted as warnings)"
        lines.append(f"        {key.replace('-', ' ').title()}: {count}{suffix}")
    accounted = sum(count for key, count in collection.warning_counts.items() if key != "geometry-features-repaired")
    if collection.result.counts["Count Warnings"] > accounted:
        lines.append(f"        Other Warnings: {collection.result.counts['Count Warnings'] - accounted}")
    if collection.prebuilt_sources:
        lines.append("    Pre-Built Collections:")
        lines.extend(f"        {source}" for source in collection.prebuilt_sources)
    version_status = (
        "no change"
        if collection.previous_version == collection.current_version
        else f"prev: {collection.previous_version or 'none'}"
    )
    lines.append(f"    Version: {collection.current_version} ({version_status})")
    return replace(collection.result, details=lines)
