"""Read a published catalog into Collections with their Items, whatever format build wrote them in."""

import io
import json
import posixpath
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import IO, Any

import pyarrow.parquet as parquet
import pystac
import shapely

from stacador.constants import PARQUET_TYPE, PROMOTION_SOURCE_ROOTS
from stacador.semver import SemVer
from stacador.stac import layout
from stacador.stac.catalogs import Catalog
from stacador.stac.collections import Collection
from stacador.stac.items import Item
from stacador.utils.paths import resolve
from stacador.utils.schema import json_object

_TOP_LEVEL = {"type", "stac_version", "stac_extensions", "id", "collection", "geometry", "links", "assets", "bbox"}


def _newness(url: str) -> tuple[bool, SemVer]:
    """Order Collection URLs so a versioned name beats an unversioned one, then by version."""
    version = layout.collection_version(url)
    return (version is not None, version or layout.INITIAL_VERSION)


def _clean(value: object) -> Any:  # noqa: ANN401
    """Drop the null fields Parquet adds when rows have different keys."""
    if isinstance(value, dict):
        return {key: _clean(child) for key, child in value.items() if child is not None}
    if isinstance(value, list):
        return [_clean(child) for child in value]
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return value


def is_parquet_link(link: pystac.Link | dict[str, Any]) -> bool:
    """Return whether a Collection link points at the Parquet file of its Items."""
    if isinstance(link, pystac.Link):
        return link.rel == "alternate" and link.media_type == PARQUET_TYPE
    return link.get("rel") == "alternate" and link.get("type") == PARQUET_TYPE


def parquet_items(content: bytes | IO[bytes]) -> list[dict[str, Any]]:
    """Decode STAC-GeoParquet rows into STAC Items, including Items with null geometry."""
    items = []
    for row in parquet.read_table(io.BytesIO(content) if isinstance(content, bytes) else content).to_pylist():
        geometry = shapely.from_wkb(row["geometry"]).__geo_interface__ if row.get("geometry") else None
        item: dict[str, Any] = {
            "type": row.get("type") or "Feature",
            "stac_version": row.get("stac_version"),
            "id": row["id"],
            "collection": row.get("collection"),
            "geometry": json.loads(json.dumps(geometry)) if geometry else None,
            "links": _clean(row.get("links") or []),
            "assets": {key: _clean(value) for key, value in (row.get("assets") or {}).items() if value is not None},
            "properties": {
                key: _clean(value)
                for key, value in row.items()
                if key not in _TOP_LEVEL and (value is not None or key == "datetime")
            },
        }
        bbox = row.get("bbox")
        if geometry and isinstance(bbox, dict):
            item["bbox"] = [bbox[key] for key in ("xmin", "ymin", "xmax", "ymax")]
        elif geometry and isinstance(bbox, list):
            item["bbox"] = bbox
        if row.get("stac_extensions"):
            item["stac_extensions"] = row["stac_extensions"]
        items.append(item)
    return items


@dataclass
class PublishedCollection:
    """One published Collection, its Items, and its navigation."""

    key: str
    url: str
    document: Collection
    items: list[Item] = field(default_factory=list)
    parquet_url: str | None = None
    item_urls: dict[str, str] = field(default_factory=dict)
    child_urls: list[str] = field(default_factory=list)
    parent_url: str | None = None

    @property
    def recorded_roots(self) -> list[str]:
        """Return the input roots recorded by build (stac-config Item) or by promotion."""
        config = next((item for item in self.items if item.metadata_kind == layout.STAC_CONFIG), None)
        if config is not None:
            return list(config.properties.get("source_roots") or [])
        return list(self.document.extra_fields.get(PROMOTION_SOURCE_ROOTS, []))


@dataclass
class PublishedCatalog:
    """A catalog document and every Collection below its STAC root."""

    url: str
    document: Catalog
    collections: dict[str, PublishedCollection]

    def parent_key(self, key: str) -> str | None:
        """Return the key of a Collection's parent, from its parent link or another Collection's child link."""
        parent_url = self.collections[key].parent_url
        aliases = set(self.aliases(key))
        return next(
            (
                other
                for other, candidate in self.collections.items()
                if other != key and (candidate.url == parent_url or aliases & set(candidate.child_urls))
            ),
            None,
        )

    def aliases(self, key: str) -> list[str]:
        """Return every URL naming this Collection, including older versions still linked by others."""
        collection = self.collections[key]
        directory = collection.url.rsplit("/", 1)[0] + "/"
        urls = {collection.url}
        for other in self.collections.values():
            for url in [*other.child_urls, *([other.parent_url] if other.parent_url else [])]:
                if url.startswith(directory) and "/" not in url[len(directory) :] and layout.collection_version(url):
                    urls.add(url)
        return sorted(urls)


def _follow_links(collection: PublishedCollection, url: str) -> list[str]:
    """Record a Collection's links and return the downward child links to read next."""
    follow = []
    item_links = []
    for link in collection.document.links:
        target = resolve(url, link.href)
        if link.rel == "child":
            collection.child_urls.append(target)
            follow.append(target)
        elif link.rel == "parent":
            collection.parent_url = target
        elif is_parquet_link(link):
            collection.parquet_url = target
        elif link.rel == "item":
            item_links.append(target)
    collection.item_urls = dict.fromkeys(item_links, "")
    return follow


def _load_items(read: Callable[[str], bytes], collection: PublishedCollection) -> None:
    """Read a Collection's Items from its Parquet file and its Item documents."""
    if collection.parquet_url:
        collection.items = [Item.from_dict(item) for item in parquet_items(read(collection.parquet_url))]
    for item_url in collection.item_urls:
        item = Item.from_dict(json_object(read(item_url), item_url))
        collection.item_urls[item_url] = item.id
        collection.items.append(item)


def read_catalog(read: Callable[[str], bytes], catalog_url: str, stac_root: str) -> PublishedCatalog:
    """Follow child links below the STAC root, keeping the newest Collection per folder.

    Parent links are recorded for rewriting but are not traversal edges.
    URLs are normalized s3:// or file:// URLs. `read` returns the bytes at one URL.
    """
    catalog = Catalog.from_dict(json_object(read(catalog_url), catalog_url))
    pending = [resolve(catalog_url, link.href) for link in catalog.links if link.rel == "child"]
    seen: set[str] = set()
    collections: dict[str, PublishedCollection] = {}
    while pending:
        url = pending.pop()
        if url in seen or not url.startswith(stac_root) or url == catalog_url:
            continue
        seen.add(url)
        document = json_object(read(url), url)
        if document.get("type") == "Catalog":
            continue
        collection = PublishedCollection(posixpath.dirname(url[len(stac_root) :]), url, Collection.from_dict(document))
        pending.extend(_follow_links(collection, url))
        previous = collections.get(collection.key)
        if previous is None or _newness(url) > _newness(previous.url):
            collections[collection.key] = collection
    for collection in collections.values():
        _load_items(read, collection)
    return PublishedCatalog(catalog_url, catalog, collections)
