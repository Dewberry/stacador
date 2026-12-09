"""Turn planned input roots into publishable Collections: flatten trees, merge groups, and name them."""

from collections.abc import Sequence
from copy import deepcopy

import pystac

from stacador.constants import SOURCE_PATH
from stacador.ops.build.plan import PlannedCollection
from stacador.stac import layout
from stacador.stac.collections import Collection
from stacador.stac.items import Item, derived_extent, unique_key
from stacador.stac.links import UP_RELS
from stacador.stac.warnings import WarningsItem


def flatten_collections(
    collections: Sequence[PlannedCollection],
) -> Sequence[PlannedCollection]:
    """Return every collection tree node in deterministic parent-first order."""
    flattened = []
    for collection in collections:
        flattened.append(collection)
        flattened.extend(flatten_collections(collection.children))
    return tuple(flattened)


def publishable_collections(
    tree: Sequence[PlannedCollection],
) -> Sequence[PlannedCollection]:
    """Flatten a planned tree, merge grouped input roots, and reject duplicate ungrouped collection IDs."""
    for collection in tree:
        _include_child_extents(collection)
    collections = flatten_collections(tree)
    ungrouped = [collection for collection in collections if collection.group_name is None]
    groups: dict[str, list[PlannedCollection]] = {}
    for collection in collections:
        if collection.group_name is not None:
            groups.setdefault(collection.group_name, []).append(collection)
    publishable: list[PlannedCollection] = [*ungrouped]
    publishable.extend(_merge_group(group_name, members) for group_name, members in sorted(groups.items()))
    identifiers = [collection.naming.id for collection in publishable]
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("Multiple collection plans have the same output identifier")
    return tuple(publishable)


def _include_child_extents(plan: PlannedCollection) -> None:
    """Set an implicit Collection extent to cover its Items and recursively assembled child Collections."""
    for child in plan.children:
        _include_child_extents(child)
    if plan.children and "extent" not in (plan.config.skeleton_metadata or {}) and not plan.prebuilt_sources:
        child_bboxes = (bbox for child in plan.children for bbox in child.collection.extent.spatial.bboxes)
        plan.collection.extent = pystac.Extent.from_dict(derived_extent(plan.items, child_bboxes))


def _group_collection(members: list[PlannedCollection], items: Sequence[Item]) -> Collection:
    """Combine the members' Collections: the first one's document, every member's assets, and one extent."""
    first = members[0]
    collection = first.collection.copy()
    collection.assets = {}
    for member in members:
        for key, asset in member.collection.assets.items():
            collection.assets[unique_key(key, collection.assets)] = asset
    # The first member's skeleton root and parent links stand for the group.
    collection.links = [
        *first.collection.links,
        *(link for member in members[1:] for link in member.collection.links if link.rel not in UP_RELS),
    ]
    if "extent" not in (first.config.skeleton_metadata or {}):
        child_bboxes = (
            bbox for member in members for child in member.children for bbox in child.collection.extent.spatial.bboxes
        )
        collection.extent = pystac.Extent.from_dict(derived_extent(items, child_bboxes))
    return collection


def _merge_metadata_items(members: list[PlannedCollection]) -> tuple[Item, ...]:
    """Merge the members' metadata Items that share a source path, keeping the first member's order."""
    merged_items: dict[str, Item] = {}
    for member in members:
        root = member.source_roots[0]
        for member_item in member.metadata_items:
            item = deepcopy(member_item)
            source_path = item.properties[SOURCE_PATH]
            if isinstance(item, WarningsItem):
                item.prefix_paths(root)
            if source_path not in merged_items:
                merged_items[source_path] = item
                continue
            merged = merged_items[source_path]
            if source_path == layout.STAC_CONFIG:
                merged.properties["source_roots"].extend(item.properties["source_roots"])
            if isinstance(item, WarningsItem) and isinstance(merged, WarningsItem):
                merged.merge(item)
            for key, asset in item.assets.items():
                merged.assets[unique_key(key, merged.assets)] = deepcopy(asset)
    return tuple(merged_items.values())


def _merge_group(group_name: str, members: list[PlannedCollection]) -> PlannedCollection:
    """Combine same-described member plans into a shared collection plan."""
    descriptions = {member.config.description.text for member in members}
    if len(descriptions) != 1:
        raise ValueError(f"Grouped roots in {group_name!r} must share one description")
    items = tuple(item for member in members for item in member.items)
    item_ids = [item.id for item in items]
    if len(item_ids) != len(set(item_ids)):
        raise ValueError(f"Grouped roots in {group_name!r} produced duplicate item IDs")
    first = members[0]
    collection = _group_collection(members, items)
    children = tuple(child for member in members for child in member.children)
    metadata_items = _merge_metadata_items(members)
    return PlannedCollection(
        root=first.root,
        config=first.config,
        children=children,
        items=items,
        collection=collection,
        group_name=group_name,
        metadata_items=metadata_items,
        planning_seconds=sum(member.planning_seconds for member in members),
        started_at=min((member.started_at for member in members if member.started_at), default=None),
        ended_at=max((member.ended_at for member in members if member.ended_at), default=None),
        output_path=first.output_path,
        prebuilt_sources=tuple(source for member in members for source in member.prebuilt_sources),
        prebuilt_dependencies=tuple(source for member in members for source in member.prebuilt_dependencies),
    )
