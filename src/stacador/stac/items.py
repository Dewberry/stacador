"""Provide construction and serialization helpers for STAC metadata."""

import hashlib
import logging
import re
from collections.abc import Container, Iterable, Iterator, Mapping, Sequence
from datetime import datetime as DateTime
from datetime import timezone
from pathlib import Path, PurePosixPath
from typing import Any, Self

import pystac
from botocore.client import BaseClient

from stacador.constants import (
    CSV_MEDIA_TYPE,
    DEFAULT_ASSET_KEY,
    DEFAULT_ASSET_ROLE,
    DEFAULT_LICENSE,
    GEOJSON_MEDIA_TYPE,
    ITEM_ID_HASH_LENGTH,
    ITEM_ID_LABEL_LENGTH,
    JSON_MEDIA_TYPE,
    SOURCE_PATH,
    STAC_VERSION,
    WGS84_WORLD_BOUNDS,
)
from stacador.stac import layout
from stacador.stac.collections import Collection
from stacador.stac.links import UP_RELS, Link, put_stac_version, read_links, stac_version_of
from stacador.stac.templates import Template
from stacador.stac.validate import DocumentValidator
from stacador.utils.geometry import geometry_bounds, union_bounds, widen_bounds
from stacador.utils.gis import media_type
from stacador.utils.paths import has_control_character, is_s3, resolve_href
from stacador.utils.s3 import open_source
from stacador.utils.schema import json_object

LOGGER = logging.getLogger(__name__)

_UNDATED = DateTime(1970, 1, 1, tzinfo=timezone.utc)


class Item(pystac.Item):
    """A STAC Item whose links stay exactly as written.

    Items are written with `datetime: null` and no range, which pystac refuses, so a missing datetime is allowed here.
    """

    stac_version: str | None
    ingested: bool
    source_path: str
    hecstac_warnings: list[dict[str, str]]

    def __init__(
        self,
        *args: Any,  # noqa: ANN401
        datetime: DateTime | None = None,
        start_datetime: DateTime | None = None,
        end_datetime: DateTime | None = None,
        properties: dict[str, Any] | None = None,
        **kwargs: Any,  # noqa: ANN401
    ) -> None:
        """Accept an Item with neither a datetime nor a range, keeping its datetime null."""
        properties = {} if properties is None else properties
        has_range = (start_datetime or properties.get("start_datetime")) and (
            end_datetime or properties.get("end_datetime")
        )
        undated = datetime is None and not has_range
        super().__init__(
            *args,
            datetime=_UNDATED if undated else datetime,
            start_datetime=start_datetime,
            end_datetime=end_datetime,
            properties=properties,
            **kwargs,
        )
        if undated:
            self.datetime = None
        self.stac_version = STAC_VERSION
        self.ingested = False
        self.source_path = ""
        self.hecstac_warnings = []

    @classmethod
    def for_source(cls, collection_id: str, source_path: str, description: str, role: str | None) -> Self:
        """Create an Item shell for one source path, without guessing geometry or observation time.

        `source_path` is also kept on the Item (not written) so the planner can tell which Item owns a file.
        """
        title = Template(description or PurePosixPath(source_path.rstrip("/")).name).expand(source_path)
        item = cls(
            id=item_identifier(collection_id, source_path),
            geometry=None,
            bbox=None,
            datetime=None,
            collection=collection_id,
            properties={
                "title": title,
                "description": title,
                SOURCE_PATH: source_path,
                "source:role": role or DEFAULT_ASSET_ROLE,
                "source:roles": parse_roles(role),
                "geometry_simplified": False,
                "geometry_bboxed": False,
            },
        )
        item.source_path = source_path
        return item

    def owns(self, path: str) -> bool:
        """Return whether a file belongs to this Item: the Item is the whole package, that file, or a folder above it."""
        return (
            self.source_path == "." or path == self.source_path or path.startswith(self.source_path.rstrip("/") + "/")
        )

    def set_geometry(
        self,
        geometry: dict[str, Any] | None,
        *,
        bboxed: bool,
        simplified: bool,
        original_bounds: list[float] | None = None,
    ) -> None:
        """Set the geometry, the bbox, and the two flags that say how the geometry was made.

        `original_bounds` are the bounds before simplification, so the bbox still covers the real shape.
        """
        self.geometry = geometry
        self.properties["geometry_bboxed"] = bboxed
        self.properties["geometry_simplified"] = simplified
        bounds = geometry_bounds(geometry)
        if bounds is not None:
            self.bbox = widen_bounds(bounds, original_bounds)

    def hrefs(self) -> Iterator[str]:
        """Yield the href of every asset and link."""
        yield from (asset.href for asset in self.assets.values())
        yield from (link.href for link in self.links)

    @classmethod
    def from_dict(
        cls,
        d: dict[str, Any],
        href: str | None = None,  # noqa: ARG003
        root: pystac.Catalog | None = None,  # noqa: ARG003
        migrate: bool = False,  # noqa: ARG003
        preserve_dict: bool = True,  # noqa: ARG003
    ) -> "Item":
        """Read an Item dict. Nothing is migrated, and no link is resolved or regenerated."""
        body, links = read_links(d)
        body["links"] = []
        item = super().from_dict(body, None, None, False, preserve_dict=False)
        item.links = list(links)
        item.stac_version = stac_version_of(d)
        return item

    def copy(self) -> "Item":
        """Return an independent copy."""
        item = Item.from_dict(self.to_dict())
        item.ingested = self.ingested
        return item

    @property
    def metadata_kind(self) -> str | None:
        """Return STAC_CONFIG, WARNINGS, or DROPPED_ASSETS for a generated metadata Item, else None."""
        return layout.metadata_kind(self.properties.get(SOURCE_PATH))

    def to_dict(self, include_self_link: bool = True, transform_hrefs: bool = True) -> dict[str, Any]:  # noqa: ARG002
        """Return the document with its links as written, and without an empty `stac_extensions` or `bbox`."""
        document = super().to_dict(include_self_link=True, transform_hrefs=False)
        put_stac_version(document, self.stac_version)
        for key in ("stac_extensions", "bbox"):
            if document.get(key) == []:
                del document[key]
        return document


def item_identifier(collection_id: str, source_path: str) -> str:
    """Create a readable, stable STAC item ID from a collection and source path."""
    label = (
        re.sub(
            r"[^a-zA-Z0-9_-]+",
            "-",
            source_path.strip("./").replace("/", "_"),
        )
        .strip("-_")
        .lower()
        or "item"
    )
    digest = hashlib.sha256(source_path.encode()).hexdigest()[:ITEM_ID_HASH_LENGTH]
    return f"{collection_id}_{label[:ITEM_ID_LABEL_LENGTH]}_{digest}"


def parse_roles(value: str | None) -> list[str]:
    """Split semicolon-separated role strings, defaulting to the data role."""
    return [role.strip() for role in (value or "").split(";") if role.strip()] or [DEFAULT_ASSET_ROLE]


def create_asset(
    href: str,
    path: str,
    title: str,
    role: str | None,
    description: str,
) -> pystac.Asset:
    """Create a STAC asset with inferred media type and configured role labels."""
    return pystac.Asset(
        href=href,
        title=title or PurePosixPath(path).name,
        description=description,
        media_type=media_type(path),
        roles=parse_roles(role),
    )


def unique_key(base: str, taken: Container[str]) -> str:
    """Return `base`, or `base_2`, `base_3`, and so on, the first one not in `taken`."""
    name, suffix = base, 2
    while name in taken:
        name = f"{base}_{suffix}"
        suffix += 1
    return name


def resolve_item_hrefs(item: dict[str, Any], base_href: str) -> None:
    """Make an imported Item's asset and link hrefs absolute against its own document, and drop its structural links."""
    for asset in item["assets"].values():
        asset["href"] = resolve_href(base_href, asset["href"])
    item["links"] = [
        {**link, "href": resolve_href(base_href, link["href"])}
        for link in item["links"]
        if link["rel"] not in UP_RELS | {"collection"}
    ]


def require_safe_id(value: str, label: str) -> None:
    """Reject IDs that cannot safely be used in output paths."""
    if value in {".", ".."} or any(character in value for character in "/\\?#") or has_control_character(value):
        raise ValueError(f"{label} has an unsafe ID: {value!r}")


def slug_key(name: str, taken: Container[str]) -> str:
    """Turn a file name into an asset key of letters, digits, `_` and `-`, made unique among `taken`."""
    return unique_key(re.sub(r"[^a-zA-Z0-9_-]+", "_", name).strip("_").lower() or DEFAULT_ASSET_KEY, taken)


def report_asset(href: str, title: str, description: str) -> pystac.Asset:
    """Describe a CSV report as a metadata asset."""
    return pystac.Asset(href=href, title=title, description=description, media_type=CSV_MEDIA_TYPE, roles=["metadata"])


def derived_extent(items: Iterable[Item], child_bboxes: Iterable[Sequence[float]] = ()) -> dict[str, Any]:
    """Return the extent that covers every Item and child Collection, or the whole globe when empty."""
    bounds = [bounds for item in items if (bounds := geometry_bounds(item.geometry)) is not None]
    bounds.extend(list(bbox) for bbox in child_bboxes)
    spatial_bbox = [union_bounds(bounds) if bounds else list(WGS84_WORLD_BOUNDS)]
    return {"spatial": {"bbox": spatial_bbox}, "temporal": {"interval": [[None, None]]}}


def create_collection(
    collection_id: str,
    description: str,
    version: str,
    self_href: str,
    assets: Mapping[str, pystac.Asset],
    links: Sequence[pystac.Link],
    metadata: Mapping[str, Any] | None = None,
    items: Sequence[Item] = (),
    stac_version: str | None = STAC_VERSION,
) -> Collection:
    """Create a STAC Collection, retaining non-core skeleton metadata."""
    document = dict(metadata or {})
    skeleton_links = [
        Link.from_dict(link)
        for link in document.get("links", [])
        if isinstance(link, dict) and link.get("rel") in {"root", "parent"}
    ]
    if "extent" not in document:
        document["extent"] = derived_extent(items)
    document.update(
        {
            "stac_version": stac_version,
            "type": "Collection",
            "id": collection_id,
            "title": document.get("title") or description,
            "description": description,
            "license": document.get("license", DEFAULT_LICENSE),
            "version": version,
            "links": [],
            "assets": {},
        }
    )
    collection = Collection.from_dict(document)
    collection.links = [Link("self", self_href, JSON_MEDIA_TYPE), *skeleton_links, *links]
    collection.assets = dict(assets)
    return collection


def _read_item_document(source_file: str | Path, source_href: str, client: BaseClient | None) -> dict[str, Any]:
    """Read a prebuilt Item's JSON object."""
    with open_source(source_file, client) as source:
        return json_object(source.read(), f"prebuilt Item {source_href}")


def load_prebuilt_item(
    source_file: str | Path,
    source_path: str,
    collection_id: str,
    role: str | None,
    *,
    client: BaseClient | None = None,
    validator: DocumentValidator | None = None,
) -> Item | None:
    """Load a STAC Item JSON document and resolve its relative references, or None when it has a fatal problem."""
    validator = validator or DocumentValidator.raising()
    source_href = str(source_file) if is_s3(source_file) else Path(source_file).resolve().as_uri()
    LOGGER.debug("Reading prebuilt STAC Item: %s", source_href)
    document = _read_item_document(source_file, source_href, client)
    if not validator.item(document, where=source_href, collection_id=None):
        return None
    document.setdefault("links", [])
    document.setdefault("assets", {})
    validator.stamp_stac_version(document, source_href)
    item_id = document.get("id")
    if not isinstance(item_id, str) or not item_id.strip():
        raise ValueError(f"Prebuilt Item {source_href} has an unsafe ID")
    require_safe_id(item_id, f"Prebuilt Item {source_href}")
    resolve_item_hrefs(document, source_href)
    links = [*document["links"], {"rel": "derived_from", "href": source_href, "type": GEOJSON_MEDIA_TYPE}]
    properties = document["properties"]
    properties.setdefault(SOURCE_PATH, source_path)
    properties.setdefault("source:role", role or DEFAULT_ASSET_ROLE)
    properties.setdefault("source:roles", parse_roles(role))
    properties.setdefault("geometry_simplified", False)
    properties.setdefault("geometry_bboxed", False)
    document.update(
        {
            "collection": collection_id,
            "links": links,
        }
    )
    item = Item.from_dict(document)
    item.ingested = True
    item.source_path = source_path
    return item
