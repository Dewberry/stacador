"""Promote a published catalog and its tracked data into the next promotion tier."""

import json
import logging
import threading
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from stacador.constants import PROMOTION_WORKERS_DEFAULT, PROMOTION_WORKERS_MAX, PROMOTION_WORKERS_MIN
from stacador.ops.configs.catalog import CatalogConfig
from stacador.ops.configs.selection import select
from stacador.ops.datafiles.operations import DataFileOperation, Outcome
from stacador.ops.datafiles.transforms import COPY_MODE
from stacador.ops.datafiles.transforms import execute as execute_datafile_operation
from stacador.ops.promote.history import RUN_ID, TierHistory
from stacador.ops.promote.locations import TierLocations
from stacador.ops.promote.plan import Plan, build_plan
from stacador.ops.promote.publish import Published, TierPublication
from stacador.ops.promote.run_log import CopyProgress, RunLog
from stacador.process_mgmt.metalog import tool_info
from stacador.process_mgmt.summary import CollectionResult, OperationSummary
from stacador.stac.published import PublishedCatalog, read_catalog
from stacador.stac.validate import DocumentValidator, Problem
from stacador.utils.paths import external
from stacador.utils.store import Store, timestamp

LOGGER = logging.getLogger("stacador.promote.run")

COPY_WORKERS = PROMOTION_WORKERS_DEFAULT


@dataclass(frozen=True)
class PromotionResult:
    """What one `promote` run did.

    Attributes:
        tier: The `title` of the tier that was promoted into.
        dry_run: True when the run only planned and wrote nothing.
        changed: True when a dry run would promote any Collection, or when a real run promoted or removed Collections.
        promoted: The keys of the Collections that were promoted or, in a dry run, would be promoted.
        counts: Labeled counts for the run. Dry runs use plan summary counts. A changed real run adds version and
            publication details. A real unchanged run has only `tier` and `note`.
    """

    tier: str
    dry_run: bool
    changed: bool
    promoted: tuple[str, ...]
    counts: Mapping[str, Any]


def _selected_keys(
    selector: str,
    catalog: CatalogConfig,
    published: PublishedCatalog,
    roots: Mapping[str, Sequence[str]],
    locations: TierLocations,
) -> set[str]:
    """Select collections by a root or group name exactly as written in catalog.yaml."""
    selection = select(catalog, selector)
    relative_roots = {locations.relative(root) for root in selection.roots}
    selected = {key for key in published.collections if relative_roots & set(roots[key])}
    if not selected:
        raise ValueError(f"No published collection was built from {selector!r}")
    pending = list(selected)
    while pending:
        parent = pending.pop()
        for child in published.collections:
            if child not in selected and published.parent_key(child) == parent:
                selected.add(child)
                pending.append(child)
    return selected


def _config_record(catalog: CatalogConfig) -> dict[str, Any]:
    return {
        "catalog_file": str(catalog.catalog_file),
        "out_catalog_root": catalog.output.value,
        "out_catalog_root_file": catalog.out_catalog_root_file,
        "out_catalog_semver_pattern": catalog.out_catalog_semver_pattern,
        "collection_solo_roots": [root.value for root in catalog.collection_solo_roots],
        "collection_groups": [
            {"name": group.name, "roots": [root.value for root in group.roots]} for group in catalog.collection_groups
        ],
        "promotion": [
            {
                "title": tier.title,
                "out_root": tier.out_root.value,
                "semver_pattern": tier.semver_pattern,
                **({"mode": tier.mode} if tier.mode != COPY_MODE else {}),
            }
            for tier in catalog.promotion_tiers
        ],
    }


class _Promotion:
    """One promotion run into one tier: read the source, plan, copy data, rewrite metadata, then publish.

    Attributes:
        plan: The plan, once made, so a failure record can say how far the run got.
    """

    def __init__(
        self,
        catalog: CatalogConfig,
        locations: TierLocations,
        history: TierHistory,
        source_catalog_url: str,
        *,
        selector: str | None,
        allow_data_overwrite: bool,
        dry_run: bool,
        summary: OperationSummary | None,
        workers: int = COPY_WORKERS,
        validator: DocumentValidator | None = None,
    ) -> None:
        """Keep the tier, its metalog, and the options of this run."""
        self.catalog = catalog
        self.locations = locations
        self.history = history
        self.store = history.store
        self.source_catalog_url = source_catalog_url
        self.selector = selector
        self.allow_data_overwrite = allow_data_overwrite
        self.dry_run = dry_run
        self.summary = summary
        self.workers = workers
        self.validator = validator or DocumentValidator.raising()
        self.plan: Plan | None = None
        self.source_warnings: dict[str, list[Problem]] = {}

    def run(self) -> PromotionResult:
        """Run every stage in order and return what the run did."""
        history = self.history
        if not self.dry_run:
            history.advance("lock")
            history.acquire()
        self._read_source()
        plan = self._make_plan()
        self._validate_source(plan)
        publication = self._publication(plan)
        if self.dry_run:
            history.advance("stage metadata")
            publication.stage()
            self._record(plan)
            return PromotionResult(
                self.locations.tier.title, True, bool(plan.promoted), tuple(plan.promoted), plan.summary()
            )
        removed = set(self.previous.state) - set(plan.reused) - set(plan.promoted)
        if self.previous.state and not plan.promoted and not removed:
            return self._nothing_changed()
        history.write_plan(self.version, plan.summary(), plan.records())
        self._execute_data(plan)
        history.advance("stage metadata")
        publication.stage()
        history.advance("publish")
        history.check(force=True)
        return self._complete(plan, publication.publish())

    def _read_source(self) -> None:
        """Read the source catalog, the last promotion's record, and the selection."""
        locations = self.locations
        self.history.advance("read source catalog")
        self.published = read_catalog(self.store.read, self.source_catalog_url, locations.source_stac)
        self.roots = {key: locations.relative_roots(doc) for key, doc in self.published.collections.items()}
        self.previous = self.history.previous()
        self.selected = (
            _selected_keys(self.selector, self.catalog, self.published, self.roots, locations)
            if self.selector
            else None
        )

    def _validate_source(self, plan: Plan) -> None:
        """Check the documents about to be promoted, so a fatal problem stops the run before any data is copied."""
        for key in plan.promoted:
            published = self.published.collections[key]
            scoped = self.validator.for_collection(key)
            for document in (published.document, *published.items):
                checked = document.to_dict()
                where = published.url if document is published.document else f"{published.url} item {document.id}"
                scoped.stamp_stac_version(checked, where, allow_older=True)
                document.stac_version = checked.get("stac_version")
            scoped.collection(published.document.to_dict(), where=published.url)
            for item in published.items:
                scoped.item(item.to_dict(), where=f"{published.url} item {item.id}")
        self.validator.finish()
        if self.catalog.stac_valid.valid_warntoitem:
            self.source_warnings = {key: self.validator.warnings_for(key) for key in plan.promoted}

    def _make_plan(self) -> Plan:
        """Pick the next version and decide what to promote, copy, and drop."""
        locations = self.locations
        self.history.advance("plan")
        self.version = self.history.next_version(locations.tier.series, locations.target_stac)
        self.plan = build_plan(
            self.store,
            self.published,
            self.roots,
            locations=locations,
            version=self.version,
            previous=self.previous,
            selected=self.selected,
            allow_data_overwrite=self.allow_data_overwrite,
        )
        LOGGER.info("Plan: %s", json.dumps(self.plan.summary()))
        return self.plan

    def _nothing_changed(self) -> PromotionResult:
        """Record a run that publishes nothing and uses no version."""
        result = {
            "tier": self.locations.tier.title,
            "note": "No source changes since the last promotion. No files were copied and no new catalog version was published",
        }
        self.history.unchanged(result["note"], result, self.previous)
        LOGGER.info(result["note"])
        return PromotionResult(self.locations.tier.title, False, False, (), result)

    def _execute_data(self, plan: Plan) -> None:
        """Run each planned data-file operation, several at a time."""
        mode = self.locations.tier.mode
        self.history.advance("copy data" if mode == COPY_MODE else "process data")
        operations = plan.operations
        runnable = [operation for operation in operations if operation.executable]
        progress = CopyProgress(
            len(runnable),
            sum(operation.size for operation in runnable),
            verb="Copied" if mode == COPY_MODE else "Processed",
            noun="files" if mode == COPY_MODE else "operations",
        )
        cancel = threading.Event()
        pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="data")
        try:
            futures = {pool.submit(self._execute_operation, operation, cancel): operation for operation in runnable}
            for future in as_completed(futures):
                future.result()
                progress.add(futures[future].size)
                self.history.check()
        finally:
            cancel.set()
            pool.shutdown(wait=True, cancel_futures=True)

    def _execute_operation(self, operation: DataFileOperation, cancel: threading.Event) -> None:
        execute_datafile_operation(operation, self.store, cancel)

    def _publication(self, plan: Plan) -> TierPublication:
        """Prepare the metadata half of the run, which stages and publishes the rewritten documents."""
        return TierPublication(
            plan,
            self.published,
            self.roots,
            self.locations,
            self.store,
            self.validator,
            run_id=self.history.run_id,
            source_catalog_url=self.source_catalog_url,
            log_url=self.history.url("COMPLETE"),
            root_file=self.catalog.out_catalog_root_file,
            ffrd=self.catalog.ffrd,
            source_warnings=self.source_warnings,
        )

    def _complete(self, plan: Plan, published: Published) -> PromotionResult:
        """Write the COMPLETE record and return what the run did."""
        self.history.advance("complete")
        result = {
            **plan.summary(),
            "tier": self.locations.tier.title,
            "source catalog": external(self.source_catalog_url),
            "published catalog": external(published.catalog_url),
            "metadata files written": published.files_written,
        }
        self.history.complete(
            self.version,
            result,
            plan.records(),
            plan.state(self.locations.target_root),
            self.previous,
            set(plan.reused),
        )
        LOGGER.info("Promotion complete: %s", json.dumps(result))
        self._record(plan)
        return PromotionResult(self.locations.tier.title, False, True, tuple(plan.promoted), result)

    def _record(self, plan: Plan) -> None:
        """Add each promoted collection, with its counts, to the Summary of Operation."""
        if self.summary is None:
            return
        records = plan.records()
        for key in plan.promoted:
            doc = self.published.collections[key]
            outcomes = [record["outcome"] for record in records if record["collection"] == key]
            assets = len(doc.document.assets) + sum(len(item.assets) for item in doc.items)
            self.summary.collections.append(
                CollectionResult(
                    doc.document.id,
                    {
                        "Count Items": len(doc.items),
                        "Count Assets": assets,
                        "Count Files Copied": outcomes.count(Outcome.COPY),
                        "Count Files Dropped": outcomes.count(Outcome.DROPPED),
                    },
                )
            )


def promote(
    catalog: str | Path | CatalogConfig,
    *,
    tier_title: str,
    collection: str | None = None,
    dry_run: bool = False,
    allow_data_overwrite: bool = False,
    store: Store | None = None,
    run_id: str | None = None,
    summary: OperationSummary | None = None,
    workers: int = COPY_WORKERS,
) -> PromotionResult:
    """Promote the published catalog and its tracked data files into one tier listed in catalog.yaml.

    The first tier promotes from `out_catalog_root` and each later tier from the one before it.
    Collections that did not change since the last promotion keep their version. Nothing is visible
    in the tier until its versioned catalog, such as `catalog-v1.3.json`, is written last.

    Args:
        catalog: Local path or `s3://` URI of catalog.yaml, or a `CatalogConfig` built in code.
        tier_title: The `title` of a tier under `promotion`.
        collection: A `collection_solo_roots` entry or `collection_groups` name. Defaults to all Collections.
        dry_run: Plan and report without writing anything or taking the lock.
        allow_data_overwrite: Replace target data files whose bytes differ instead of stopping.
        store: Storage access, local and S3. Defaults to a new `Store`.
        run_id: Identifier for the run's records, shaped like `20260101T000000Z.000`. Defaults to the current UTC
            timestamp.
        summary: When given, receives one result per Collection promoted or, during a dry run, selected to promote.
        workers: How many data files to copy at once.

    Returns:
        A `PromotionResult` with the tier, whether anything changed, the promoted Collection keys, and
        the run's labeled counts.

    Raises:
        PromotionError: The run had to stop, for example because a target data file differs and
            `allow_data_overwrite` is not set, or because promoted hrefs would point at nothing.
        ValidationError: A promoted STAC document has a fatal structural or schema problem.
        ValueError: The tier or selection is unknown, a tier `out_root` overlaps another location, or `run_id` is
            not shaped like a timestamp.
    """
    if (
        isinstance(workers, bool)
        or not isinstance(workers, int)
        or not PROMOTION_WORKERS_MIN <= workers <= PROMOTION_WORKERS_MAX
    ):
        raise ValueError(f"workers must be from {PROMOTION_WORKERS_MIN} through {PROMOTION_WORKERS_MAX}")
    store = store or Store()
    run_id = run_id or timestamp(datetime.now(timezone.utc))
    if not RUN_ID.fullmatch(run_id):
        raise ValueError(f"run_id must look like 20260101T000000Z.000, got {run_id!r}")
    config = catalog if isinstance(catalog, CatalogConfig) else CatalogConfig.from_file(catalog, store.client)
    locations = TierLocations.for_tier(config, tier_title)
    source_catalog_url = locations.source_catalog_url(store, config.out_catalog_root_file, config.out_catalog_series)
    history = TierHistory(
        store,
        locations.metalog,
        run_id,
        {
            "note": f"Promotion of {external(source_catalog_url)} into tier {tier_title} is running",
            "tmp_dir": external(locations.tmp_dir(run_id)),
            "tool": tool_info(),
            "command": {
                "tool": "promote",
                "args": {
                    "tier": tier_title,
                    "collection": collection,
                    "dry_run": dry_run,
                    "allow_data_overwrite": allow_data_overwrite,
                },
            },
            "catalog_config": _config_record(config),
        },
        lock_root=config.lock_root_url,
    )
    run_log = RunLog(history, keep=not dry_run)
    promotion = _Promotion(
        config,
        locations,
        history,
        source_catalog_url,
        selector=collection,
        allow_data_overwrite=allow_data_overwrite,
        dry_run=dry_run,
        summary=summary,
        workers=workers,
        validator=DocumentValidator(config.stac_valid, config.out_stac_version),
    )
    try:
        return promotion.run()
    except BaseException as error:
        if not dry_run and history.lock_written:
            plan = promotion.plan
            history.fail(error, plan.version if plan else None, plan.records() if plan else None)
        raise
    finally:
        run_log.close()
