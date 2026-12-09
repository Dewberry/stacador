"""The catalog.yaml configuration: input roots, groups, skeleton, output, validation settings, and promotion tiers."""

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Self
from urllib.parse import urlparse

import yaml
from botocore.client import BaseClient
from pydantic import AfterValidator, Field, model_validator

from stacador.constants import SUPPORTED_STAC_VERSIONS
from stacador.ops.datafiles.transforms import COPY_MODE, require_mode
from stacador.semver import SemVerSeries
from stacador.stac import layout
from stacador.stac.validate import StacValid
from stacador.utils.paths import Location, has_unsafe_segment
from stacador.utils.s3 import lazy_s3_client, read_bytes
from stacador.utils.schema import NonBlank, StrictModel, validated

LOGGER = logging.getLogger(__name__)


__all__ = [
    "CatalogConfig",
    "CatalogSkeleton",
    "CollectionGroup",
    "Location",
    "GitHubCatalogSkeletonSource",
    "PromotionTier",
]


@dataclass(frozen=True)
class CollectionGroup:
    """Combine two or more declared input roots into one output collection."""

    name: str
    roots: Sequence[Location]
    # The group's name (or output_prefix) as written in catalog.yaml.
    entry: str

    def __post_init__(self) -> None:
        """Require a safe group name and at least two unique collection roots."""
        if not self.name or PurePosixPath(self.name).is_absolute() or "\\" in self.name:
            raise ValueError(f"Collection group name must be a relative path: {self.name!r}")
        if has_unsafe_segment(self.name.split("/")):
            raise ValueError(f"Collection group name contains an unsafe segment: {self.name!r}")
        if len(self.roots) < 2 or len({root.value for root in self.roots}) != len(self.roots):
            raise ValueError("Collection groups require at least two unique roots")


@dataclass(frozen=True)
class GitHubCatalogSkeletonSource:
    """Reference catalog metadata in a GitHub repository."""

    repository: str
    branch: str
    subdirectory: str
    commit: str | None = None

    def __post_init__(self) -> None:
        """Validate repository, branch, subdirectory, and optional commit values."""
        if not self.repository.strip() or not self.branch.strip() or not self.subdirectory.strip():
            raise ValueError("GitHub skeleton requires repository, branch, and subdirectory")
        path = PurePosixPath(self.subdirectory)
        if path.is_absolute() or has_unsafe_segment(path.parts):
            raise ValueError("GitHub skeleton subdirectory must be a safe relative path")
        if self.commit is not None and not self.commit.strip():
            raise ValueError("GitHub catalog commit must be nonempty when provided")


@dataclass(frozen=True)
class CatalogSkeleton:
    """An explicit catalog structure and metadata source that may be used instead of using an implicit/dynamic structure.

    For projects that have a predefined catalog/collection structure which they wish to enforce and draw static strings from.
    """

    source: Location | GitHubCatalogSkeletonSource


@dataclass(frozen=True)
class PromotionTier:
    """One ordered promotion destination with a version series and data-file mode."""

    title: str
    out_root: Location
    semver_pattern: str
    mode: str = COPY_MODE

    def __post_init__(self) -> None:
        """Require a safe title, a `<major>.x` version pattern, and a registered mode."""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", self.title):
            raise ValueError(f"Promotion tier title must be a simple name: {self.title!r}")
        SemVerSeries.from_str(self.semver_pattern)
        require_mode(self.mode)

    @property
    def series(self) -> SemVerSeries:
        """Return the version series of this tier."""
        return SemVerSeries.from_str(self.semver_pattern)


class _Tier(StrictModel):
    title: NonBlank
    out_root: NonBlank
    semver_pattern: NonBlank
    mode: NonBlank = COPY_MODE


class _Group(StrictModel):
    name: NonBlank | None = None
    output_prefix: NonBlank | None = None
    roots: list[NonBlank]

    @model_validator(mode="after")
    def _one_name(self) -> Self:
        if (self.name is None) == (self.output_prefix is None):
            raise ValueError("needs exactly one of name or output_prefix")
        return self


class _GitHub(StrictModel):
    repository: str
    branch: str
    subdirectory: str
    commit: str | None = None


class _Skeleton(StrictModel):
    local: NonBlank | None = None
    s3: NonBlank | None = None
    github: _GitHub | None = None

    @model_validator(mode="after")
    def _one_source(self) -> Self:
        if sum(source is not None for source in (self.local, self.s3, self.github)) != 1:
            raise ValueError("must specify exactly one of local, s3, or github")
        return self


class _Descriptors(StrictModel):
    id: NonBlank
    title: NonBlank
    description: NonBlank


def _stac_version(value: str) -> str:
    if value not in SUPPORTED_STAC_VERSIONS:
        raise ValueError(f"must be one of {', '.join(SUPPORTED_STAC_VERSIONS)}")
    return value


def _root_file(value: str) -> str:
    path = PurePosixPath(value)
    if (
        not re.fullmatch(r"[^\\]+\.json", value)
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in value.split("/"))
        or layout.catalog_version(path.name) is not None
    ):
        raise ValueError("must be a relative .json path inside out_catalog_root that is not a versioned catalog name")
    return value


class _StacValid(StrictModel):
    """The `stac_valid` section: how strictly STAC documents are checked."""

    strict_schemas: bool = False
    strict_hrefs: bool = False
    valid_failfast: bool = False
    valid_warntoitem: bool = True
    fail_on_unreadable_gis: bool = False
    fail_on_untracked_asset: bool = False


class _Catalog(StrictModel):
    """The shape of catalog.yaml, before any path in it is resolved."""

    collection_solo_roots: list[NonBlank]
    out_catalog_root: NonBlank
    out_catalog_root_file: Annotated[str, AfterValidator(_root_file)]
    out_catalog_semver_pattern: Annotated[str, Field(pattern=r"^\d+\.x$")]
    out_stac_version: Annotated[str, AfterValidator(_stac_version)]
    collection_groups: list[_Group] = []
    skeleton: _Skeleton | None = None
    ffrd: bool = False
    stac_valid: _StacValid = _StacValid()
    promotion: list[_Tier] = []
    out_catalog_descriptors: _Descriptors | None = None
    lock_root: NonBlank | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if not self.collection_solo_roots and not self.collection_groups:
            raise ValueError("must define collection_solo_roots or collection_groups")
        if self.out_catalog_descriptors is not None and self.skeleton is not None:
            raise ValueError("out_catalog_descriptors cannot be used with skeleton")
        return self


@dataclass(frozen=True)
class CatalogConfig:
    """The validated contents of a catalog.yaml file.

    Load one with `CatalogConfig.from_file`, then pass it to the planning functions or read its roots,
    output location, and promotion tiers directly.

    Attributes:
        catalog_file: The catalog.yaml path or `s3://` URI it was loaded from.
        collection_solo_roots: Input roots that each become one Collection.
        output: Where the output catalog and Collections are written (`out_catalog_root`).
        collection_groups: Groups of roots that are combined into one Collection each.
        skeleton: Optional source of predefined Collection metadata.
        ffrd: Whether to generate FFRD metadata. Defaults to false.
        out_catalog_root_file: The stable root catalog's path inside `output`, such as `catalog.json`.
        out_stac_version: The STAC version build and clear write, and the minimum an ingested document may declare.
            One that declares none gets it only if it passes that version's schema check.
        out_catalog_semver_pattern: The `<major>.x` series of the versioned catalogs build writes, such as `0.x`.
        promotion_tiers: Ordered promotion destinations.
        out_catalog_descriptors: The output catalog's `id`, `title`, and `description`, if configured.
        stac_valid: How strictly STAC documents are checked (`stac_valid`).
        lock_root: Where the catalog-wide LOCK and BLOCKED files go, if not the default `<output>/metalog/`.
    """

    catalog_file: Path | str
    collection_solo_roots: Sequence[Location]
    output: Location
    collection_groups: Sequence[CollectionGroup]
    skeleton: CatalogSkeleton | None
    out_catalog_root_file: str
    out_catalog_semver_pattern: str
    out_stac_version: str
    promotion_tiers: Sequence[PromotionTier] = ()
    out_catalog_descriptors: Mapping[str, str] | None = None
    stac_valid: StacValid = StacValid()
    lock_root: Location | None = None
    ffrd: bool = False

    @property
    def metalog_url(self) -> str:
        """Return the folder where build and clear keep their run records."""
        return self.output.directory_url + "metalog/"

    @property
    def lock_root_url(self) -> str:
        """Return the folder that holds the one LOCK every build, clear, and promote run checks."""
        return self.lock_root.directory_url if self.lock_root is not None else self.metalog_url

    @property
    def out_catalog_series(self) -> SemVerSeries:
        """Return the version series of the versioned catalogs build writes."""
        return SemVerSeries.from_str(self.out_catalog_semver_pattern)

    @property
    def base_directory(self) -> Path:
        """Return the filesystem base for local references."""
        return self.catalog_file.parent if isinstance(self.catalog_file, Path) else Path.cwd()

    @property
    def collection_roots(self) -> Sequence[Location]:
        """Return solo roots and roots contributed by configured groups."""
        return (*self.collection_solo_roots, *(root for group in self.collection_groups for root in group.roots))

    @classmethod
    def from_file(cls, catalog_file: str | Path, client: BaseClient | None = None) -> Self:
        """Read a local or S3 catalog YAML file, validate it, and resolve its references.

        Relative local paths start at the file's folder. In an `s3://` catalog, a leading `/` in a configured
        path starts at the bucket root. Other relative paths start in the catalog object's prefix. A full `s3://`
        URI names another bucket or prefix explicitly.

        Args:
            catalog_file: Local path or `s3://` URI of catalog.yaml.
            client: A boto3 S3 client, used only for `s3://` files. Defaults to one created on demand.

        Returns:
            The validated configuration.

        Raises:
            FileNotFoundError: A local catalog file does not exist.
            ValueError: The S3 URI has no object key or ends in `/`, or the file is not a mapping, has missing or
                unexpected keys, or has an invalid value.
        """
        raw_path = str(catalog_file)
        if raw_path.startswith("s3://"):
            location = Location(raw_path, Path.cwd())
            if not location.key or location.key.endswith("/"):
                raise ValueError("S3 catalog configuration must identify an object")
            document = yaml.safe_load(read_bytes(client or lazy_s3_client(), location.bucket, location.key))
            resolved_file: Path | str = raw_path
        else:
            resolved_file = Path(catalog_file).expanduser().resolve(strict=True)
            document = yaml.safe_load(resolved_file.read_text(encoding="utf-8"))
        LOGGER.debug("Reading catalog configuration: %s", resolved_file)
        return cls.from_mapping(document, resolved_file)

    @classmethod
    def from_mapping(cls, document: object, catalog_file: Path | str) -> Self:
        """Validate an already parsed catalog.yaml mapping and resolve its references.

        Use this to build a configuration in code or from another source than a file.

        Args:
            document: The parsed YAML mapping.
            catalog_file: Where the mapping came from. A `Path` supplies the local base directory. An `s3://`
                string supplies the bucket and object prefix used for S3 reference resolution.

        Returns:
            The validated configuration.

        Raises:
            ValueError: The document is not a mapping, has missing or unexpected keys, or has an invalid value.
        """
        location = Location(catalog_file, Path.cwd()) if isinstance(catalog_file, str) else None
        base_directory = catalog_file.parent if isinstance(catalog_file, Path) else Path.cwd()

        def resolve_location(value: str) -> str:
            return resolve_s3_reference(value, location) if location is not None else value

        if not isinstance(document, dict):
            raise ValueError(f"Catalog must be a YAML mapping: {catalog_file}")
        parsed = validated(_Catalog, document, catalog_file)

        roots = tuple(
            Location(resolve_location(root), base_directory, entry=root) for root in parsed.collection_solo_roots
        )
        if len({root.value for root in roots}) != len(roots):
            raise ValueError("Catalog collection_solo_roots must be unique")
        output = Location(resolve_location(parsed.out_catalog_root), base_directory, entry=parsed.out_catalog_root)
        groups = cls._groups(parsed.collection_groups, roots, base_directory, output, resolve_location)
        skeleton = cls._skeleton(parsed.skeleton, base_directory, resolve_location)
        tiers = cls._tiers(parsed.promotion, base_directory, resolve_location)
        descriptors = parsed.out_catalog_descriptors
        return cls(
            catalog_file,
            roots,
            output,
            groups,
            skeleton,
            parsed.out_catalog_root_file,
            parsed.out_catalog_semver_pattern,
            parsed.out_stac_version,
            tiers,
            descriptors.model_dump() if descriptors is not None else None,
            StacValid(**parsed.stac_valid.model_dump()),
            Location(resolve_location(parsed.lock_root), base_directory, entry=parsed.lock_root)
            if parsed.lock_root is not None
            else None,
            ffrd=parsed.ffrd,
        )

    @staticmethod
    def _groups(
        entries: Sequence[_Group],
        collection_solo_roots: Sequence[Location],
        base_directory: Path,
        output: Location,
        resolve_location: Callable[[str], str],
    ) -> Sequence[CollectionGroup]:
        """Resolve groups written with `name` or with `output_prefix`, and reject roots repeated across groups."""
        assigned_roots = {root.value for root in collection_solo_roots}
        groups: list[CollectionGroup] = []
        for entry in entries:
            if entry.name is not None:
                name, written = entry.name, entry.name
            else:
                assert entry.output_prefix is not None
                name = _group_name_from_output_prefix(resolve_location(entry.output_prefix), output)
                written = entry.output_prefix
            resolved_roots = tuple(Location(resolve_location(root), base_directory, entry=root) for root in entry.roots)
            group = CollectionGroup(name.strip(), resolved_roots, entry=written)
            duplicate_roots = {root.value for root in group.roots} & assigned_roots
            if duplicate_roots:
                raise ValueError("Collection roots may only be declared once: " + ", ".join(sorted(duplicate_roots)))
            if group.name in {other.name for other in groups}:
                raise ValueError(f"Duplicate collection group name: {group.name}")
            assigned_roots.update(root.value for root in group.roots)
            groups.append(group)
        return tuple(groups)

    @staticmethod
    def _tiers(
        entries: Sequence[_Tier], base_directory: Path, resolve_location: Callable[[str], str]
    ) -> tuple[PromotionTier, ...]:
        """Resolve the promotion tiers in order and reject repeated titles."""
        tiers = tuple(
            PromotionTier(
                entry.title.strip(),
                Location(resolve_location(entry.out_root.strip()), base_directory),
                entry.semver_pattern.strip(),
                entry.mode.strip(),
            )
            for entry in entries
        )
        if len({tier.title for tier in tiers}) != len(tiers):
            raise ValueError("Promotion tier titles must be unique")
        return tiers

    @staticmethod
    def _skeleton(
        value: _Skeleton | None, base_directory: Path, resolve_location: Callable[[str], str]
    ) -> CatalogSkeleton | None:
        """Resolve an optional local, S3, or GitHub catalog skeleton source."""
        if value is None:
            return None
        if value.local is not None:
            if urlparse(value.local).scheme and not PureWindowsPath(value.local).drive:
                raise ValueError("Local skeleton source must be a filesystem path")
            return CatalogSkeleton(Location(value.local, base_directory))
        if value.s3 is not None:
            source = Location(resolve_location(value.s3), base_directory)
            if not source.is_s3:
                raise ValueError("S3 skeleton source must use an s3:// URI")
            return CatalogSkeleton(source)
        assert value.github is not None
        return CatalogSkeleton(GitHubCatalogSkeletonSource(**value.github.model_dump()))


def resolve_s3_reference(value: str, catalog: Location) -> str:
    """Resolve a bucket-root or catalog-relative S3 path without escaping the bucket."""
    parsed = urlparse(value)
    if parsed.scheme:
        Location(value, catalog.base_directory)
        return value
    if "\\" in value or parsed.query or parsed.fragment:
        raise ValueError(f"Invalid S3 catalog path: {value!r}")
    parts = [] if value.startswith("/") else list(PurePosixPath(catalog.key).parent.parts)
    if parts == ["."]:
        parts = []
    for part in value.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                raise ValueError(f"S3 catalog path escapes bucket root: {value!r}")
            parts.pop()
        else:
            parts.append(part)
    return f"s3://{catalog.bucket}/{'/'.join(parts)}"


def _group_name_from_output_prefix(output_prefix: str, output: Location) -> str:
    """Convert a group's output_prefix to its name, the path relative to the catalog output."""
    if not output_prefix.strip("/"):
        raise ValueError("Collection group output_prefix must be a nonempty path")
    parsed = urlparse(output_prefix)
    if output.is_s3 and parsed.scheme:
        if parsed.scheme != "s3" or parsed.netloc != output.bucket:
            raise ValueError("Collection group output_prefix must be under catalog output")
        target = PurePosixPath(parsed.path.strip("/"))
    else:
        target = PurePosixPath(output_prefix.strip("/"))
    output_root = PurePosixPath(output.key if output.is_s3 else output.value.strip("/"))
    try:
        name = target.relative_to(output_root).as_posix()
    except ValueError as error:
        raise ValueError("Collection group output_prefix must be under catalog output") from error
    if not name or any(part in {"", ".", ".."} for part in name.split("/")):
        raise ValueError("Collection group output_prefix must identify a child collection")
    return name
