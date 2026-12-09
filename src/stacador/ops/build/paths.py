"""Resolve source paths and asset identifiers for collection planning."""

from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

import pystac

from stacador.constants import DATABASE_EXTENSIONS
from stacador.ops.configs.rules import CollectionRule, PathPattern
from stacador.stac.items import create_asset, slug_key
from stacador.stac.links import Link
from stacador.utils.gis import media_type
from stacador.utils.paths import split_archive


def vector_layer_source(source_path: str) -> tuple[str, str | None]:
    """Split a GeoPackage or file-geodatabase virtual path into file and layer."""
    path_parts = PurePosixPath(source_path).parts
    containers = [
        PurePosixPath(*path_parts[: index + 1]).as_posix()
        for index, part in enumerate(path_parts[:-1])
        if part.casefold().endswith(DATABASE_EXTENSIONS)
    ]
    containers.sort(key=len, reverse=True)
    if not containers:
        return source_path, None
    container = containers[0]
    return container, source_path[len(container) + 1 :]


def asset_key(
    assets: dict[str, Any],
    source_path: str,
    *,
    item_path: str | None = None,
    rules: Sequence[tuple[PathPattern, Sequence[str]]] = (),
) -> str:
    """Return a unique asset key after applying the matching `asset_key_rules`."""
    basename = PurePosixPath(source_path).name
    for pattern, removals in rules:
        if item_path is None:
            break
        if (pattern.pattern == "." and item_path == ".") or pattern.matches(item_path):
            for removal in removals:
                basename = basename.replace(removal.replace("{parent}", PurePosixPath(source_path).parent.name), "")
    return slug_key(basename, assets)


def local_asset_href(collection_root: Path, source_path: str) -> str:
    """Build a local href for a file or virtual member inside a ZIP archive."""
    archive = split_archive(source_path)
    if archive is None:
        return (collection_root / source_path).resolve().as_uri()
    archive_path = (collection_root / archive[0]).resolve().as_uri()
    member_path = quote(archive[1], safe="/")
    return f"{archive_path}/{member_path}"


def layer_asset(
    collection_root: Path, source_path: str, *, title: str, role: str | None, description: str
) -> pystac.Asset:
    """Create an asset for a file, or for the whole GeoPackage when the path names one of its layers."""
    source_file, layer = vector_layer_source(source_path)
    is_gpkg_layer = layer is not None and PurePosixPath(source_file).suffix.casefold() == ".gpkg"
    asset_path = source_file if is_gpkg_layer else source_path
    asset = create_asset(
        href=local_asset_href(collection_root, asset_path),
        path=asset_path,
        title=title,
        role=role,
        description=description,
    )
    if is_gpkg_layer:
        asset.extra_fields["source:layer"] = layer
    return asset


def rule_href(collection_root: Path, path: str, bucket_root: bool) -> str:
    """Resolve a configured link to a local file URI or bucket-root reference."""
    if bucket_root:
        return path
    return local_asset_href(collection_root, path)


def rule_asset(collection_root: Path, source_path: str, rule: CollectionRule, default_role: str) -> pystac.Asset:
    """Create the asset an asset row describes for one matched file."""
    title = rule.description.expand(source_path)
    return layer_asset(
        collection_root,
        source_path,
        title=title,
        role=rule.role.value if rule.role else default_role,
        description=title,
    )


def rule_link(collection_root: Path, rule: CollectionRule) -> Link:
    """Create the `derived_from` link a link row describes."""
    path = rule.path.pattern
    return Link(
        "derived_from",
        rule_href(collection_root, path, rule.bucket_root),
        media_type(path),
        rule.description.expand(path),
    )
