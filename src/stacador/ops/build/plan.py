"""Discover and validate collection configuration trees for a catalog build."""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any

import pystac
from botocore.client import BaseClient

from stacador.constants import (
    COLLECTION_CSV_FILENAME,
    DEFAULT_ASSET_ROLE,
)
from stacador.ops.build.geometry import GeometryRules, apply_source_item_geometry
from stacador.ops.build.hrefs import check_hrefs
from stacador.ops.build.inventory import CollectionFiles, inventory
from stacador.ops.build.items import ItemPlanner
from stacador.ops.build.paths import asset_key as _asset_key
from stacador.ops.build.paths import local_asset_href as _local_asset_href
from stacador.ops.build.paths import rule_asset, rule_link
from stacador.ops.build.sidecars import attach_sidecars
from stacador.ops.build.warnings import collect_warnings
from stacador.ops.configs.catalog import CatalogConfig, Location
from stacador.ops.configs.collection import CollectionConfig, child_packages, package_roots
from stacador.ops.configs.rules import HECSTACRASItem, Item
from stacador.ops.prebuilt import PrebuiltCollections
from stacador.ops.provenance import SourceProvenance
from stacador.ops.skeleton import find_skeleton
from stacador.process_mgmt.summary import CollectionResult
from stacador.stac import layout
from stacador.stac.collections import Collection
from stacador.stac.hecstac.builder import require_hecstac
from stacador.stac.items import Item as StacItem
from stacador.stac.items import create_asset, create_collection
from stacador.stac.links import Link, stac_version_key
from stacador.stac.validate import DocumentValidator
from stacador.stac.warnings import WarningsItem
from stacador.utils import naming
from stacador.utils.gis import (
    collecting_reader_notes,
)

LOGGER = logging.getLogger("stacador.build.plan")

__all__ = ["CatalogPlan", "PlannedCollection", "plan_local_catalog"]


@dataclass(frozen=True)
class PlannedCollection:
    """One planned Collection: its Items, assets, links, and the child Collections it owns.

    Attributes:
        root: The local folder holding its collection.csv.
        config: The parsed collection.csv and collection-config.yaml.
        children: Planned `ChildCollection` Collections.
        items: STAC Items built from the CSV rules.
        collection: The Collection document as planned. Its version and navigation links are decided when it is
            written. Its extent covers its Items and child Collections unless a skeleton or PrebuiltCollection gave one.
        group_name: The `collection_groups` name when the root belongs to a group.
        metadata_items: Generated Items such as the Warnings Item.
    """

    root: Path
    config: CollectionConfig
    children: Sequence["PlannedCollection"]
    items: Sequence[StacItem]
    collection: Collection
    group_name: str | None = None
    metadata_items: Sequence[StacItem] = ()
    planning_seconds: float = field(default=0.0, repr=False, compare=False)
    started_at: datetime | None = field(default=None, repr=False, compare=False)
    ended_at: datetime | None = field(default=None, repr=False, compare=False)
    output_path: str | None = field(default=None, repr=False, compare=False)
    prebuilt_sources: Sequence[str] = field(default=(), repr=False, compare=False)
    prebuilt_dependencies: Sequence[str] = field(default=(), repr=False, compare=False)

    @property
    def warnings(self) -> WarningsItem | None:
        """Return this Collection's warning report Item.

        Returns:
            The generated `WarningsItem`, or `None` when the Collection had no warnings.
        """
        return next((item for item in self.metadata_items if isinstance(item, WarningsItem)), None)

    @property
    def assets(self) -> dict[str, pystac.Asset]:
        """Return the Collection-level assets by key."""
        return self.collection.assets

    @property
    def links(self) -> list[pystac.Link]:
        """Return the Collection's links."""
        return self.collection.links

    @property
    def naming(self) -> naming.CollectionNaming:
        """Return the values that control this Collection's published names.

        Returns:
            The Collection naming decision for its ID and output folder.
        """
        return naming.CollectionNaming(
            self.root,
            self.group_name,
            {"id": self.collection.id},
            self.output_path,
            self.config.settings.get("out_prefix"),
        )

    @property
    def source_roots(self) -> list[str]:
        """Return the input roots recorded by the stac-config Item."""
        config = next((item for item in self.metadata_items if item.metadata_kind == layout.STAC_CONFIG), None)
        return config.properties["source_roots"] if config else []

    @property
    def result(self) -> CollectionResult:
        """Count what preprocessing produced, with its timing, for the completion message and the summary."""
        warning = self.warnings
        assets = len(self.assets) + sum(len(item.assets) for item in (*self.metadata_items, *self.items))
        return CollectionResult(
            self.naming.id,
            {
                "Count Items": len(self.metadata_items) + len(self.items),
                "Count Assets": assets,
                "Count Warnings": warning.total if warning else 0,
                "Count Untracked Assets": warning.counts[layout.UNTRACKED_ASSETS] if warning else 0,
            },
            self.started_at,
            self.ended_at,
            self.planning_seconds,
        )


@dataclass(frozen=True)
class CatalogPlan:
    """The validated Collection trees that a catalog configuration selects, ready to write.

    Attributes:
        catalog: The configuration the plan was made from.
        collections: One `PlannedCollection` per outermost Collection, each with its children.
    """

    catalog: CatalogConfig
    collections: Sequence[PlannedCollection]
    workspace: Any = field(default=None, repr=False, compare=False)


def plan_local_catalog(
    catalog: CatalogConfig,
    *,
    remote_sources: Mapping[Path, str] | None = None,
    published_output: Location | None = None,
    s3_client: BaseClient | None = None,
    validator: DocumentValidator | None = None,
) -> CatalogPlan:
    """Discover the local Collection roots of a catalog and plan each one with its child Collections.

    This reads and validates everything a build would, but writes no output.

    Args:
        catalog: The loaded catalog configuration.
        remote_sources: Local folders that were staged from S3, mapped to their `s3://` origin.
        published_output: Where the output will be published, when it differs from `catalog.output`.
        s3_client: A boto3 S3 client, used to check `s3://` hrefs.
        validator: Checks the documents the plan ingests. Defaults to one made from `catalog.stac_valid`.

    Returns:
        The plan, with one `PlannedCollection` per outermost Collection.

    Raises:
        FileNotFoundError: A configured root is not a folder.
        ValidationError: An ingested document has a fatal problem. Every one found is named.
        ValueError: A root has no collection.csv, or a collection config is invalid.
        NotImplementedError: A root is an `s3://` location. Use `build` for S3 inputs.
    """
    packages = package_roots(catalog)
    _require_hecstac_when_used(packages)
    provenance = SourceProvenance(remote_sources or {}, s3_client)
    validator = validator or DocumentValidator(catalog.stac_valid, catalog.out_stac_version)
    planned_collections = [
        _CollectionPlanner(
            package, group_name, False, catalog, provenance, published_output or catalog.output, validator
        ).plan()
        for package, group_name in packages
    ]
    validator.finish()
    return CatalogPlan(catalog, tuple(planned_collections))


def _require_hecstac_when_used(packages: Sequence[tuple[Path, str | None]]) -> None:
    """Fail before any GIS work when a HECSTACRASItem row needs HEC-STAC and it is not installed."""
    for package, _ in packages:
        for csv_path in package.rglob(COLLECTION_CSV_FILENAME):
            if any(isinstance(rule.ruleset, HECSTACRASItem) for rule in CollectionConfig.read_rules(csv_path)):
                require_hecstac()
                return


class _CollectionPlanner:
    """Plan one collection root and, recursively, the ChildCollection roots it declares."""

    def __init__(
        self,
        root: Path,
        group_name: str | None,
        is_child: bool,
        catalog: CatalogConfig,
        provenance: SourceProvenance,
        published_output: Location,
        validator: DocumentValidator,
    ) -> None:
        """Resolve the root."""
        self.root = root.resolve()
        self.group_name = group_name
        self.is_child = is_child
        self.catalog = catalog
        self.provenance = provenance
        self.published_output = published_output
        self.validator = validator
        self.csv_source = provenance.read_location(self.root / "collection.csv")

    def plan(self) -> PlannedCollection:
        """Preprocess this collection, report what the readers warned about, then plan its children."""
        with collecting_reader_notes() as notes:
            planned, child_roots = self._preprocess()
        for line in notes.lines():
            LOGGER.warning("Collection %s: %s", planned.result.collection_id, line)
        LOGGER.info(planned.result.line("Preprocessed"))
        children = [
            _CollectionPlanner(
                child, None, True, self.catalog, self.provenance, self.published_output, self.validator
            ).plan()
            for child in child_roots
        ]
        return replace(planned, children=tuple(children))

    def _preprocess(self) -> tuple[PlannedCollection, list[Path]]:
        """Run every stage that reads this collection's own files, and return it without children."""
        started = perf_counter()
        started_at = datetime.now(timezone.utc)
        root, provenance = self.root, self.provenance
        validator = self.validator.for_collection(root.as_posix())
        collection_id = naming.collection_id(None, self.group_name, root)
        LOGGER.info("Preprocessing collection %s from %s", collection_id, self.csv_source)
        skeleton_metadata, skeleton_path = find_skeleton(
            self.catalog, root, self.group_name, self.csv_source, self.published_output, provenance.client
        )
        prebuilt = PrebuiltCollections.load(
            root,
            provenance,
            in_child_collection=self.is_child,
            group_name=self.group_name,
            collection_id=collection_id,
            validator=validator,
        )
        config, collection_id = self._load_config(skeleton_metadata, prebuilt, collection_id)
        child_roots = child_packages(config, root)
        child_prefixes = list(dict.fromkeys(child.relative_to(root).as_posix() + "/" for child in child_roots))

        # Plan Items from the inventoried files, then give them their geometry.
        collection_files = inventory(root, config, child_prefixes, provenance)
        geometry_rules = GeometryRules.from_config(config)
        items = ItemPlanner(config, collection_id, collection_files, geometry_rules, provenance, validator).plan()
        geometry_warnings, repaired_count = apply_source_item_geometry(
            geometry_rules.source, root, collection_files, items, provenance
        )

        # Collection-level content comes from the rules and from any PrebuiltCollection.
        collection = self._collection_content(
            config, collection_files, prebuilt, skeleton_metadata, collection_id, items
        )
        config_item = self._config_item(config, collection_id)
        self._claim_files(config, collection_files, collection, items, prebuilt)
        attach_sidecars(config, collection_files, items, collection, provenance)

        warning_item = self._warnings_item(
            collection_id, collection_files, items, collection, geometry_warnings, repaired_count, validator
        )
        metadata_items = [config_item] if warning_item is None else [config_item, warning_item]
        item_ids = [item.id for item in (*metadata_items, *items)]
        if len(item_ids) != len(set(item_ids)):
            raise ValueError(f"Duplicate item identifiers in collection {collection_id!r}")
        planning_seconds = perf_counter() - started
        planned = PlannedCollection(
            root=root,
            config=config,
            children=(),
            items=tuple(items),
            collection=collection,
            group_name=self.group_name,
            metadata_items=tuple(metadata_items),
            planning_seconds=planning_seconds,
            started_at=started_at,
            ended_at=datetime.now(timezone.utc),
            output_path=skeleton_path,
            prebuilt_sources=prebuilt.names,
            prebuilt_dependencies=prebuilt.dependencies,
        )
        return planned, child_roots

    def _warnings_item(
        self,
        collection_id: str,
        collection_files: CollectionFiles,
        items: Sequence[StacItem],
        collection: Collection,
        geometry_warnings: Sequence[dict[str, str]],
        repaired_count: int,
        validator: DocumentValidator,
    ) -> StacItem | None:
        """Report what is broken or left over as a Warnings Item, or None when nothing is."""
        broken_hrefs = check_hrefs(
            self.root, collection_files.files, collection_files.directories, self.provenance, collection, items
        )
        return collect_warnings(
            collection_id,
            collection_files,
            items,
            geometry_warnings,
            repaired_count,
            broken_hrefs,
            validator.warnings_for(self.root.as_posix()) if self.catalog.stac_valid.valid_warntoitem else (),
        )

    def _load_config(
        self, skeleton_metadata: dict[str, Any] | None, prebuilt: PrebuiltCollections, collection_id: str
    ) -> tuple[CollectionConfig, str]:
        """Load collection-config.yaml and settle the Collection ID: skeleton, else PrebuiltCollection, else folder."""
        config = CollectionConfig.from_directory(
            self.root,
            skeleton_metadata=skeleton_metadata,
            fallback_description=prebuilt.primary.document.description if prebuilt else None,
        )
        skeleton_id = config.skeleton_metadata.get("id")
        if isinstance(skeleton_id, str) and skeleton_id.strip():
            return config, skeleton_id
        if prebuilt and self.group_name is None:
            return config, prebuilt.primary.document.id
        return config, collection_id

    def _collection_content(
        self,
        config: CollectionConfig,
        collection_files: CollectionFiles,
        prebuilt: PrebuiltCollections,
        skeleton_metadata: dict[str, Any] | None,
        collection_id: str,
        items: list[StacItem],
    ) -> Collection:
        """Build the Collection with its assets and links, adding each PrebuiltCollection's Items to `items` in place."""
        assets = _plan_collection_assets(config, self.root, collection_files)
        links: list[pystac.Link] = list(_plan_collection_links(config, self.root))
        prebuilt.contribute(assets, links, items, collection_id)
        metadata = prebuilt.merge_metadata(skeleton_metadata, items, collection_id) if prebuilt else skeleton_metadata
        collection = create_collection(
            collection_id,
            config.description.text,
            layout.INITIAL_VERSION.as_str(),
            layout.collection_file(layout.INITIAL_VERSION),
            assets,
            links,
            metadata,
            items,
            stac_version=max(
                (version for version in (prebuilt.stac_version, self.catalog.out_stac_version) if version is not None),
                key=stac_version_key,
            )
            if prebuilt
            else self.catalog.out_stac_version,
        )
        # Where the file lands, and so its own href, is decided when it is written.
        collection.links = [link for link in collection.links if link.rel != "self"]
        return collection

    def _config_item(self, config: CollectionConfig, collection_id: str) -> StacItem:
        """Describe the collection.csv and item.csv files that configured this collection as a metadata Item."""
        item = StacItem.for_source(collection_id, layout.STAC_CONFIG, "STAC Config", "metadata")
        paths = ["collection.csv"] + sorted(
            f"{rule.path.pattern.rstrip('/')}/item.csv"
            for rule in config.rules
            if rule.from_item_file and isinstance(rule.ruleset, Item)
        )
        csv_source = self.csv_source
        item.properties["source_roots"] = [
            csv_source.removesuffix("collection.csv") if isinstance(csv_source, str) else self.root.as_uri() + "/"
        ]
        for path in paths:
            item.assets[_asset_key(item.assets, path)] = create_asset(
                href=self.provenance.published_href(_local_asset_href(self.root, path)),
                path=path,
                title=path,
                role="metadata",
                description="STAC configuration rules",
            )
        return item

    def _claim_files(
        self,
        config: CollectionConfig,
        collection_files: CollectionFiles,
        collection: Collection,
        items: Sequence[StacItem],
        prebuilt: PrebuiltCollections,
    ) -> None:
        """Claim every input file that a rule, an asset href, or an inherited asset name accounts for."""
        files = collection_files.files
        for rule in config.collection_assets:
            collection_files.claim(collection_files.match(rule.path, files_only=True))
        paths_by_href = collection_files.href_index(files, self.provenance)
        assets = (*collection.assets.values(), *(asset for item in items for asset in item.assets.values()))
        for asset in assets:
            if asset.href in paths_by_href:
                collection_files.claim([paths_by_href[asset.href]])
        if prebuilt:
            inherited_paths = prebuilt.inherited_asset_paths(files)
            collection_files.claim(inherited_paths)
            LOGGER.info("Recognized %d input files by unambiguous inherited asset names", len(inherited_paths))


def _plan_collection_assets(
    config: CollectionConfig,
    collection_root: Path,
    collection_files: CollectionFiles,
) -> dict[str, pystac.Asset]:
    """Create collection-level assets from matching local files."""
    assets: dict[str, pystac.Asset] = {}
    for rule in config.collection_assets:
        if rule.path.pattern.endswith("/"):
            raise ValueError(f"CollectionAsset rule must target files: {rule.path.pattern!r}")
        for source_path in collection_files.match(rule.path, files_only=True):
            assets[_asset_key(assets, source_path)] = rule_asset(collection_root, source_path, rule, DEFAULT_ASSET_ROLE)
    return assets


def _plan_collection_links(
    config: CollectionConfig,
    collection_root: Path,
) -> Sequence[Link]:
    """Create collection-level links from configured link rows."""
    return tuple(rule_link(collection_root, rule) for rule in config.collection_links)
