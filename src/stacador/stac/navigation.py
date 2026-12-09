"""Keep the navigation links (root, parent, child) of the Output catalog and its Collections on the newest versions."""

import copy
import logging
import posixpath
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path, PurePath, PurePosixPath
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import pystac

from stacador.constants import (
    FFRD,
    FFRD_CATALOG_TYPE,
    JSON_MEDIA_TYPE,
    LATEST_VERSION_REL,
    PREDECESSOR_REL,
    PROMOTION_PREFIX,
    VERSION_EXTENSION,
)
from stacador.stac import layout
from stacador.stac.catalogs import Catalog
from stacador.stac.collections import Collection
from stacador.stac.links import Link, relinked
from stacador.utils.paths import Location
from stacador.utils.schema import json_object

LOGGER = logging.getLogger(__name__)


def set_predecessors(document: pystac.Catalog, hrefs: Sequence[str]) -> None:
    """Replace a document's predecessor-version links, declaring the Versioning extension when it has any."""
    document.links = [link for link in document.links if link.rel != PREDECESSOR_REL]
    document.links.extend(Link(PREDECESSOR_REL, href, JSON_MEDIA_TYPE) for href in hrefs)
    if hrefs and VERSION_EXTENSION not in document.stac_extensions:
        document.stac_extensions.append(VERSION_EXTENSION)


def newest_collection[T: str | PurePath](names: Iterable[T]) -> T | None:
    """Return the newest Collection document among names, paths, or S3 keys, or None."""
    versioned = [(version, name) for name in names if (version := layout.collection_version(str(name)))]
    return max(versioned)[1] if versioned else None


def _href(from_file: str, to_file: str) -> str:
    """Return the relative href from one file to another, both paths below the same root folder."""
    relative = posixpath.relpath(to_file, posixpath.dirname(from_file) or ".")
    return relative if relative.startswith("..") else f"./{relative}"


def stable_catalog_document(
    source: Catalog,
    existing: Catalog | None,
    *,
    root_file: str,
    version_file: str,
    catalog_type: str,
    ffrd: bool = False,
) -> Catalog:
    """Return the stable root catalog: every earlier child kept, `version_file` added and marked latest.

    Args:
        source: The versioned catalog, whose id, title, description, and other metadata the root takes.
        existing: The current stable root, or None when there is none yet.
        root_file: The stable root's path below the catalog folder, such as `catalog.json`.
        version_file: The versioned catalog's path below the same folder.
        catalog_type: The `ffrd.catalog_type` this root reports when FFRD metadata is enabled.
        ffrd: Whether to apply FFRD metadata.

    Returns:
        A stable Catalog retaining earlier version links and pointing `latest-version` at `version_file`.
    """
    document = {key: copy.deepcopy(value) for key, value in source.to_dict().items() if key != "links"}
    source_id = document.get("id")
    if isinstance(source_id, str) and not source_id.endswith("_root"):
        document["id"] = f"{source_id}_root"
    document.pop("version", None)
    for key in [key for key in document if key.startswith(PROMOTION_PREFIX)]:
        document.pop(key)
    existing_ffrd = existing.to_dict().get(FFRD) if existing else None
    source_ffrd = document.get(FFRD)
    if ffrd:
        merged_ffrd = dict(existing_ffrd) if isinstance(existing_ffrd, Mapping) else {}
        if isinstance(source_ffrd, Mapping):
            merged_ffrd.update(source_ffrd)
        document[FFRD] = {**merged_ffrd, FFRD_CATALOG_TYPE: catalog_type}
    elif FFRD in document:
        document.pop(FFRD)
    href = _href(root_file, version_file)
    children = [
        relinked(link, link.href)
        for link in (existing.links if existing else [])
        if link.rel == "child" and posixpath.normpath(link.href) != posixpath.normpath(href)
    ]
    self_href = f"./{posixpath.basename(root_file)}"
    root = Catalog.from_dict({**document, "links": []})
    root.links = [
        Link("self", self_href, JSON_MEDIA_TYPE),
        Link("root", self_href, JSON_MEDIA_TYPE),
        *children,
        Link("child", href, JSON_MEDIA_TYPE),
        Link(LATEST_VERSION_REL, href, JSON_MEDIA_TYPE),
    ]
    set_predecessors(root, [child.href for child in children if layout.catalog_version(child.href)])
    return root


def update_parent_links(parent: Collection, children: Sequence[Path], label: str, *, add_missing: bool = False) -> bool:
    """Point existing direct child links at specified Collection versions."""
    links = parent.links
    changed = False
    for child in children:
        child_directory = child.parent.name
        matches = [
            index
            for index, link in enumerate(links)
            if link.rel == "child"
            and unquote(urlsplit(link.href).path).removeprefix("./").startswith(child_directory + "/")
            and layout.collection_version(urlsplit(link.href).path)
        ]
        href = f"./{child_directory}/{child.name}"
        if not matches and add_missing:
            links.append(Link("child", href, JSON_MEDIA_TYPE))
            changed = True
            continue
        if len(matches) != 1:
            raise ValueError(f"Parent collection {label} must have exactly one child link for {child_directory}")
        if links[matches[0]].href != href:
            links[matches[0]] = relinked(links[matches[0]], href)
            changed = True
    return changed


def _link_folder(href: str) -> tuple[str, str, str]:
    parsed = urlsplit(href)
    return parsed.scheme, parsed.netloc, PurePosixPath(unquote(parsed.path)).parent.as_posix()


def preserve_navigation(document: Collection, previous: bytes, label: str) -> None:
    """Retain published root, parent, and child links that belong to the Collection."""
    existing = json_object(previous, f"existing Collection {label}")
    if not isinstance(existing.get("links"), list):
        raise ValueError(f"Existing Collection has no links list: {label}")
    links = document.links
    # Root and parent links fill a gap only. A published child link replaces the new one for the same folder.
    for raw in existing["links"]:
        if not isinstance(raw, dict) or raw.get("rel") not in {"root", "parent", "child"}:
            continue
        if not isinstance(raw.get("href"), str) or not raw["href"]:
            raise ValueError(f"Existing Collection has an invalid navigation link: {label}")
        link = Link.from_dict(raw)
        if link.rel in {"root", "parent"}:
            if not any(candidate.rel == link.rel for candidate in links):
                links.append(link)
            continue
        folder = _link_folder(link.href)
        matches = [
            index
            for index, candidate in enumerate(links)
            if candidate.rel == "child" and _link_folder(candidate.href) == folder
        ]
        if len(matches) > 1:
            raise ValueError(f"Collection has ambiguous child links: {label}")
        if matches:
            links[matches[0]] = link
        else:
            links.append(link)


def refresh_child_links(
    document: Collection, directory: Path, selected: set[Path], latest: Callable[[Path], str | None]
) -> None:
    """Keep links to untouched children on their latest existing Collection files, named by `latest`."""
    for index, link in enumerate(document.links):
        if link.rel != "child":
            continue
        parsed = urlsplit(link.href)
        path = PurePosixPath(unquote(parsed.path))
        if parsed.scheme or parsed.netloc or path.is_absolute():
            continue
        if not layout.collection_version(path.name):
            continue
        normalized = PurePosixPath(posixpath.normpath(posixpath.join(directory.as_posix(), path.parent.as_posix())))
        if normalized.is_absolute() or ".." in normalized.parts:
            continue
        child = Path(*normalized.parts)
        name = layout.collection_file(layout.INITIAL_VERSION) if child in selected else latest(child)
        if child not in selected:
            LOGGER.info("Preserving unselected child link: %s", link.href)
        if name is not None:
            relative = (path.parent / name).as_posix()
            if parsed.path.startswith("./"):
                relative = "./" + relative
            href = urlunsplit(("", "", quote(relative, safe="/-._~"), parsed.query, parsed.fragment))
            document.links[index] = relinked(link, href)


def _catalog_child_path(href: str, output: Location) -> PurePosixPath | None:
    """Return the out_catalog_root-relative file a catalog child href names, or None if it points elsewhere."""
    parsed = urlsplit(href)
    raw_path = unquote(parsed.path)
    if parsed.scheme:
        if not output.is_s3 or parsed.scheme != "s3" or parsed.netloc != output.bucket:
            return None
        prefix = output.key.rstrip("/")
        raw_path = raw_path.lstrip("/")
        if prefix:
            if not raw_path.startswith(prefix + "/"):
                return None
            raw_path = raw_path[len(prefix) + 1 :]
    elif parsed.netloc or raw_path.startswith("/"):
        return None
    path = PurePosixPath(raw_path)
    return None if ".." in path.parts else path


def _retargeted_href(href: str, relative: str, output: Location) -> str:
    """Return an href to `relative` (a path below the output root) written the way `href` is: S3 URL, `./`, or plain."""
    parsed = urlsplit(href)
    if parsed.scheme == "s3":
        relative = "/" + "/".join(part for part in (output.key.rstrip("/"), relative) if part)
    elif parsed.path.startswith("./"):
        relative = "./" + relative
    return urlunsplit((parsed.scheme, parsed.netloc, quote(relative, safe="/-._~"), parsed.query, parsed.fragment))


def point_catalog_children(
    document: Catalog, files: Mapping[PurePosixPath, str], output: Location, *, add_missing: bool = False
) -> bool:
    """Point the catalog's child links for each Collection folder at its given file, keeping each href's form."""
    links = document.links
    seen: set[PurePosixPath] = set()
    changed = False
    for index, link in enumerate(links):
        if link.rel != "child":
            continue
        path = _catalog_child_path(link.href, output)
        if path is None or path.parent not in files:
            continue
        if path.parent in seen:
            raise ValueError(f"Catalog has ambiguous child links for {path.parent}")
        seen.add(path.parent)
        href = _retargeted_href(link.href, (path.parent / files[path.parent]).as_posix(), output)
        if link.href != href:
            links[index] = relinked(link, href)
            changed = True
    if add_missing:
        for directory, name in files.items():
            if directory in seen:
                continue
            href = quote((directory / name).as_posix(), safe="/-._~")
            links.append(Link("child", href, JSON_MEDIA_TYPE))
            changed = True
    return changed
