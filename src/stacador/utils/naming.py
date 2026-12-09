"""Name a configured Collection: its published ID and its directory beneath the catalog output."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from stacador.semver import SemVer
from stacador.utils.paths import Location, has_unsafe_segment


def is_version_folder(name: str) -> bool:
    """Recognize a version folder such as `v1` or `v0.3`. A bare number such as `2026` is a real folder."""
    return name.startswith("v") and SemVer.from_str(name[1:], no_semver_ok=True).has_semver


def root_collection_id(collection_root: Path) -> str:
    """Derive a collection ID from a package path, removing a final version folder."""
    if is_version_folder(collection_root.name):
        return collection_root.parent.name
    return collection_root.name


def collection_id(skeleton: Mapping[str, Any] | None, group_name: str | None, collection_root: Path) -> str:
    """Use the skeleton ID, else the group name, else the package folder name."""
    skeleton_id = (skeleton or {}).get("id")
    if isinstance(skeleton_id, str) and skeleton_id.strip():
        return skeleton_id
    if group_name is not None:
        return group_name.replace("/", "_")
    return root_collection_id(collection_root)


def output_path(
    out_prefix: object,
    output: Location,
    *,
    group_name: str | None,
    skeleton_path: str | None,
    collection_root: Path,
) -> str:
    """Return the Collection directory relative to the catalog output: out_prefix, group, skeleton path, or folder."""
    if out_prefix is None:
        relative = group_name or skeleton_path or root_collection_id(collection_root)
    elif isinstance(out_prefix, str):
        relative = relative_output_prefix(out_prefix, output)
    else:
        raise ValueError("Collection out_prefix must be a string")
    path = PurePosixPath(relative)
    if path.is_absolute() or "\\" in relative or ".." in path.parts:
        raise ValueError(f"Unsafe Collection output path: {relative!r}")
    return relative


@dataclass(frozen=True)
class CollectionNaming:
    """Everything that decides a Collection's ID and output folder, so build and clear always agree on both.

    Attributes:
        root: The local folder holding its collection.csv.
        group_name: The `collection_groups` name when the root belongs to a group.
        skeleton_metadata: The skeleton Collection document, or None without a skeleton.
        skeleton_path: The Collection's folder in the skeleton, or None.
        out_prefix: The `out_prefix` setting from collection-config.yaml, or None.
    """

    root: Path
    group_name: str | None
    skeleton_metadata: Mapping[str, Any] | None
    skeleton_path: str | None
    out_prefix: object

    @property
    def id(self) -> str:
        """Return the Collection ID.

        Returns:
            The skeleton ID, group name, or folder-derived ID selected for the Collection.
        """
        return collection_id(self.skeleton_metadata, self.group_name, self.root)

    def output_path(self, output: Location) -> str:
        """Return the Collection directory relative to the catalog output."""
        return output_path(
            self.out_prefix,
            output,
            group_name=self.group_name,
            skeleton_path=self.skeleton_path,
            collection_root=self.root,
        )


def _local_output_prefix(value: str, output: Location) -> str:
    """Return a local output prefix, absolute or relative to the output root, as a path below that root."""
    configured = Path(value).expanduser()
    root = output.local_path.resolve()
    target = (configured if configured.is_absolute() else root / configured).resolve()
    try:
        return target.relative_to(root).as_posix()
    except ValueError as error:
        raise ValueError("Collection out_prefix must stay beneath catalog output") from error


def relative_output_prefix(value: str, output: Location) -> str:
    """Normalize a bucket-root output prefix to a safe output-relative path."""
    if not value.strip():
        raise ValueError("Collection out_prefix must be a nonempty safe path")
    if not output.is_s3:
        return _local_output_prefix(value, output)
    parsed = urlsplit(value)
    if parsed.scheme:
        if parsed.scheme != "s3" or parsed.netloc != output.bucket or parsed.query or parsed.fragment:
            raise ValueError("Collection out_prefix must stay beneath catalog output")
        raw_path = parsed.path.lstrip("/")
        absolute = True
    else:
        raw_path = value.strip("/")
        absolute = value.startswith("/")
    if not raw_path or "\\" in raw_path or has_unsafe_segment(raw_path.split("/")):
        raise ValueError("Collection out_prefix must be a nonempty safe path")
    root = output.key.rstrip("/")
    if not root:
        return raw_path
    if raw_path == root:
        return "."
    if raw_path.startswith(root + "/"):
        return raw_path[len(root) + 1 :]
    if absolute:
        raise ValueError("Collection out_prefix must stay beneath catalog output")
    return raw_path
