"""Stage, validate, and write a plan's Collections, Items, reports, and catalog beneath the local output root."""

import hashlib
import json
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import pystac
from botocore.client import BaseClient

from stacador.constants import (
    BUILD_CATALOG_TYPE,
    CATALOG_DESCRIPTORS,
    COLLECTION_SIGNATURE,
    FFRD,
    FFRD_DECISION_STATUS,
    GEOJSON_MEDIA_TYPE,
    JSON_MEDIA_TYPE,
    PARQUET_TYPE,
)
from stacador.ops.build.collection_assembly import publishable_collections
from stacador.ops.build.outputs import CollectionOutput, OutputFolders
from stacador.ops.build.plan import CatalogPlan, PlannedCollection
from stacador.ops.build.reports import CollectionSummary, stage_reports, summary
from stacador.ops.configs.catalog import CatalogConfig, Location
from stacador.ops.skeleton import find_skeleton_catalog
from stacador.semver import SemVer
from stacador.stac import layout
from stacador.stac.catalogs import Catalog
from stacador.stac.collections import Collection
from stacador.stac.items import Item
from stacador.stac.links import Link, relinked
from stacador.stac.navigation import point_catalog_children, set_predecessors, stable_catalog_document
from stacador.stac.serialize import serialize_geoparquet, serialize_json
from stacador.stac.validate import (
    DocumentValidator,
)
from stacador.stac.warnings import WarningsItem
from stacador.utils.paths import normalize, relative
from stacador.utils.schema import json_object
from stacador.utils.store import Store

LOGGER = logging.getLogger("stacador.build.write")


def _location_key(url: str) -> tuple[str, str, str]:
    """Identify a source or output URL, ignoring how its path is quoted."""
    parsed = urlsplit(url)
    return parsed.scheme, parsed.netloc, unquote(parsed.path)


def catalog_descriptors(catalog: CatalogConfig, client: BaseClient) -> Mapping[str, str]:
    """Return the output catalog's id, title, and description: from catalog.yaml, the newest versioned catalog, or the skeleton."""
    if catalog.out_catalog_descriptors is not None:
        return catalog.out_catalog_descriptors
    if catalog.skeleton is None:
        raise ValueError("Set out_catalog_descriptors or skeleton in catalog.yaml so build can write its catalog")
    newest = OutputFolders(catalog.output.local_path, catalog.output, False).newest_catalog(catalog.out_catalog_series)
    existing = newest[1] if newest else None
    source = json_object(existing.read_bytes(), existing) if existing else find_skeleton_catalog(catalog, client)
    if not all(isinstance(source.get(key), str) and source[key].strip() for key in CATALOG_DESCRIPTORS):
        where = existing if existing else "the skeleton catalog"
        raise ValueError(f"{where} needs id, title, and description strings")
    return {key: source[key] for key in CATALOG_DESCRIPTORS}


class LocalWriter:
    """Stage and validate every publishable Collection of a plan, then write all files beneath the local output root."""

    def __init__(
        self,
        plan: CatalogPlan,
        full_plan: CatalogPlan,
        overwrite_current: bool,
        output_format: str,
        published_output: Location,
        *,
        preserve_catalog_links: bool = False,
        protected_sources: set[str] | None = None,
        ffrd: bool = False,
        validator: DocumentValidator | None = None,
        checkpoint: Callable[[], None] | None = None,
    ) -> None:
        """Keep the plan and the options that shape every Collection written."""
        self.checkpoint = checkpoint
        self.plan = plan
        self.full_plan = full_plan
        self.overwrite_current = overwrite_current
        self.output_format = output_format
        self.published_output = published_output
        self.preserve_catalog_links = preserve_catalog_links
        self.protected_sources = protected_sources
        self.ffrd = ffrd
        self.validator = validator or DocumentValidator.raising()
        self.stac_version = plan.catalog.out_stac_version
        self.output_root = plan.catalog.output.local_path
        self.folders = OutputFolders(self.output_root, published_output, overwrite_current)
        self.is_json = output_format == "json"
        self.staged: dict[Path, bytes] = {}
        self.published_paths: dict[Path, Path] = {}
        self.signatures: dict[Path, str] = {}
        self.unchanged_paths: dict[Path, Path] = {}
        self.collection_logs: dict[Path, tuple[str, SemVer, str]] = {}
        self.summaries: list[CollectionSummary] = []

    def protect_prebuilt_sources(self) -> None:
        """Reject outputs that would overwrite a configured PrebuiltCollection or its Item documents."""
        prebuilt_locations = {
            _location_key(source)
            for source in (
                *(
                    source
                    for collection in publishable_collections(self.full_plan.collections)
                    for source in collection.prebuilt_dependencies
                ),
                *(self.protected_sources or ()),
            )
        }
        if not prebuilt_locations:
            return
        catalog = self.plan.catalog
        paths = [self.output_root / catalog.out_catalog_root_file]
        for collection in publishable_collections(self.plan.collections):
            paths.extend(self.folders.paths_to_write(collection, self.output_format))
        for path in paths:
            if self.published_output.is_s3:
                href = f"{self.published_output.value.rstrip('/')}/{path.relative_to(self.output_root).as_posix()}"
            else:
                href = path.resolve().as_uri()
            if _location_key(href) in prebuilt_locations:
                raise ValueError(f"Cannot overwrite a PrebuiltCollection source: {href}")

    def write(self, descriptors: Mapping[str, str]) -> tuple[list[CollectionSummary], set[Path]]:
        """Prepare every Collection and the catalogs, write them all, and return the summaries and written paths.

        A versioned catalog and the stable root are written only when the set of Collections the catalog links
        to differs from the newest versioned catalog, or when the current versions are being overwritten.
        The stable root is staged last, so it is also written last.

        Args:
            descriptors: The output catalog's id, title, and description.
        """
        self.protect_prebuilt_sources()
        publishable = publishable_collections(self.plan.collections)
        self._decide(publishable)
        for collection in publishable:
            if self.checkpoint is not None:
                self.checkpoint()
            self._prepare(collection)
        self._stage_catalogs(descriptors)
        # Write only after all documents have been prepared and validated.
        self.validator.finish()
        _write_staged_files(self.staged, self.collection_logs)
        LOGGER.info("Wrote %d local STAC documents", len(self.staged))
        return self.summaries, {path.relative_to(self.output_root) for path in self.staged}

    def _signature(self, collection: PlannedCollection) -> str:
        """Hash what a Collection is made of, leaving out its version and every navigation link."""
        document = collection.collection.to_dict()
        document.pop("version", None)
        payload = {
            "format": self.output_format,
            "stac_version": self.stac_version,
            "collection": document,
            "settings": collection.config.settings,
            "items": [item.to_dict() for item in collection.items],
            "metadata_items": [item.to_dict() for item in collection.metadata_items],
            "warnings": [item.reports for item in collection.metadata_items if isinstance(item, WarningsItem)],
            "children": [
                self.folders.directory(child).relative_to(self.output_root).as_posix() for child in collection.children
            ],
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()

    def _decide(self, collections: Sequence[PlannedCollection]) -> None:
        """Keep the published version of every Collection tree whose content did not change.

        A parent and its children link to each other's versions, so a tree is rewritten as a whole when any
        member is new or differs from the signature stored in its newest version, and is left alone otherwise.
        """
        tree: dict[Path, Path] = {}

        def root_of(directory: Path) -> Path:
            while tree.setdefault(directory, directory) != directory:
                directory = tree[directory]
            return directory

        existing: dict[Path, Path | None] = {}
        for collection in collections:
            directory = self.folders.directory(collection)
            self.signatures[directory] = self._signature(collection)
            existing[directory] = self.folders.newest_collection_path(directory)
            for child in collection.children:
                tree[root_of(self.folders.directory(child))] = root_of(directory)
        changed = {
            root_of(directory)
            for directory, path in existing.items()
            if self.overwrite_current or path is None or _stored_signature(path) != self.signatures[directory]
        }
        for directory, path in existing.items():
            if path is not None and root_of(directory) not in changed:
                self.unchanged_paths[directory] = path
                LOGGER.info("Collection unchanged, keeping %s", path.relative_to(self.output_root))

    def _version_status(self, output_directory: Path) -> tuple[SemVer | None, str]:
        """Return the newest version already published and how this run relates to it."""
        current = self.folders.newest_version(output_directory)
        if self.folders.newest_collection_path(output_directory) is None:
            return None, "initial, not incremented"
        if self.overwrite_current:
            return current, "overwrite, not incremented"
        return current, f"incremented from {current.as_vstr()}"

    def _prepare(self, collection: PlannedCollection) -> None:
        """Stage one Collection's Items, reports, and validated document."""
        if self.folders.directory(collection) in self.unchanged_paths:
            return
        collection_id = collection.naming.id
        output = self.folders.output(collection)
        output_directory, version, collection_path = output.directory, output.version, output.collection_path
        previous_version, version_status = self._version_status(output_directory)
        self.collection_logs[collection_path] = (collection_id, version, version_status)
        self.published_paths[output_directory] = collection_path
        parquet_path = output.parquet_path(collection_id)
        all_items = (*collection.metadata_items, *collection.items)
        collection_summary = summary(collection, collection_path, self.output_root, version, previous_version)
        self.summaries.append(collection_summary)
        item_ids = [item.id for item in all_items]
        if len(item_ids) != len(set(item_ids)):
            raise ValueError(f"Duplicate item identifiers in collection {collection_id!r}")

        item_documents, item_links = self._stage_items(all_items, output, collection_id)
        collection_document = self._collection_document(collection, output, item_links)
        self.validator.collection(collection_document.to_dict())
        if not self.is_json:
            self.staged[parquet_path] = serialize_geoparquet(
                [item.to_dict() for item in item_documents], collection_document.to_dict()
            )
        self.staged[collection_path] = serialize_json(collection_document.to_dict())

    def _collection_document(
        self, collection: PlannedCollection, output: CollectionOutput, item_links: list[Link]
    ) -> Collection:
        """Return the planned Collection with its version, links, signature, and decision status for this output."""
        collection_id = collection.naming.id
        document = collection.collection.copy()
        document.extra_fields["version"] = output.version.as_str()
        document.links = self._links(collection, output, item_links)
        previous = self.folders.previous_collection_name(output.directory, output.version)
        set_predecessors(document, [previous] if previous else [])
        self._point_to_parent(document, output.directory)
        document.extra_fields[COLLECTION_SIGNATURE] = self.signatures[output.directory]
        decision_status = collection.config.decision_status(collection_id)
        existing_ffrd = document.extra_fields.get(FFRD)
        if decision_status is not None and self.ffrd:
            document.extra_fields[FFRD] = {
                **(existing_ffrd if isinstance(existing_ffrd, Mapping) else {}),
                FFRD_DECISION_STATUS: decision_status,
            }
        _normalize_local_hrefs(document, output.collection_path)
        return document

    def _links(
        self, collection: PlannedCollection, output: CollectionOutput, item_links: list[Link]
    ) -> list[pystac.Link]:
        """Link the Collection to itself, its planned links, its Items (JSON or one Parquet file), and its children."""
        links: list[pystac.Link] = [Link("self", output.collection_path.name, JSON_MEDIA_TYPE)]
        links.extend(collection.links)
        links.extend(item_links)
        if not self.is_json:
            description = collection.config.description.text
            parquet_path = output.parquet_path(collection.naming.id)
            links.append(
                Link(
                    "alternate",
                    parquet_path.relative_to(output.directory).as_posix(),
                    PARQUET_TYPE,
                    f"{description} Parquet",
                    {"description": f"Parquet file containing all {description} items"},
                )
            )
        links.extend(self._child_links(collection, output.directory))
        return links

    def _stage_items(
        self, items: Sequence[Item], output: CollectionOutput, collection_id: str
    ) -> tuple[list[Item], list[Link]]:
        """Stage each Item as its own JSON file, or collect the rows of one Parquet file, and return Item links."""
        output_directory, version, collection_path = output.directory, output.version, output.collection_path
        parquet_path = output.parquet_path(collection_id)
        item_documents: list[Item] = []
        item_links: list[Link] = []
        for item in items:
            stage_reports(item, output_directory, version, self.staged, self.output_root, self.published_output)
            if not self.is_json:
                item_documents.append(
                    _prepare_output_item(
                        item, parquet_path, f"../{collection_path.name}", self.validator, stac_version=self.stac_version
                    )
                )
                continue
            item_path = output.item_path(item.id)
            document = _prepare_output_item(
                item,
                item_path,
                collection_path.name,
                self.validator,
                stac_version=self.stac_version,
                item_href=item_path.name,
            )
            self.staged[item_path] = serialize_json(document.to_dict())
            item_links.append(Link("item", item_path.relative_to(output_directory).as_posix(), GEOJSON_MEDIA_TYPE))
        return item_documents, item_links

    def _child_links(self, collection: PlannedCollection, output_directory: Path) -> list[Link]:
        """Link to the version each child Collection will have after this run."""
        links = []
        for child in collection.children:
            child_directory = self.folders.directory(child)
            child_path = self.unchanged_paths.get(child_directory) or self.folders.output(child).collection_path
            links.append(
                Link("child", Path(os.path.relpath(child_path, start=output_directory)).as_posix(), JSON_MEDIA_TYPE)
            )
        return links

    def _point_to_parent(self, document: Collection, output_directory: Path) -> None:
        """Point the document's parent link at the parent Collection written now or already published."""
        parent_directory = output_directory.parent
        if parent_directory != self.output_root and self.output_root not in parent_directory.parents:
            return
        parent_path = self.published_paths.get(parent_directory)
        if parent_path is None:
            parent_path = self.folders.newest_collection_path(parent_directory)
        if parent_path is None:
            return
        href = quote(Path(os.path.relpath(parent_path, start=output_directory)).as_posix(), safe="/-._~")
        document.links = [relinked(link, href) if link.rel == "parent" else link for link in document.links]

    def _stage_catalogs(self, descriptors: Mapping[str, str]) -> None:
        """Stage the next versioned catalog and the stable root, unless no Collection link changed."""
        catalog = self.full_plan.catalog
        previous = self.folders.newest_catalog(catalog.out_catalog_series)
        version = self.folders.next_catalog_version(catalog.out_catalog_series)
        version_file = layout.catalog_file(version)
        document = self._catalog_document(descriptors, previous[1] if previous else None, version_file)
        earlier = self.folders.previous_catalog_name(catalog.out_catalog_series, version)
        set_predecessors(document, [earlier] if earlier else [])
        if previous is not None and not self.overwrite_current:
            if _child_hrefs(document) == _child_hrefs(
                Catalog.from_dict(json_object(previous[1].read_bytes(), previous[1]))
            ):
                return
        root_path = self.output_root / catalog.out_catalog_root_file
        existing = Catalog.from_dict(json_object(root_path.read_bytes(), root_path)) if root_path.is_file() else None
        root = stable_catalog_document(
            document,
            existing,
            root_file=catalog.out_catalog_root_file,
            version_file=version_file,
            catalog_type=BUILD_CATALOG_TYPE,
            ffrd=self.ffrd,
        )
        root.stac_version = self.stac_version
        self.validator.catalog(root.to_dict())
        self.staged[self.output_root / version_file] = serialize_json(document.to_dict())
        self.staged[root_path] = serialize_json(root.to_dict())
        LOGGER.info("Writing catalog %s and %s", version_file, catalog.out_catalog_root_file)

    def _catalog_document(
        self, descriptors: Mapping[str, str], previous_path: Path | None, version_file: str
    ) -> Catalog:
        """Link a versioned catalog to every current Collection, keeping unselected links when building a subset."""
        collection_paths = self._current_collection_paths()
        if self.preserve_catalog_links and previous_path is not None:
            document, links = self._subset_catalog(previous_path, collection_paths, descriptors, version_file)
        else:
            document = {"stac_version": self.stac_version, "type": "Catalog", **descriptors}
            links: list[pystac.Link] = [
                Link("self", version_file, JSON_MEDIA_TYPE),
                *(
                    Link("child", quote(path.relative_to(self.output_root).as_posix(), safe="/-._~"), JSON_MEDIA_TYPE)
                    for path in collection_paths
                ),
            ]
        catalog_document = Catalog.from_dict({**document, "links": []})
        catalog_document.links = links
        self.validator.catalog(catalog_document.to_dict())
        return catalog_document

    def _current_collection_paths(self) -> list[Path]:
        """Return each publishable Collection's document: the one written now, else the newest already there."""
        collection_paths = []
        for collection in publishable_collections(self.full_plan.collections):
            output_directory = self.folders.directory(collection)
            if output_directory in self.published_paths:
                collection_paths.append(self.published_paths[output_directory])
            elif (current_path := self.folders.newest_collection_path(output_directory)) is not None:
                collection_paths.append(current_path)
        return collection_paths

    def _subset_catalog(
        self, previous_path: Path, collection_paths: list[Path], descriptors: Mapping[str, str], version_file: str
    ) -> tuple[dict[str, Any], list[pystac.Link]]:
        """Take the previous catalog and point the children of the Collections written now at their new versions."""
        raw = json_object(previous_path.read_bytes(), previous_path)
        self.validator.stamp_stac_version(raw, str(previous_path))
        if not isinstance(raw.get("links"), list):
            raise ValueError(f"Existing catalog has no links list: {previous_path}")
        previous = Catalog.from_dict(raw)
        point_catalog_children(
            previous,
            {
                PurePosixPath(path.parent.relative_to(self.output_root).as_posix()): path.name
                for path in collection_paths
            },
            self.published_output,
            add_missing=True,
        )
        links: list[pystac.Link] = [
            relinked(link, version_file) if link.rel == "self" else link for link in previous.links
        ]
        return {**previous.to_dict(), **descriptors}, links


def _prepare_output_item(
    item: Item,
    document_path: Path,
    collection_href: str,
    validator: DocumentValidator,
    *,
    stac_version: str,
    item_href: str | None = None,
) -> Item:
    """Copy an Item with its output links and local hrefs made relative, and validate it."""
    output = item.copy()
    if not item.ingested:
        output.stac_version = stac_version
    if item_href is not None:
        output.links.append(Link("self", item_href, GEOJSON_MEDIA_TYPE))
    output.links.append(Link("collection", collection_href, JSON_MEDIA_TYPE))
    _normalize_local_hrefs(output, document_path)
    validator.item(output.to_dict())
    return output


def _write_staged_files(staged: dict[Path, bytes], collection_logs: dict[Path, tuple[str, SemVer, str]]) -> None:
    """Write previously serialized outputs beneath their destination directories."""
    store = Store()
    for path, content in staged.items():
        if path in collection_logs:
            collection_id, version, version_status = collection_logs[path]
            LOGGER.info("Writing collection %s %s (%s)", collection_id, version.as_vstr(), version_status)
        store.write("file://" + path.as_posix(), content)


def _stored_signature(path: Path) -> str | None:
    """Return the content signature a published Collection carries, or None when it has none or is unreadable."""
    try:
        document = json.loads(path.read_bytes())
    except ValueError:
        return None
    return document.get(COLLECTION_SIGNATURE) if isinstance(document, dict) else None


def _child_hrefs(catalog: Catalog) -> set[str]:
    """Return the hrefs of a catalog's child links."""
    return {link.href for link in catalog.links if link.rel == "child"}


def _normalize_local_hrefs(document: Item | Collection, document_path: Path) -> None:
    """Rewrite absolute local file URIs as relative links from a STAC document."""
    for asset in document.assets.values():
        asset.href = _relative_local_href(asset.href, document_path)
    document.links = [relinked(link, _relative_local_href(link.href, document_path)) for link in document.links]


def _relative_local_href(href: str, document_path: Path) -> str:
    """Convert a file URI to a portable relative href, leaving other schemes alone."""
    parsed = urlsplit(href)
    if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}:
        return href
    path = relative(normalize(document_path.absolute().as_uri()), normalize(href))
    return urlunsplit(("", "", path, parsed.query, parsed.fragment))
