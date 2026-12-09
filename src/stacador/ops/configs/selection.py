"""Choose which configured Collections a command runs on: one solo root, or one group (`--collection`)."""

from dataclasses import dataclass, replace

from stacador.ops.configs.catalog import CatalogConfig, CollectionGroup
from stacador.utils.paths import Location


@dataclass(frozen=True)
class Selection:
    """One solo input root, or every root of one group, and the catalog.yaml text that names it."""

    entry: str
    roots: tuple[Location, ...]
    group: CollectionGroup | None = None


def location_identity(location: Location) -> str:
    """Return an s3:// or file:// URL without a trailing slash, for comparing locations."""
    return (location.value if location.is_s3 else location.local_path.as_uri()).rstrip("/")


def selections(catalog: CatalogConfig) -> list[Selection]:
    """Return every solo root and every group, in catalog.yaml order."""
    return [Selection(root.entry or root.value, (root,)) for root in catalog.collection_solo_roots] + [
        Selection(group.entry, tuple(group.roots), group) for group in catalog.collection_groups
    ]


def select(catalog: CatalogConfig, selector: str) -> Selection:
    """Resolve `--collection` to the root or group whose catalog.yaml text equals it, character for character."""
    choices = selections(catalog)
    for selection in choices:
        if selection.entry == selector:
            return selection
    for group in catalog.collection_groups:
        if any(root.entry == selector for root in group.roots):
            raise ValueError(f"{selector!r} is a root of group {group.entry!r}. Use --collection {group.entry}")
    raise ValueError(
        f"--collection {selector!r} is not in catalog.yaml. Copy one of: {', '.join(s.entry for s in choices)}"
    )


def narrow(catalog: CatalogConfig, selection: Selection | None) -> CatalogConfig:
    """Limit the catalog to the selected root or group, or keep all of it for None."""
    if selection is None:
        return catalog
    if selection.group is not None:
        return replace(catalog, collection_solo_roots=(), collection_groups=(selection.group,))
    return replace(catalog, collection_solo_roots=selection.roots, collection_groups=())
