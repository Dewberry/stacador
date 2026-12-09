"""Plan a catalog, apply selection and warning policy, and publish locally or through an S3 workspace."""

import logging
from pathlib import Path

from botocore.client import BaseClient

from stacador.ops.build.collection_assembly import publishable_collections
from stacador.ops.build.plan import CatalogPlan, plan_local_catalog
from stacador.ops.build.reports import collection_result
from stacador.ops.build.staging import S3Staging, Staging
from stacador.ops.build.write import LocalWriter, catalog_descriptors
from stacador.ops.configs.catalog import CatalogConfig
from stacador.ops.configs.selection import Selection, location_identity, select
from stacador.process_mgmt.metalog import OperationRun
from stacador.process_mgmt.summary import CollectionResult, OperationSummary
from stacador.stac import layout
from stacador.stac.validate import DocumentValidator
from stacador.stac.warnings import UNTRACKED
from stacador.utils.store import Store

LOGGER = logging.getLogger("stacador.build.run")


class BuildWarningError(ValueError):
    """Raised when `stac_valid.fail_on_unreadable_gis`, `fail_on_untracked_asset`, or `strict_hrefs` in catalog.yaml rejects a build.

    Nothing is published when this is raised.

    Attributes:
        plan: The rejected `CatalogPlan`, including its warning Items, for inspection.
    """

    def __init__(self, message: str, plan: CatalogPlan) -> None:
        """Retain the rejected plan for inspection without publishing partial output.

        Args:
            message: Why the build was rejected.
            plan: The plan that was rejected.
        """
        super().__init__(message)
        self.plan = plan


def build(
    catalog: str | Path | CatalogConfig,
    *,
    output_format: str = "parquet",
    collection: str | None = None,
    dry_run: bool = False,
    overwrite_current_no_increment: bool = False,
    store: Store | None = None,
    summary: OperationSummary | None = None,
) -> CatalogPlan:
    """Plan a catalog and publish all Collections, or one selected root or group with its children.

    Each Collection whose content changed gets the next version, such as `v1.2`, unless
    `overwrite_current_no_increment` is set. An unchanged Collection tree keeps its version. When a Collection is
    new, changed, or removed, the next versioned catalog and the stable root are written. S3 inputs are read in
    place, and only configuration, existing metadata, and outputs are staged locally.

    Args:
        catalog: Local path or `s3://` URI of catalog.yaml, or a `CatalogConfig` built in code.
        output_format: How Items are written, either `"parquet"` or `"json"`.
        collection: A `collection_solo_roots` entry or `collection_groups` name, copied exactly from
            catalog.yaml. Defaults to all Collections.
        dry_run: Plan and validate without writing any output (the CLI's `--dryrun`).
        overwrite_current_no_increment: Rewrite the current version instead of creating the next one.
        store: Storage access, local and S3. Defaults to a new `Store`.
        summary: When given, receives one result per Collection built or, during a dry run, planned.

    Returns:
        The `CatalogPlan` that was built, including its warning Items.

    Raises:
        BuildWarningError: A `fail_on_*` policy in catalog.yaml rejected the build.
        ValidationError: An ingested STAC document has a fatal structural or schema problem.
        ValueError: The catalog, a collection config, `collection`, or `output_format` is invalid.
        FileNotFoundError: A configured input root or collection.csv is missing.
    """
    store = store or Store()
    client = store.client
    config = catalog if isinstance(catalog, CatalogConfig) else CatalogConfig.from_file(catalog, client)
    selection = select(config, collection) if collection is not None else None
    arguments = {
        "format": output_format,
        "collection": collection,
        "dry_run": dry_run,
        "overwrite_current_no_increment": overwrite_current_no_increment,
    }
    with OperationRun(store, "build", config.metalog_url, config.lock_root_url, arguments, dry_run=dry_run) as record:
        return Build(
            config,
            client,
            selection=selection,
            output_format=output_format,
            dry_run=dry_run,
            overwrite_current=overwrite_current_no_increment,
            summary=summary,
            record=record,
        ).run()


class Build:
    """One run of `build`: plan a catalog, apply the selection and warning policy, write, and publish.

    The steps are the same for local and S3 catalogs. A `Staging` supplies the storage-specific parts.
    """

    def __init__(
        self,
        catalog: CatalogConfig,
        client: BaseClient,
        *,
        selection: Selection | None,
        output_format: str,
        dry_run: bool,
        overwrite_current: bool,
        summary: OperationSummary | None,
        record: OperationRun | None = None,
    ) -> None:
        """Keep the catalog and the options of this run, and reject an unknown output format before any work."""
        self.record = record
        if output_format not in {"json", "parquet"}:
            raise ValueError("output_format must be 'json' or 'parquet'")
        self.catalog = catalog
        self.client = client
        self.selection = selection
        self.output_format = output_format
        self.dry_run = dry_run
        self.overwrite_current = overwrite_current
        self.summary = summary
        self.validator = DocumentValidator(catalog.stac_valid, catalog.out_stac_version)

    def run(self) -> CatalogPlan:
        """Build, staging S3 inputs and outputs when the catalog uses S3, and clean up if the build fails."""
        catalog = self.catalog
        uses_s3 = catalog.output.is_s3 or any(root.is_s3 for root in catalog.collection_roots)
        staging = S3Staging(catalog, self.selection, self.client) if uses_s3 else Staging(catalog)
        try:
            return self._run(staging)
        except Exception:
            staging.abort()
            raise

    def _run(self, staging: Staging) -> CatalogPlan:
        """Run every step in order, handing the storage-specific parts to the staging."""
        catalog = self.catalog
        with staging.planning_environment():
            plan = plan_local_catalog(
                staging.planning_catalog,
                remote_sources=staging.remote_sources,
                published_output=catalog.output,
                s3_client=self.client,
                validator=self.validator,
            )
        staging.restore_sources(plan)
        full_plan = plan
        if self.selection is not None:
            plan = _select_collection(plan, self.selection)
        _enforce_warning_policy(plan)
        record = self.record
        if record is not None:
            record.acquire()
        staging.fetch_outputs(full_plan)
        writer = LocalWriter(
            plan,
            full_plan,
            self.overwrite_current,
            self.output_format,
            catalog.output,
            preserve_catalog_links=staging.preserve_catalog_links,
            protected_sources=staging.protected_sources,
            ffrd=staging.planning_catalog.ffrd,
            validator=self.validator,
            checkpoint=record.check if record is not None else None,
        )
        writer.protect_prebuilt_sources()
        descriptors = catalog_descriptors(staging.planning_catalog, self.client)
        if self.dry_run:
            _record(self.summary, [collection.result for collection in publishable_collections(plan.collections)])
            return staging.finish(plan)
        if record is not None:
            record.plan({"collections": [item.naming.id for item in publishable_collections(plan.collections)]})
        summaries, generated = writer.write(descriptors)
        if record is not None:
            record.check(force=True)
        staging.publish(summaries, generated)
        results = [collection_result(entry, catalog.output) for entry in summaries]
        _record(self.summary, results)
        if record is not None:
            record.summary = {"collections written": [result.collection_id for result in results]}
        return staging.finish(plan)


def _record(summary: OperationSummary | None, results: list[CollectionResult]) -> None:
    """Add finished collections to the Summary of Operation, if the caller wants one."""
    if summary is not None:
        summary.collections.extend(results)


def _select_collection(plan: CatalogPlan, selection: Selection) -> CatalogPlan:
    """Keep the planned Collections built from the selected root or group, with their children."""
    group = selection.group
    if group is not None:
        return CatalogPlan(
            plan.catalog, tuple(collection for collection in plan.collections if collection.group_name == group.name)
        )
    root = location_identity(selection.roots[0])
    matches = tuple(
        collection
        for collection in plan.collections
        if any(source.rstrip("/") == root or source.startswith(root + "/") for source in collection.source_roots)
    )
    if not matches:
        raise ValueError(f"No collections found for configured input path: {selection.entry!r}")
    return CatalogPlan(plan.catalog, matches)


def _enforce_warning_policy(plan: CatalogPlan) -> None:
    """Reject selected collections with warnings prohibited by the catalog."""
    failures = []
    settings = plan.catalog.stac_valid
    for collection in publishable_collections(plan.collections):
        warnings = collection.warnings
        if warnings is None:
            continue
        counts = warnings.counts
        if settings.fail_on_untracked_asset and counts.get(layout.UNTRACKED_ASSETS, 0):
            for record in warnings.records(UNTRACKED):
                LOGGER.warning("Untracked file in %s: %s", collection.naming.id, record["path"])
            failures.append(f"{collection.naming.id}: {counts[layout.UNTRACKED_ASSETS]} untracked files")
        unreadable = counts.get("gis-datasets-unreadable", 0) + counts.get("gis-layers-unreadable", 0)
        if settings.fail_on_unreadable_gis and unreadable:
            failures.append(f"{collection.naming.id}: {unreadable} unreadable GIS sources")
        broken = counts.get(layout.BROKEN_HREFS, 0)
        if settings.strict_hrefs and broken:
            failures.append(f"{collection.naming.id}: {broken} broken hrefs")
        if failures and settings.valid_failfast:
            break
    if failures:
        raise BuildWarningError("Build rejected warnings: " + ", ".join(failures), plan)
