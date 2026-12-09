"""The rows of a collection CSV as values: path patterns, roles, rulesets, and the rules and item blocks built from them."""

import glob
import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from typing import ClassVar

from stacador.stac.templates import Template
from stacador.utils.paths import has_unsafe_segment


class Ruleset:
    """Base type for collection CSV handling rules.

    Attributes:
        makes_items: Rows create Items, and the asset and link rows after them attach to those Items.
        allows_bucket_root: A row's path may start with `/` to mean the bucket root.
        allowed_in_item_file: An item.csv file may contain rows of this ruleset.
        ends_item_block: Asset and link rows after this one no longer belong to an earlier item row.
    """

    makes_items: ClassVar[bool] = False
    allows_bucket_root: ClassVar[bool] = False
    allowed_in_item_file: ClassVar[bool] = False
    ends_item_block: ClassVar[bool] = False

    @classmethod
    def from_name(cls, name: str) -> "Ruleset":
        """Create the ruleset type registered for a CSV name."""
        ruleset_type = _RULESET_TYPES.get(name.casefold())
        if ruleset_type is None:
            raise ValueError(f"Unsupported ruleset {name!r}")
        return ruleset_type()


class Item(Ruleset):
    """Create a metadata item for each matched file or directory."""

    makes_items = True
    allowed_in_item_file = True


class ItemsFromRecords(Ruleset):
    """Create a metadata item for each record in a vector source."""

    makes_items = True


class PrebuiltItem(Ruleset):
    """Import an existing metadata item document."""

    makes_items = True


class PrebuiltCollection(Ruleset):
    """Start a Collection from an existing Collection document."""

    allows_bucket_root = True
    ends_item_block = True


class HECSTACRASItem(Ruleset):
    """Create a metadata item from a HEC-RAS project."""

    makes_items = True


class Asset(Ruleset):
    """Base type for rules that attach files as metadata assets."""


class ItemAsset(Asset):
    """Attach matched files to the current item."""

    allowed_in_item_file = True


class CollectionAsset(Asset):
    """Attach matched files to the collection."""


class CollectionLink(Ruleset):
    """Add a link to collection metadata."""

    allows_bucket_root = True


class ItemLink(Ruleset):
    """Add a link to items created by the current rule block."""

    allows_bucket_root = True
    allowed_in_item_file = True


class Exclude(Ruleset):
    """Exclude matching paths from collection processing."""


class ChildCollection(Ruleset):
    """Delegate a directory to a separately built child collection."""

    ends_item_block = True


_RULESET_TYPES: dict[str, type[Ruleset]] = {
    ruleset_type.__name__.casefold(): ruleset_type
    for ruleset_type in (
        Item,
        ItemsFromRecords,
        PrebuiltItem,
        PrebuiltCollection,
        HECSTACRASItem,
        ItemAsset,
        CollectionAsset,
        CollectionLink,
        ItemLink,
        Exclude,
        ChildCollection,
    )
}


@cache
def _glob_regex(pattern: str) -> re.Pattern[str]:
    """Compile a case-sensitive POSIX glob where `**` crosses folders and wildcards match dotfiles."""
    return re.compile(glob.translate(pattern, recursive=True, include_hidden=True, seps="/"))


@dataclass(frozen=True)
class PathPattern:
    """A case-sensitive package-relative POSIX path glob."""

    pattern: str

    def __post_init__(self) -> None:
        """Reject unsafe or malformed relative path patterns."""
        if not self.pattern or self.pattern.startswith("/") or "\\" in self.pattern or "\x00" in self.pattern:
            raise ValueError(f"Path pattern must be a safe relative POSIX path: {self.pattern!r}")
        normalized = self.pattern.rstrip("/")
        if normalized == ".":
            if self.pattern != ".":
                raise ValueError("Only the exact '.' pattern may refer to the current directory")
            return
        if has_unsafe_segment(normalized.split("/")):
            raise ValueError(f"Path pattern contains an unsafe segment: {self.pattern!r}")

    def matches(self, path: str, *, is_directory: bool = False) -> bool:
        """Return whether a relative path matches this pattern and entity kind."""
        if not path or path.startswith("/") or "\\" in path or "\x00" in path:
            raise ValueError(f"Path must be a safe relative POSIX path: {path!r}")
        if self.pattern == ".":
            return path.rstrip("/") == "." and is_directory
        if self.pattern.endswith("/") != is_directory:
            return False
        normalized_path = path.rstrip("/")
        if not normalized_path or has_unsafe_segment(normalized_path.split("/")):
            raise ValueError(f"Path contains an unsafe segment: {path!r}")
        candidate = f"{normalized_path}/" if is_directory else normalized_path
        return _glob_regex(self.pattern).fullmatch(candidate) is not None


@dataclass(frozen=True)
class Role:
    """An open-ended label describing an item or asset's purpose."""

    value: str

    def __post_init__(self) -> None:
        """Require roles to be strings without restricting their vocabulary."""
        if not isinstance(self.value, str):
            raise TypeError("Role value must be a string")


@dataclass(frozen=True)
class CollectionRule:
    """A parsed row from a collection CSV file."""

    path: PathPattern
    description: Template
    role: Role | None
    ruleset: Ruleset
    bucket_root: bool = False
    from_item_file: bool = False


@dataclass(frozen=True)
class ItemBlock:
    """An item-producing rule and the assets and links that follow it."""

    item: CollectionRule
    assets: Sequence[CollectionRule]
    links: Sequence[CollectionRule]
