"""Decide which Collections to promote, which files to copy, and which source files are dropped."""

import hashlib
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from typing import Any

import pystac

from stacador.constants import (
    CONFIG_FILENAMES,
    PROMOTED_FROM_REL,
    PROMOTION_ERROR_PREVIEW_LIMIT,
    PROMOTION_LOG_REL,
)
from stacador.ops.datafiles.operations import DataFileOperation, FilePlan, Outcome
from stacador.ops.datafiles.transforms import plan as plan_datafile_operation
from stacador.ops.datafiles.units import copy_unit
from stacador.ops.promote.history import PreviousRun, PromotionError
from stacador.ops.promote.locations import TierLocations
from stacador.semver import SemVer
from stacador.stac import layout
from stacador.stac.collections import Collection
from stacador.stac.items import Item
from stacador.stac.links import UP_RELS
from stacador.stac.published import PublishedCatalog, PublishedCollection
from stacador.utils.paths import external, is_gdb, is_store_href, resolve
from stacador.utils.store import Stat, Store

PROMOTION_NAVIGATION_RELS = UP_RELS | {"child", "item", "collection", PROMOTED_FROM_REL, PROMOTION_LOG_REL}


@dataclass
class Plan:
    """Everything decided before any data is written."""

    version: SemVer
    promoted: list[str]
    reused: dict[str, dict[str, Any]]
    operations: list[DataFileOperation]
    missing: dict[str, list[str]]
    signatures: dict[str, str]
    targets: dict[str, str]

    @property
    def output_hrefs(self) -> set[str]:
        """Return every physical output currently promised by the plan."""
        return {
            output.href
            for operation in self.operations
            for output in operation.outputs
            if operation.outcome != Outcome.DROPPED
        }

    @cached_property
    def _href_targets(self) -> dict[str, str]:
        return {source: target for operation in self.operations for source, target in operation.href_map.items()}

    def asset_target(self, source: str) -> str | None:
        """Return the planned target for a logical source Href, or None when promotion does not place it."""
        return self._href_targets.get(source)

    def summary(self) -> dict[str, Any]:
        """Return human-readable counts for logs and records."""
        records = self.records()
        counts: dict[str, int] = {}
        for record in records:
            counts[record["outcome"]] = counts.get(record["outcome"], 0) + 1
        summary: dict[str, Any] = {
            "version": self.version.as_str(),
            "collections promoted": len(self.promoted),
            "collections kept from earlier runs": len(self.reused),
            "file outcomes": counts,
            "bytes copied": sum(record["size"] for record in records if record["outcome"] == Outcome.COPY),
            "missing source files": sum(len(self.missing.get(key, [])) for key in self.promoted),
        }
        processed = sum(record["size"] for record in records if record["outcome"] == Outcome.PROCESS)
        if processed:
            summary["bytes processed"] = processed
        return summary

    def records(self) -> list[dict[str, Any]]:
        """Return the PLAN, COMPLETE, and ERR records of every operation, in plan order."""
        return [record for operation in self.operations for record in operation.records()]

    def state(self, target_root: str) -> dict[str, dict[str, str]]:
        """Return each published Collection's signature and target. Kept Collections keep their earlier state."""
        return {
            key: self.reused[key]
            if key in self.reused
            else {"signature": self.signatures[key], "target": target[len(target_root) :]}
            for key, target in self.targets.items()
            if target
        }


class Lookup:
    """Find file fingerprints, listing each folder once instead of one HEAD per file."""

    def __init__(self, store: Store, known: dict[str, Stat]) -> None:
        """Start from fingerprints already listed."""
        self.store = store
        self.known = known
        self.listed: set[str] = set()

    def stat(self, url: str) -> Stat | None:
        """Return a fingerprint, listing the parent folder on first use."""
        if url not in self.known:
            directory = url.rsplit("/", 1)[0] + "/"
            if directory not in self.listed:
                self.listed.add(directory)
                self.known.update(self.store.list_dir(directory))
        return self.known.get(url)


def _copy_unit(url: str, listing: Lookup, store: Store) -> list[str]:
    """Return the files that must be copied for an asset href: a zip for its members, a whole .gdb folder."""
    url = copy_unit(url)
    if is_gdb(url):
        url += "/"
    if url.endswith("/"):
        return [path for path in listing.known if path.startswith(url)] or list(store.list(url))
    if listing.stat(url) is not None:
        return [url]
    return list(store.list(url + "/"))


class SourceScan:
    """The source tier as promotion sees it: each Collection's input files, the data files its metadata tracks, and its signature.

    Attributes:
        tracked: For each Collection key, the data files its assets point at, with their fingerprints.
        assets: Each asset URL mapped to where promotion will copy it.
        missing: For each Collection key, the asset and link targets that do not exist at the source.
        signatures: For each Collection key, a hash that changes when any input or metadata file changes.
    """

    def __init__(
        self, store: Store, published: PublishedCatalog, roots: Mapping[str, Sequence[str]], locations: TierLocations
    ) -> None:
        """List every input root once, then scan each Collection."""
        self.store = store
        self.locations = locations
        self.roots_by_key = {key: [locations.source_root + rel for rel in roots[key]] for key in published.collections}
        self.listings = {root: store.list(root) for key_roots in self.roots_by_key.values() for root in key_roots}
        all_roots = sorted(self.listings, key=len, reverse=True)
        self.owner_root = {
            url: next(root for root in all_roots if url.startswith(root))
            for listing in self.listings.values()
            for url in listing
        }
        self.known: dict[str, Stat] = {url: stat for listing in self.listings.values() for url, stat in listing.items()}
        self.lookup = Lookup(store, self.known)
        self.tracked: dict[str, dict[str, Stat]] = {}
        self.asset_files: dict[str, dict[str, set[str]]] = {}
        self.assets: dict[str, str] = {}
        self.missing: dict[str, list[str]] = {}
        self.signatures: dict[str, str] = {}
        for key, doc in published.collections.items():
            self.asset_files[key] = {}
            self.tracked[key] = self._track(key, doc)
            self.signatures[key] = self._signature(key, doc)

    def own_files(self, key: str) -> dict[str, Stat]:
        """Return the files under a Collection's input roots, leaving out any that a nested root owns."""
        return {
            url: stat
            for root in self.roots_by_key[key]
            for url, stat in self.listings[root].items()
            if self.owner_root[url] == root
        }

    def all_tracked(self) -> set[str]:
        """Return every data file that any Collection's metadata tracks."""
        return {url for files in self.tracked.values() for url in files}

    @staticmethod
    def _holders(doc: PublishedCollection) -> Iterator[tuple[str, Collection | Item]]:
        """Yield each document that holds hrefs with the URL those hrefs are relative to."""
        item_sources = {item_id: url for url, item_id in doc.item_urls.items()}
        yield doc.url, doc.document
        for item in doc.items:
            if item.metadata_kind not in {layout.STAC_CONFIG, layout.WARNINGS}:
                yield item_sources.get(item.id, doc.parquet_url or doc.url), item

    def _track(self, key: str, doc: PublishedCollection) -> dict[str, Stat]:
        """Find the data files a Collection's metadata points at, and note the targets that do not exist."""
        files: dict[str, Stat] = {}
        for base, holder in self._holders(doc):
            for asset in holder.assets.values():
                self._track_asset(key, base, asset.href, files)
            for link in holder.links:
                self._check_link(key, base, link)
        return files

    def _track_asset(self, key: str, base: str, href: str, files: dict[str, Stat]) -> None:
        if not is_store_href(href):
            return
        locations = self.locations
        url = resolve(base, href)
        if not url.startswith(locations.source_root) or url.startswith(locations.source_stac) and layout.report_of(url):
            return
        self.assets[url] = locations.target_root + url[len(locations.source_root) :]
        members = _copy_unit(url, self.lookup, self.store)
        if not members:
            self.missing.setdefault(key, []).append(url)
            return
        self.asset_files[key].setdefault(url, set()).update(members)
        for member in members:
            stat = self.known.get(member) or self.lookup.stat(member) or self.store.stat(member)
            if stat is not None:
                files[member] = stat
                self.known[member] = stat

    def _check_link(self, key: str, base: str, link: pystac.Link) -> None:
        href = link.href
        if link.rel in PROMOTION_NAVIGATION_RELS or not is_store_href(href):
            return
        url = resolve(base, href)
        locations = self.locations
        if (
            url.startswith(locations.source_root)
            and not url.startswith(locations.source_stac)
            and not _copy_unit(url, self.lookup, self.store)
        ):
            self.missing.setdefault(key, []).append(url)

    def _signature(self, key: str, doc: PublishedCollection) -> str:
        """Hash the fingerprints of the input files, the tracked data files, and the Collection's STAC files."""
        stac_files = [doc.url, *([doc.parquet_url] if doc.parquet_url else []), *doc.item_urls]
        stac_stats = {url: self.store.stat(url) for url in stac_files}
        source_root = self.locations.source_root
        fingerprint = sorted(
            [url[len(source_root) :], *stat.fingerprint()]
            for url, stat in {**self.own_files(key), **self.tracked[key], **stac_stats}.items()
            if stat is not None
        )
        return hashlib.sha256(json.dumps(fingerprint).encode("utf-8")).hexdigest()


def _changed_keys(
    published: PublishedCatalog, scope: set[str], previous: PreviousRun, signatures: Mapping[str, str]
) -> set[str]:
    """Return the in-scope Collections whose signature differs from the last run, plus all their ancestors."""
    changed = {key for key in scope if previous.state.get(key, {}).get("signature") != signatures[key]}
    for key in list(changed):
        parent = published.parent_key(key)
        while parent is not None and parent not in changed:
            changed.add(parent)
            parent = published.parent_key(parent)
    return changed


def _copy_entry(
    store: Store, target_lookup: Lookup, previous_files: Mapping[str, Mapping[str, Any]], entry: FilePlan, target: str
) -> tuple[FilePlan, bool]:
    """Decide whether a file is copied, unchanged since the last run, or already present.

    The flag is True when the target exists with different bytes (an overwrite conflict).
    """
    url, stat = entry.src, entry.stat
    earlier = previous_files.get(external(url))
    if earlier and [earlier.get("size"), earlier.get("src_etag") or earlier.get("src_dt")] == stat.fingerprint():
        if target_lookup.stat(target) is not None:
            entry.outcome = Outcome.UNCHANGED
            entry.src_md5sum, entry.tgt_md5sum = earlier.get("src_md5sum"), earlier.get("tgt_md5sum")
            entry.tgt_etag = earlier.get("tgt_etag")
        return entry, False
    if target_lookup.stat(target) is None:
        return entry, False
    entry.src_md5sum = store.source_md5(url, stat)
    entry.tgt_md5sum = store.target_md5(target)
    if entry.src_md5sum == entry.tgt_md5sum:
        entry.outcome = Outcome.ALREADY_PRESENT
        entry.tgt_etag = (target_lookup.stat(target) or stat).etag
        return entry, False
    return entry, True


def _dropped_plans(scan: SourceScan, key: str, copied_everywhere: set[str]) -> list[FilePlan]:
    """Plan the files in a Collection's folders that nothing tracks, so they are dropped."""
    return [
        FilePlan(url, None, Outcome.DROPPED, stat, key)
        for root in scan.roots_by_key[key]
        for url, stat in sorted(scan.listings[root].items())
        if scan.owner_root[url] == root
        and url not in copied_everywhere
        and url.rsplit("/", 1)[-1] not in CONFIG_FILENAMES
    ]


def _operations(
    plans: Sequence[FilePlan],
    asset_files: Mapping[str, Mapping[str, set[str]]],
    assets: Mapping[str, str],
    mode: str,
) -> list[DataFileOperation]:
    """Group each physical input set into one operation that serves every logical Href on it, in plan order."""
    by_source = {entry.src: entry for entry in plans}
    grouped: dict[tuple[str, ...], dict[str, Any]] = {}
    group_of: dict[str, tuple[str, ...]] = {}
    for collection_assets in asset_files.values():
        for source_href, members in collection_assets.items():
            physical = tuple(sorted(member for member in members if member in by_source))
            if not physical:
                continue
            group = grouped.setdefault(physical, {"hrefs": [], "targets": {}})
            group["hrefs"].append(source_href)
            group["targets"][source_href] = assets[source_href]
            for member in physical:
                group_of.setdefault(member, physical)
    operations = []
    emitted: set[str] = set()
    for entry in plans:
        if entry.src in emitted:
            continue
        physical = group_of.get(entry.src)
        if physical is None:
            operation = entry.as_operation(mode)
            if entry.outcome == Outcome.MISSING_SOURCE and entry.src in assets:
                operation.href_map = {entry.src: assets[entry.src]}
            operations.append(operation)
            emitted.add(entry.src)
            continue
        group = grouped[physical]
        files = [by_source[source] for source in physical if source not in emitted]
        operations.append(
            plan_datafile_operation(mode, entry.collection, sorted(group["hrefs"]), group["targets"], files)
        )
        emitted.update(file.src for file in files)
    return operations


def build_plan(
    store: Store,
    published: PublishedCatalog,
    roots: Mapping[str, Sequence[str]],
    *,
    locations: TierLocations,
    version: SemVer,
    previous: PreviousRun,
    selected: set[str] | None,
    allow_data_overwrite: bool,
) -> Plan:
    """Decide what to promote, what to copy, and what is dropped."""
    docs = published.collections
    source_root, target_root, stac_rel = locations.source_root, locations.target_root, locations.stac_rel
    scan = SourceScan(store, published, roots, locations)
    tracked, missing, signatures = scan.tracked, scan.missing, scan.signatures

    changed = _changed_keys(published, set(docs) if selected is None else selected, previous, signatures)
    reused = {key: previous.state[key] for key in docs if key not in changed and key in previous.state}
    targets = {
        key: f"{target_root}{stac_rel}{key}/{layout.collection_file(version)}" if key in changed else "" for key in docs
    }
    targets.update({key: target_root + state["target"] for key, state in reused.items()})

    previous_files = previous.copied()
    plans: list[FilePlan] = []
    conflicts = []
    planned: set[str] = set()
    target_lookup = Lookup(store, {})
    copied_everywhere = scan.all_tracked()
    for key in sorted(changed):
        for url, stat in sorted(tracked[key].items()):
            if url in planned:
                continue
            planned.add(url)
            target = target_root + url[len(source_root) :]
            entry = FilePlan(url, target, Outcome.COPY, stat, key)
            entry, conflict = _copy_entry(store, target_lookup, previous_files, entry, target)
            if conflict and not allow_data_overwrite:
                conflicts.append(external(target))
            plans.append(entry)
        plans.extend(_dropped_plans(scan, key, copied_everywhere))
        plans.extend(
            FilePlan(url, None, Outcome.MISSING_SOURCE, Stat(0, None, ""), key) for url in missing.get(key, [])
        )
    if conflicts:
        raise PromotionError(
            f"{len(conflicts)} target data files already exist with different bytes. Publish changed data under a new "
            f"folder version, or pass --allow-data-overwrite. First: {conflicts[:PROMOTION_ERROR_PREVIEW_LIMIT]}"
        )
    operations = _operations(plans, scan.asset_files, scan.assets, locations.tier.mode)
    return Plan(version, sorted(changed), reused, operations, missing, signatures, targets)
