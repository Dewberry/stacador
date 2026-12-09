"""Resolve which configured Collections to clear and the empty version 0.1 document each one gets."""

import logging
import posixpath
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit

from botocore.client import BaseClient

from stacador.constants import JSON_MEDIA_TYPE
from stacador.ops.configs.catalog import CatalogConfig, Location
from stacador.ops.configs.collection import CollectionConfig, child_packages, package_roots
from stacador.ops.configs.rules import PrebuiltCollection
from stacador.ops.prebuilt import load_prebuilt_collection
from stacador.ops.provenance import SourceProvenance
from stacador.ops.skeleton import find_skeleton
from stacador.ops.staging_source import stage_catalog
from stacador.stac import layout
from stacador.stac.collections import Collection
from stacador.stac.items import create_collection
from stacador.stac.links import Link
from stacador.stac.validate import DocumentValidator
from stacador.utils import naming
from stacador.utils.paths import has_unsafe_segment

LOGGER = logging.getLogger("stacador.clear.targets")
NOTE = "This collection has been initialized and cleared (is empty)"
INITIAL_FILE = layout.collection_file(layout.INITIAL_VERSION)


@dataclass(frozen=True)
class ClearTarget:
    """One initialized Collection and its output location."""

    relative_directory: Path
    document: Collection
    collection_id: str


def overlaps(first: Path, second: Path) -> bool:
    """Return whether either path contains the other."""
    return first == second or first in second.parents or second in first.parents


def s3_overlap(first: str, second: str) -> bool:
    """Return whether either S3 key prefix contains the other."""
    first, second = first.strip("/"), second.strip("/")
    return (
        not first or not second or first == second or first.startswith(second + "/") or second.startswith(first + "/")
    )


def validate_s3_key(key: str) -> None:
    """Reject S3 paths that could escape a staged directory."""
    if key and ("\\" in key or "\x00" in key or has_unsafe_segment(key.split("/"))):
        raise ValueError(f"Unsafe S3 path: {key!r}")


class OutputArea:
    """The catalog's output location, for asking whether a Collection folder lies in or around another folder."""

    def __init__(self, output: Location) -> None:
        """Keep the output location, which is on S3 or local."""
        self.output = output

    def _key(self, relative_directory: Path) -> str:
        return "/".join(
            part for part in (self.output.key.rstrip("/"), relative_directory.as_posix()) if part and part != "."
        )

    def _directory(self, relative_directory: Path) -> Path:
        return (self.output.local_path / relative_directory).resolve()

    def where(self, relative_directory: Path) -> str:
        """Return a Collection folder as an S3 URI or a local path, for messages."""
        if self.output.is_s3:
            return f"s3://{self.output.bucket}/{self._key(relative_directory)}"
        return str(self._directory(relative_directory))

    def overlaps_location(self, relative_directory: Path, location: Location) -> bool:
        """Return whether a Collection folder contains, or is inside, a configured input root or skeleton."""
        if self.output.is_s3:
            return (
                location.is_s3
                and location.bucket == self.output.bucket
                and s3_overlap(self._key(relative_directory), location.key)
            )
        return not location.is_s3 and overlaps(self._directory(relative_directory), location.local_path.resolve())

    def overlaps_source_file(self, relative_directory: Path, source_url: str) -> bool:
        """Return whether a Collection folder contains, or is inside, the folder of a file at an `s3://` or `file://` URL."""
        parsed = urlsplit(source_url)
        if self.output.is_s3:
            if parsed.scheme != "s3" or parsed.netloc != self.output.bucket:
                return False
            source_directory = PurePosixPath(unquote(parsed.path).lstrip("/")).parent.as_posix()
            return s3_overlap(self._key(relative_directory), source_directory)
        if parsed.scheme != "file":
            return False
        return overlaps(self._directory(relative_directory), Path(unquote(parsed.path)).resolve().parent)


def check_overlap(catalog: CatalogConfig, relative_directory: Path) -> None:
    """Refuse a Collection output folder that contains or sits inside an input root or the skeleton."""
    skeleton = catalog.skeleton.source if catalog.skeleton else None
    locations = [("an input", root) for root in catalog.collection_roots]
    if isinstance(skeleton, Location):
        locations.append(("the skeleton", skeleton))
    area = OutputArea(catalog.output)
    for label, location in locations:
        if area.overlaps_location(relative_directory, location):
            raise ValueError(f"Collection output overlaps {label}: {area.where(relative_directory)}")


class _TargetCollector:
    """Walk the packages under the selected roots and work out the empty Collection each one is cleared to."""

    def __init__(
        self,
        catalog: CatalogConfig,
        staged: CatalogConfig,
        provenance: SourceProvenance,
        client: BaseClient,
        validator: DocumentValidator,
    ) -> None:
        """Keep the configured catalog, its staged copy, and what reads S3 inputs."""
        self.catalog = catalog
        self.staged = staged
        self.provenance = provenance
        self.client = client
        self.validator = validator
        self.area = OutputArea(catalog.output)
        self.targets: dict[Path, ClearTarget] = {}
        self.child_targets: list[tuple[Path, Path]] = []
        self.protected_sources: set[str] = set()

    def collect(self) -> list[ClearTarget]:
        """Return one target per Collection to clear, after checking they stay clear of PrebuiltCollection sources."""
        # Visit every package under the selected roots, then the ChildCollection packages each one declares.
        pending: list[tuple[Path, str | None, Path | None]] = [
            (root, group, None) for root, group in package_roots(self.staged)
        ]
        for root, group_name, parent_target in pending:
            if self._preserve_prebuilt(root, group_name):
                continue
            target, config = self._describe(root, group_name)
            existing = self.targets.get(target.relative_directory)
            if existing and (group_name is None or existing.document.to_dict() != target.document.to_dict()):
                raise ValueError(f"Multiple configured collections resolve to {target.relative_directory}")
            self.targets[target.relative_directory] = target
            if parent_target is not None:
                self.child_targets.append((parent_target, target.relative_directory))
            pending.extend((child, None, target.relative_directory) for child in child_packages(config, root))
        self._link_children()
        self._check_protected_sources()
        return list(self.targets.values())

    def _preserve_prebuilt(self, root: Path, group_name: str | None) -> bool:
        """Return whether a package imports a PrebuiltCollection, which is never cleared and whose sources stay protected."""
        prebuilt_rules = [
            rule
            for rule in CollectionConfig.read_rules(root / "collection.csv")
            if isinstance(rule.ruleset, PrebuiltCollection)
        ]
        if not prebuilt_rules:
            return False
        if group_name is not None:
            raise ValueError(f"Cannot clear a group containing PrebuiltCollection: {group_name}")
        for rule in prebuilt_rules:
            prebuilt = load_prebuilt_collection(rule, root, self.provenance, self.validator)
            if prebuilt is None:
                continue
            self.protected_sources.update(prebuilt.protected_hrefs())
            LOGGER.info("Preserving Pre-Built Collection: %s", prebuilt.source)
        return True

    def _describe(self, root: Path, group_name: str | None) -> tuple[ClearTarget, CollectionConfig]:
        """Name a package's Collection and output folder the way build does, and make its empty version 0.1."""
        metadata, skeleton_path = find_skeleton(
            self.staged,
            root,
            group_name,
            self.provenance.read_location(root / "collection.csv"),
            self.catalog.output,
            self.client,
        )
        config = CollectionConfig.from_directory(root, skeleton_metadata=metadata)
        names = naming.CollectionNaming(
            root, group_name, config.skeleton_metadata, skeleton_path, config.settings.get("out_prefix")
        )
        collection_id = names.id
        relative = names.output_path(self.catalog.output)
        relative_path = Path(*PurePosixPath(relative).parts)

        # The empty Collection keeps only the skeleton's child links.
        child_links = [
            Link.from_dict(link)
            for link in (metadata or {}).get("links", [])
            if isinstance(link, dict) and link.get("rel") == "child"
        ]
        document = create_collection(
            collection_id,
            config.description.text,
            layout.INITIAL_VERSION.as_str(),
            INITIAL_FILE,
            {},
            child_links,
            metadata,
            stac_version=self.catalog.out_stac_version,
        )
        document.extra_fields["Note"] = NOTE
        self.validator.collection(document.to_dict())
        return ClearTarget(relative_path, document, collection_id), config

    def _link_children(self) -> None:
        """Give each parent target a child link to every ChildCollection target it does not already link to."""
        for parent, child in self.child_targets:
            target = self.targets[parent]
            document = target.document
            child_href = posixpath.relpath((child / INITIAL_FILE).as_posix(), parent.as_posix())
            if not any(
                link.rel == "child"
                and not urlsplit(link.href).scheme
                and posixpath.normpath(
                    posixpath.join(parent.as_posix(), unquote(urlsplit(link.href).path.rsplit("/", 1)[0]))
                )
                == child.as_posix()
                for link in document.links
            ):
                document.links.append(Link("child", quote(child_href, safe="/-._~"), JSON_MEDIA_TYPE))

    def _check_protected_sources(self) -> None:
        """Refuse a target whose folder contains, or is inside, the folder of a PrebuiltCollection source."""
        for source in self.protected_sources:
            if any(self.area.overlaps_source_file(target, source) for target in self.targets):
                raise ValueError(f"Clear target overlaps a PrebuiltCollection source: {source}")


def find_targets(
    catalog: CatalogConfig, workspace: Path, client: BaseClient, validator: DocumentValidator | None = None
) -> list[ClearTarget]:
    """Resolve the Collections under the catalog's (already selected) roots without reading GIS data."""
    staged, source_hrefs, _ = stage_catalog(catalog, workspace, client, stage_output=False)
    provenance = SourceProvenance(source_hrefs, client)
    return _TargetCollector(catalog, staged, provenance, client, validator or DocumentValidator.raising()).collect()
