"""Rewrite promoted Collections and Items so every href points at the tier."""

import posixpath
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

from stacador.constants import (
    CSV_MEDIA_TYPE,
    GEOJSON_MEDIA_TYPE,
    JSON_MEDIA_TYPE,
    PARQUET_TYPE,
    PREDECESSOR_REL,
    PROMOTED_FROM_REL,
    PROMOTION_RUN_ID,
    PROMOTION_SOURCE_ROOTS,
    WARNING_COUNTS,
)
from stacador.ops.datafiles.operations import Outcome
from stacador.ops.promote.plan import Plan
from stacador.ops.promote.publish.catalogs import previous_in_tier
from stacador.ops.promote.publish.context import PublicationContext
from stacador.ops.promote.publish.staged_files import StagedFiles
from stacador.stac import layout
from stacador.stac.items import Item, report_asset
from stacador.stac.links import UP_RELS, Link, relinked
from stacador.stac.navigation import set_predecessors
from stacador.stac.published import PublishedCollection
from stacador.stac.serialize import serialize_geoparquet, serialize_json, warnings_csv
from stacador.utils.paths import external, is_store_href, relative, resolve


def _rewrite_href(
    href: str,
    base: str,
    document_target: str,
    doc_map: Mapping[str, str],
    plan: Plan,
    *,
    is_asset: bool,
) -> str:
    """Point an href at its promoted copy, or at its absolute source when it was not copied."""
    if not is_store_href(href):
        return href
    url = resolve(base, href)
    if url in doc_map:
        return relative(document_target, doc_map[url])
    target = plan.asset_target(url) if is_asset else None
    if target is not None:
        return external(target) if urlsplit(href).scheme else relative(document_target, target)
    return external(url)


class CollectionRewriter:
    """Rewrite one promoted Collection, its Items, and its reports so every href points at the tier, and stage the files."""

    def __init__(
        self,
        doc: PublishedCollection,
        source_roots: Sequence[str],
        context: PublicationContext,
        staged: StagedFiles,
    ) -> None:
        """Work out where the Collection and its Items land in the tier."""
        plan = context.plan
        self.doc = doc
        self.plan = plan
        self.doc_map = context.doc_map
        self.store = context.store
        self.source_roots = source_roots
        self.target_catalog = context.target_catalog
        self.run_id = context.run_id
        self.staged = staged
        self.version = plan.version
        self.target = plan.targets[doc.key]
        self.directory = self.target.rsplit("/", 1)[0] + "/"
        self.document = doc.document.copy()
        self.collection_id = self.document.id
        self.parquet_target = (
            self.directory + layout.items_parquet(self.collection_id, self.version) if doc.parquet_url else None
        )
        self.item_targets = {
            url: self.directory + layout.item_json(item_id, self.version) for url, item_id in doc.item_urls.items()
        }
        self.item_sources = {item_id: url for url, item_id in doc.item_urls.items()}
        self.local_map = {
            **context.doc_map,
            **({doc.parquet_url: self.parquet_target} if doc.parquet_url and self.parquet_target else {}),
            **self.item_targets,
        }
        self.validation = [
            {"path": problem.where, "message": problem.message}
            for problem in context.validation_warnings.get(doc.key, [])
        ]
        self.missing = [
            {
                "path": external(url),
                "message": "Asset source not found, href points where promotion would have copied it"
                if plan.asset_target(url) is not None
                else "Link target not found, href points at the source",
            }
            for url in plan.missing.get(doc.key, [])
        ]

    def rewrite(self) -> None:
        """Stage the promoted Collection, its Items, and its reports."""
        self._rewrite_document()
        items = [self._rewrite_item(item) for item in self.doc.items if item.metadata_kind != layout.STAC_CONFIG]
        dropped_item = self._dropped_assets_item()
        if dropped_item is not None:
            items.append(dropped_item)
        if self.validation and not any(item.metadata_kind == layout.WARNINGS for item in items):
            items.append(self._new_warnings_item())
        self._stage(items)

    def _rewrite_document(self) -> None:
        """Stamp the Collection with its promotion and point its links and assets at the tier."""
        document, doc, target = self.document, self.doc, self.target
        document.extra_fields["version"] = self.version.as_str()
        document.extra_fields[PROMOTION_RUN_ID] = self.run_id
        document.extra_fields[PROMOTION_SOURCE_ROOTS] = list(self.source_roots)
        links = []
        for link in document.links:
            if link.rel == "self":
                links.append(relinked(link, posixpath.basename(target)))
            elif link.rel == "root":
                links.append(relinked(link, relative(target, self.target_catalog)))
            elif link.rel in {"child", "parent"}:
                url = resolve(doc.url, link.href)
                if url in self.doc_map:
                    links.append(relinked(link, relative(target, self.doc_map[url])))
                elif link.rel == "parent":
                    links.append(relinked(link, relative(target, self.target_catalog)))
            elif link.rel == PREDECESSOR_REL:
                continue
            else:
                href = _rewrite_href(link.href, doc.url, target, self.local_map, self.plan, is_asset=False)
                links.append(relinked(link, href))
        links.append(Link(PROMOTED_FROM_REL, external(doc.url), JSON_MEDIA_TYPE))
        document.links = links
        previous = previous_in_tier(self.store, self.directory, layout.collection_version, self.version)
        set_predecessors(document, [previous] if previous else [])
        for asset in document.assets.values():
            asset.href = _rewrite_href(asset.href, doc.url, target, self.local_map, self.plan, is_asset=True)

    def _item_location(self, item: Item) -> tuple[str, str]:
        """Return the URL the Item's relative hrefs resolve against, and where its document will be."""
        if self.doc.item_urls:
            base = self.item_sources.get(item.id, self.doc.url)
            return base, self.item_targets.get(base, self.target)
        return self.doc.parquet_url or self.doc.url, self.parquet_target or self.target

    def _rewrite_item(self, source_item: Item) -> Item:
        """Copy one Item with its assets and links pointed at the tier."""
        item = source_item.copy()
        base, document_path = self._item_location(item)
        if item.metadata_kind == layout.WARNINGS:
            self._rewrite_warnings_item(item, base)
        else:
            for asset in item.assets.values():
                asset.href = _rewrite_href(asset.href, base, document_path, self.local_map, self.plan, is_asset=True)
        links = []
        for link in item.links:
            if link.rel == "collection":
                links.append(relinked(link, relative(document_path, self.target)))
            elif link.rel not in UP_RELS:
                href = _rewrite_href(link.href, base, document_path, self.local_map, self.plan, is_asset=False)
                links.append(relinked(link, href))
        item.links = links
        return item

    def _rewrite_warnings_item(self, item: Item, base: str) -> None:
        """Copy the warning reports into the tier and replace the broken-hrefs report with this promotion's."""
        for name, asset in list(item.assets.items()):
            url = resolve(base, asset.href)
            report = layout.report_of(url)
            if report and report.kind in {layout.BROKEN_HREFS, layout.VALIDATION_WARNINGS}:
                del item.assets[name]
            elif report:
                report_target = self.directory + layout.report_file(report.item_id, self.version, report.kind)
                self.staged.add(report_target, self.store.read(url), CSV_MEDIA_TYPE)
                asset.href = external(report_target)
            else:
                asset.href = external(url)
        counts = item.properties.get(WARNING_COUNTS)
        if isinstance(counts, dict):
            counts[layout.BROKEN_HREFS] = len(self.missing)
            counts.pop(layout.VALIDATION_WARNINGS, None)
            if self.validation:
                counts[layout.VALIDATION_WARNINGS] = len(self.validation)
        if self.missing:
            report_target = self.directory + layout.report_file(item.id, self.version, layout.BROKEN_HREFS)
            self.staged.add(report_target, warnings_csv(self.missing, quote_all=True), CSV_MEDIA_TYPE)
            item.assets[f"{layout.BROKEN_HREFS}.csv"] = report_asset(
                external(report_target), "Broken hrefs", "Asset and link targets that were missing at promotion"
            )
        if self.validation:
            self._add_validation_report(item)

    def _add_validation_report(self, item: Item) -> None:
        """Stage this promotion's validation warnings as a report asset of a Warnings Item."""
        report_target = self.directory + layout.report_file(item.id, self.version, layout.VALIDATION_WARNINGS)
        self.staged.add(report_target, warnings_csv(self.validation, quote_all=True), CSV_MEDIA_TYPE)
        item.assets[f"{layout.VALIDATION_WARNINGS}.csv"] = report_asset(
            external(report_target), "Validation warnings", "Problems in the source STAC documents that were tolerated"
        )

    def _new_warnings_item(self) -> Item:
        """Create the Warnings Item for a Collection whose source had none."""
        item = self._metadata_item(layout.WARNINGS, "Warnings")
        item.properties[WARNING_COUNTS] = {layout.VALIDATION_WARNINGS: len(self.validation)}
        self._add_validation_report(item)
        return item

    def _metadata_item(self, kind: str, title: str) -> Item:
        """Create a metadata Item of this Collection that links back to it."""
        item = Item.for_source(self.collection_id, kind, title, "metadata")
        item_path = self.parquet_target or self.directory + layout.item_json(item.id, self.version)
        item.links = [Link("collection", relative(item_path, self.target), JSON_MEDIA_TYPE)]
        return item

    def _dropped_assets_item(self) -> Item | None:
        """Report the source files promotion did not copy as a metadata Item, or None when there are none."""
        dropped = [
            record
            for record in self.plan.records()
            if record["collection"] == self.doc.key and record["outcome"] == Outcome.DROPPED
        ]
        if not dropped:
            return None
        item = self._metadata_item(layout.DROPPED_ASSETS, "Dropped Assets")
        report_target = self.directory + layout.report_file(item.id, self.version, layout.DROPPED_ASSETS)
        rows = [{"path": record["src_path"], "message": "Not copied by promotion"} for record in dropped]
        self.staged.add(report_target, warnings_csv(rows, quote_all=True), CSV_MEDIA_TYPE)
        item.properties["dropped-count"] = len(dropped)
        item.assets[f"{layout.DROPPED_ASSETS}.csv"] = report_asset(
            external(report_target),
            "Dropped assets",
            "Source files that promotion did not copy, with absolute source paths",
        )
        return item

    def _stage(self, items: list[Item]) -> None:
        """Stage the Items (one Parquet file or one JSON file each) and then the Collection."""
        document, directory, target = self.document, self.directory, self.target
        if self.parquet_target:
            self.staged.add(
                self.parquet_target,
                serialize_geoparquet([item.to_dict() for item in items], document.to_dict()),
                PARQUET_TYPE,
            )
        elif self.doc.item_urls:
            for item in items:
                item_target = directory + layout.item_json(item.id, self.version)
                item.links = [
                    Link("self", posixpath.basename(item_target), GEOJSON_MEDIA_TYPE),
                    *[link for link in item.links if link.rel != "self"],
                ]
                self.staged.add(item_target, serialize_json(item.to_dict()), GEOJSON_MEDIA_TYPE)
            document.links = [link for link in document.links if link.rel != "item"] + [
                Link(
                    "item",
                    relative(target, directory + layout.item_json(item.id, self.version)),
                    GEOJSON_MEDIA_TYPE,
                )
                for item in items
            ]
        self.staged.add(target, serialize_json(document.to_dict()), JSON_MEDIA_TYPE)
