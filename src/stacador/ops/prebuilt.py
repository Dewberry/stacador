"""Import existing STAC Collections and their referenced Items."""

import logging
from collections import defaultdict
from collections.abc import Sequence
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple, Self
from urllib.parse import unquote, urlsplit

import pystac
from botocore.client import BaseClient

from stacador.constants import FFRD, FFRD_DATASET_REFS
from stacador.ops.configs.collection import CollectionConfig
from stacador.ops.configs.rules import CollectionRule, PrebuiltCollection
from stacador.ops.provenance import SourceProvenance
from stacador.stac import layout
from stacador.stac.collections import Collection
from stacador.stac.items import Item, require_safe_id, resolve_item_hrefs
from stacador.stac.links import UP_RELS, stac_version_key
from stacador.stac.published import is_parquet_link, parquet_items
from stacador.stac.validate import DocumentValidator
from stacador.utils.geometry import bounds_2d, geometry_bounds, union_bounds
from stacador.utils.paths import bucket, is_s3, resolve_href, s3_key
from stacador.utils.s3 import open_s3_range, read_bytes
from stacador.utils.schema import json_object

LOGGER = logging.getLogger("stacador.build.prebuilt")


class PrebuiltSource(NamedTuple):
    """One PrebuiltCollection: where it was read, its document, its Items, and every file it was read from."""

    source: str
    document: Collection
    items: list[Item]
    dependencies: tuple[str, ...]

    def asset_hrefs(self) -> list[str]:
        """Return the href of every asset of the Collection and of its Items."""
        return [
            asset.href
            for asset in (*self.document.assets.values(), *(a for i in self.items for a in i.assets.values()))
        ]

    def protected_hrefs(self) -> set[str]:
        """Return every file a build or clear must not overwrite: what was read, and what its assets point at."""
        return {*self.dependencies, *self.asset_hrefs()}


class PrebuiltCollections:
    """The PrebuiltCollections a package imports, read once.

    A package without any is an empty instance, which is false, so callers can test `if prebuilt:`.
    """

    def __init__(self, sources: Sequence[PrebuiltSource] = ()) -> None:
        """Keep the sources in the order collection.csv names them."""
        self.sources = tuple(sources)

    def __bool__(self) -> bool:
        """Return whether the package imports any PrebuiltCollection."""
        return bool(self.sources)

    @classmethod
    def load(
        cls,
        root: Path,
        provenance: SourceProvenance,
        *,
        in_child_collection: bool,
        group_name: str | None,
        collection_id: str,
        validator: DocumentValidator,
    ) -> Self:
        """Read every PrebuiltCollection a package's collection.csv names and warn about assets in other buckets.

        Raises:
            ValueError: The package is a ChildCollection or in a Collection group, which cannot import one.
        """
        rules = CollectionConfig.read_rules(root / "collection.csv")
        prebuilt_rules = [rule for rule in rules if isinstance(rule.ruleset, PrebuiltCollection)]
        if prebuilt_rules and in_child_collection:
            raise ValueError(
                f"PrebuiltCollection is only supported in a root package, not in a ChildCollection: {root}"
            )
        loaded = (load_prebuilt_collection(rule, root, provenance, validator) for rule in prebuilt_rules)
        sources = [source for source in loaded if source is not None]
        if not sources:
            return cls()
        if group_name is not None:
            raise ValueError("PrebuiltCollection is not supported in a Collection group")
        LOGGER.info(
            "Using Pre-Built Collections for %s: %s", collection_id, ", ".join(source.source for source in sources)
        )
        for source in sources:
            source_bucket = bucket(source.source)
            hrefs = source.asset_hrefs()
            external_buckets = sorted(
                {other for href in hrefs if (other := bucket(href)) is not None and other != source_bucket}
            )
            if external_buckets:
                LOGGER.warning(
                    "Pre-Built Collection %s retains asset references to other S3 buckets: %s (assets were not read)",
                    source.source,
                    ", ".join(external_buckets),
                )
        return cls(sources)

    @property
    def primary(self) -> PrebuiltSource:
        """The first source, which names the Collection and supplies its metadata."""
        return self.sources[0]

    @property
    def stac_version(self) -> str | None:
        """The highest version the sources declare, so none is downgraded, or None when one declares none."""
        declared = [version for source in self.sources if (version := source.document.stac_version) is not None]
        if not declared or len(declared) != len(self.sources):
            return None
        return max(declared, key=stac_version_key)

    @property
    def names(self) -> tuple[str, ...]:
        """Where each source was read from."""
        return tuple(source.source for source in self.sources)

    @property
    def dependencies(self) -> tuple[str, ...]:
        """Every file the sources were read from, which a build must not overwrite."""
        return tuple(path for source in self.sources for path in source.dependencies)

    def contribute(
        self,
        assets: dict[str, pystac.Asset],
        links: list[pystac.Link],
        items: list[Item],
        collection_id: str,
    ) -> None:
        """Add each source's Collection assets, links, and Items to the Collection being planned, in place.

        Raises:
            ValueError: A source asset has the same ID as one already on the Collection.
        """
        for source in self.sources:
            duplicate_assets = assets.keys() & source.document.assets.keys()
            if duplicate_assets:
                raise ValueError(f"Duplicate Collection asset IDs: {sorted(duplicate_assets)}")
            assets.update(source.document.assets)
            links.extend(source.document.links)
            for item in source.items:
                item.collection_id = collection_id
            items.extend(source.items)

    def inherited_asset_paths(self, files: Sequence[str]) -> set[str]:
        """Match package files to unambiguous inherited asset path suffixes."""
        hrefs = {href for prebuilt in self.sources for href in prebuilt.asset_hrefs()}
        inherited: dict[tuple[str, ...], set[str]] = defaultdict(set)
        candidates: dict[tuple[str, ...], set[str]] = defaultdict(set)
        for href in hrefs:
            parts = PurePosixPath(unquote(urlsplit(href).path)).parts
            for length in range(1, len(parts) + 1):
                inherited[parts[-length:]].add(href)
        for path in files:
            parts = PurePosixPath(path).parts
            for length in range(1, len(parts) + 1):
                candidates[parts[-length:]].add(path)
        return {
            next(iter(paths))
            for suffix, paths in candidates.items()
            if len(paths) == 1 and len(inherited.get(suffix, ())) == 1
        }

    def merge_metadata(self, skeleton: dict[str, Any] | None, items: list[Item], collection_id: str) -> dict[str, Any]:
        """Preserve PrebuiltCollection metadata and expand its extent to include all imported and added Items."""
        documents = [source.document.to_dict() for source in self.sources]
        metadata = {**(skeleton or {}), **deepcopy(documents[0])}
        metadata["links"] = (skeleton or {}).get("links", [])
        metadata["id"] = collection_id
        extensions = list(
            dict.fromkeys((skeleton or {}).get("stac_extensions", []) + metadata.get("stac_extensions", []))
        )
        for prebuilt in documents[1:]:
            _merge_fields(metadata, prebuilt, extensions)
        if extensions:
            metadata["stac_extensions"] = extensions
        _expand_extent(metadata["extent"], documents, items)
        _retarget_dataset_refs(metadata, {document["id"] for document in documents}, collection_id)
        return metadata


_UNMERGED_FIELDS = {"id", "title", "description", "version", "links", "assets", "extent", "stac_extensions"}


def _merge_fields(metadata: dict[str, Any], prebuilt: dict[str, Any], extensions: list[str]) -> None:
    """Add another PrebuiltCollection's fields and extensions to the metadata, refusing a field that differs."""
    for key, value in prebuilt.items():
        if key in _UNMERGED_FIELDS:
            continue
        if key in metadata and metadata[key] != value:
            raise ValueError(f"Conflicting PrebuiltCollection metadata field: {key}")
        metadata[key] = deepcopy(value)
    extensions.extend(extension for extension in prebuilt.get("stac_extensions", []) if extension not in extensions)


def _expand_extent(extent: dict[str, Any], documents: list[dict[str, Any]], items: list[Item]) -> None:
    """Set the overall bbox and interval of an extent to cover every PrebuiltCollection and Item."""
    boxes = [box for prebuilt in documents for box in prebuilt["extent"]["spatial"]["bbox"]]
    bounds: list[Sequence[float]] = [bounds_2d(box) for box in boxes]
    bounds.extend(bound for item in items if (bound := geometry_bounds(item.geometry)) is not None)
    extent["spatial"]["bbox"][0] = union_bounds(bounds)
    intervals = [interval for prebuilt in documents for interval in prebuilt["extent"]["temporal"]["interval"]]
    for item in items:
        properties = item.properties
        start = properties.get("start_datetime") or properties.get("datetime")
        end = properties.get("end_datetime") or properties.get("datetime")
        if start is not None or end is not None:
            intervals.append([start, end])
    starts = [interval[0] for interval in intervals]
    ends = [interval[1] for interval in intervals]
    extent["temporal"]["interval"][0] = [
        min(starts, key=_instant) if all(value is not None for value in starts) else None,
        max(ends, key=_instant) if all(value is not None for value in ends) else None,
    ]


def _instant(value: str) -> datetime:
    """Parse an ISO 8601 datetime, reading one without a time zone as UTC."""
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result


def _retarget_dataset_refs(metadata: dict[str, Any], prebuilt_ids: set[str], collection_id: str) -> None:
    """Point `ffrd.dataset_refs` that named a PrebuiltCollection at the combined Collection."""
    ffrd = metadata.get(FFRD)
    if isinstance(ffrd, dict) and isinstance(ffrd.get(FFRD_DATASET_REFS), list):
        for reference in ffrd[FFRD_DATASET_REFS]:
            if isinstance(reference, dict) and reference.get("collection_id") in prebuilt_ids:
                reference["collection_id"] = collection_id


def _read(href: str, collection_href: str, client: BaseClient) -> bytes:
    """Read a local document or a document in the PrebuiltCollection's own S3 bucket."""
    parsed = urlsplit(href)
    if parsed.query or parsed.fragment:
        raise ValueError(f"Prebuilt document reference cannot contain a query or fragment: {href}")
    if parsed.scheme == "s3":
        if bucket(collection_href) != parsed.netloc:
            raise ValueError(f"Prebuilt Item documents must be in the PrebuiltCollection's bucket: {href}")
        return read_bytes(client, parsed.netloc, s3_key(href))
    if parsed.scheme == "file" and not parsed.netloc:
        return Path(unquote(parsed.path)).read_bytes()
    raise ValueError(f"Unsupported prebuilt document reference: {href}")


def prebuilt_href(rule: CollectionRule, root: Path, provenance: SourceProvenance) -> str:
    """Resolve one explicitly named PrebuiltCollection without reading it."""
    path = rule.path.pattern
    if any(character in path for character in "*?[]{}") or not path.casefold().endswith(".json"):
        raise ValueError("PrebuiltCollection must name one specific Collection JSON file")
    source = provenance.read_location(root / "collection.csv")
    if is_s3(source):
        href = resolve_href(source, "/" + path if rule.bucket_root else path)
        if bucket(href) != bucket(source):
            raise ValueError("PrebuiltCollection must be in the input bucket")
    else:
        href = (Path("/") / path if rule.bucket_root else root / path).resolve().as_uri()
    return href


def load_prebuilt_collection(
    rule: CollectionRule, root: Path, provenance: SourceProvenance, validator: DocumentValidator
) -> PrebuiltSource | None:
    """Read one explicitly named PrebuiltCollection and its Item documents.

    Imported STAC 1.0.0 content is accepted for backward compatibility. Newly generated output still uses the
    configured `out_stac_version` or a newer prebuilt version.
    """
    client = provenance.client
    href = prebuilt_href(rule, root, provenance)
    document = _read_collection_document(href, client)
    if not validator.collection(document, where=href):
        return None
    document.setdefault("links", [])
    validator.stamp_stac_version(document, href, allow_legacy_1_0=True)
    require_safe_id(document["id"], "PrebuiltCollection")
    links = document["links"]
    parquet_links = [link for link in links if is_parquet_link(link)]
    if len(parquet_links) > 1:
        raise ValueError(f"PrebuiltCollection has multiple Item Parquet links: {href}")
    items, item_sources = _read_item_documents(href, links, parquet_links, client)
    kept = []
    for item, item_source in zip(items, item_sources):
        if validator.item(item, where=item_source):
            _resolve_item(item, item_source, from_parquet=bool(parquet_links))
            validator.stamp_stac_version(item, item_source, allow_legacy_1_0=True)
            kept.append(item)
    for asset in document["assets"].values():
        asset["href"] = resolve_href(href, asset["href"])
    document["links"] = [
        {**link, "href": resolve_href(href, link["href"])}
        for link in links
        if link["rel"] not in UP_RELS | {"item"} and link not in parquet_links
    ]
    imported = [Item.from_dict(item) for item in kept]
    for item in imported:
        item.ingested = True
        item.source_path = f"prebuilt:{item.id}"
    return PrebuiltSource(href, Collection.from_dict(document), imported, tuple(dict.fromkeys((href, *item_sources))))


def _read_collection_document(href: str, client: BaseClient) -> dict[str, Any]:
    """Read a PrebuiltCollection document, filling in the title, version, and assets it may lack."""
    document = json_object(_read(href, href, client), f"PrebuiltCollection {href}")
    document.setdefault("title", document.get("description"))
    document.setdefault("version", layout.INITIAL_VERSION.as_str())
    document.setdefault("assets", {})
    return document


def _read_item_documents(
    href: str, links: Sequence[dict[str, Any]], parquet_links: Sequence[dict[str, Any]], client: BaseClient
) -> tuple[list[dict[str, Any]], list[str]]:
    """Read the Items a PrebuiltCollection links, from its one Parquet file or its `item` documents, with their sources."""
    if parquet_links:
        item_source = resolve_href(href, parquet_links[0]["href"])
        if (item_bucket := bucket(item_source)) is not None:
            if item_bucket != bucket(href):
                raise ValueError(f"Prebuilt Item documents must be in the PrebuiltCollection's bucket: {item_source}")
            with open_s3_range(item_source, client, encoded_key=True) as stream:
                items = parquet_items(stream)
        else:
            items = parquet_items(_read(item_source, href, client))
        return items, [item_source] * len(items)
    item_sources = [resolve_href(href, link["href"]) for link in links if link.get("rel") == "item"]
    items = []
    for item_source in item_sources:
        items.append(json_object(_read(item_source, href, client), f"prebuilt Item {item_source}"))
    return items, item_sources


def _resolve_item(item: dict[str, Any], item_source: str, *, from_parquet: bool) -> None:
    """Fill in the links and assets an Item may lack, check its ID, and make its hrefs absolute."""
    item.setdefault("links", [])
    item.setdefault("assets", {})
    require_safe_id(item["id"], "Prebuilt Item")
    if from_parquet:
        self_links = [link["href"] for link in item["links"] if link["rel"] == "self"]
        if len(self_links) > 1:
            raise ValueError(f"Prebuilt Item has multiple self links: {item['id']!r}")
        if self_links:
            item_source = resolve_href(item_source, self_links[0])
    resolve_item_hrefs(item, item_source)
