"""Build the catalog documents a promotion publishes: the versioned Tier catalog and the stable root."""

import posixpath
from collections.abc import Callable

from stacador.constants import (
    JSON_MEDIA_TYPE,
    PROMOTED_FROM_REL,
    PROMOTION_LOG_REL,
    PROMOTION_RUN_ID,
    PROMOTION_TIER,
)
from stacador.ops.promote.publish.context import PublicationContext
from stacador.semver import SemVer
from stacador.stac import layout
from stacador.stac.catalogs import Catalog
from stacador.stac.links import Link, relinked
from stacador.stac.navigation import set_predecessors
from stacador.stac.navigation import stable_catalog_document as build_stable_catalog
from stacador.utils.paths import external, relative, resolve
from stacador.utils.store import Store


def previous_in_tier(
    store: Store, directory: str, parse: Callable[[str], SemVer | None], version: SemVer
) -> str | None:
    """Return the file name of the newest version in a tier folder older than `version`, or None."""
    names = [url.rsplit("/", 1)[-1] for url in store.list(directory) if url.rsplit("/", 1)[0] + "/" == directory]
    return layout.previous_name(names, parse, version)


def tier_catalog_document(
    context: PublicationContext, source: Catalog, source_url: str, *, tier_title: str, log_url: str
) -> Catalog:
    """Return the tier's catalog: the source catalog, versioned, linked to promoted children and its run log."""
    target_url = context.target_catalog
    document = source.copy()
    document.extra_fields["version"] = context.plan.version.as_str()
    document.extra_fields[PROMOTION_RUN_ID] = context.run_id
    document.extra_fields[PROMOTION_TIER] = tier_title
    catalog_file = target_url.rsplit("/", 1)[-1]
    children = []
    for link in source.links:
        if link.rel != "child":
            continue
        url = resolve(source_url, link.href)
        if url in context.doc_map:
            children.append(relinked(link, relative(target_url, context.doc_map[url])))
    document.links = [
        Link("self", catalog_file, JSON_MEDIA_TYPE),
        Link("root", catalog_file, JSON_MEDIA_TYPE),
        *children,
        Link(PROMOTED_FROM_REL, external(source_url), JSON_MEDIA_TYPE),
        Link(PROMOTION_LOG_REL, relative(target_url, log_url), JSON_MEDIA_TYPE),
    ]
    directory = target_url.rsplit("/", 1)[0] + "/"
    previous = previous_in_tier(context.store, directory, layout.catalog_version, context.plan.version)
    set_predecessors(document, [previous] if previous else [])
    return document


def stable_catalog_document(
    context: PublicationContext,
    source: Catalog,
    existing: Catalog | None,
    *,
    tier_title: str,
    root_file: str,
    ffrd: bool = False,
) -> Catalog:
    """Return the tier's stable root, keeping earlier version children and making this version latest."""
    return build_stable_catalog(
        source,
        existing,
        root_file=root_file,
        version_file=posixpath.basename(context.target_catalog),
        catalog_type=tier_title,
        ffrd=ffrd,
    )
