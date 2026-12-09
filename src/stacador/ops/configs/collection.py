"""Collection-level configuration and path matching concepts."""

import csv
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Self

import yaml

from stacador.constants import (
    COLLECTION_CONFIG_FILENAME,
    COLLECTION_CSV_COLUMNS,
    COLLECTION_CSV_FILENAME,
)
from stacador.ops.configs.catalog import CatalogConfig
from stacador.ops.configs.rules import (
    ChildCollection,
    CollectionAsset,
    CollectionLink,
    CollectionRule,
    Exclude,
    Item,
    ItemAsset,
    ItemBlock,
    ItemLink,
    ItemsFromRecords,
    PathPattern,
    Role,
    Ruleset,
)
from stacador.stac.templates import Template
from stacador.utils.schema import NonBlank, StrictModel, validated

LOGGER = logging.getLogger(__name__)

__all__ = ["CollectionConfig", "child_packages", "package_roots"]


class _ConfigFile(StrictModel):
    """The keys collection-config.yaml may hold. Their owners check the rest when they read them."""

    description: NonBlank | None = None
    out_prefix: Any = None
    item_geometry: Any = None
    collection_overrides: Any = None
    asset_key_rules: Any = None


class _Decision(StrictModel):
    decision_status: NonBlank


class _Overrides(StrictModel):
    collection_overrides: _Decision | dict[str, _Decision] = {}


def _read_settings(config_path: Path) -> tuple[dict[str, object], _ConfigFile]:
    """Read the optional collection-config.yaml: its keys as written, and the ones this module checks."""
    if not config_path.is_file():
        return {}, _ConfigFile()
    LOGGER.debug("Reading collection configuration: %s", config_path)
    loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if loaded is not None and not isinstance(loaded, dict):
        raise ValueError(f"Collection config must be a YAML mapping: {config_path}")
    settings = loaded or {}
    return settings, validated(_ConfigFile, settings, config_path)


def _resolve_description(
    skeleton_metadata: Mapping[str, object] | None, local_description: str | None, fallback: str | None
) -> str:
    """Pick the description from the skeleton, else collection-config.yaml, else the fallback, and reject a conflict."""
    skeleton_description = skeleton_metadata.get("description") if skeleton_metadata is not None else None
    if skeleton_description is not None and (
        not isinstance(skeleton_description, str) or not skeleton_description.strip()
    ):
        raise ValueError("Skeleton description must be a nonempty string")
    if skeleton_description is not None and local_description is not None and local_description != skeleton_description:
        raise ValueError("Collection description conflicts with the explicit skeleton")
    description = skeleton_description or local_description or fallback
    if description is None:
        raise ValueError("An implicit collection requires a nonempty description in collection-config.yaml")
    return str(description)


@dataclass(frozen=True)
class CollectionConfig:
    """One Collection's parsed collection.csv rules, description, and collection-config.yaml settings.

    Load one with `CollectionConfig.from_directory`.

    Attributes:
        directory: The folder holding collection.csv.
        description: The Collection description.
        rules: Every row of collection.csv, followed by the rows of any item.csv files below it.
        settings: The collection-config.yaml keys other than `description`, such as `item_geometry`.
        skeleton_metadata: Predefined metadata from the catalog skeleton, if any.
    """

    directory: Path
    description: Template
    rules: Sequence[CollectionRule]
    settings: Mapping[str, object]
    skeleton_metadata: Mapping[str, object] = field(default_factory=dict)

    @property
    def item_blocks(self) -> Sequence[ItemBlock]:
        """Group item-producing rows with the asset and link rows immediately following them.

        Returns:
            An immutable tuple of blocks, each containing one item rule and tuple-backed assets and links. The tuple
            is empty when the Collection has no item-producing rules.
        """
        blocks: list[tuple[CollectionRule, list[CollectionRule], list[CollectionRule]]] = []
        for rule in self.rules:
            if rule.ruleset.makes_items:
                blocks.append((rule, [], []))
            elif isinstance(rule.ruleset, ItemAsset):
                blocks[-1][1].append(rule)
            elif isinstance(rule.ruleset, ItemLink):
                blocks[-1][2].append(rule)
        return tuple(
            ItemBlock(
                item=item,
                assets=tuple(assets),
                links=tuple(links),
            )
            for item, assets, links in blocks
        )

    def _rules_for(self, ruleset_type: type[Ruleset]) -> Sequence[CollectionRule]:
        """Select collection rows whose ruleset matches the requested type."""
        return tuple(rule for rule in self.rules if isinstance(rule.ruleset, ruleset_type))

    @property
    def collection_assets(self) -> Sequence[CollectionRule]:
        """Return rules that attach files to the collection itself."""
        return self._rules_for(CollectionAsset)

    @property
    def collection_links(self) -> Sequence[CollectionRule]:
        """Return rules that add links to collection metadata."""
        return self._rules_for(CollectionLink)

    @property
    def exclusions(self) -> Sequence[CollectionRule]:
        """Return path exclusion rules declared in collection.csv."""
        return self._rules_for(Exclude)

    @property
    def child_collections(self) -> Sequence[CollectionRule]:
        """Return rows that delegate work to child collections."""
        return self._rules_for(ChildCollection)

    def decision_status(self, collection_id: str) -> str | None:
        """Read the configured decision-status override for one Collection.

        Args:
            collection_id: The Collection ID that a keyed override must match.

        Returns:
            The trimmed status, or `None` when no override is configured. A direct `decision_status` mapping applies
            to every Collection. A keyed mapping applies only when its sole key is `collection_id`.

        Raises:
            ValueError: `collection_overrides` is invalid or a keyed mapping names another Collection.
        """
        overrides = validated(
            _Overrides,
            {"collection_overrides": self.settings.get("collection_overrides", {})},
            "collection-config.yaml",
        ).collection_overrides
        if isinstance(overrides, _Decision):
            return overrides.decision_status.strip()
        if not overrides:
            return None
        if set(overrides) != {collection_id}:
            raise ValueError("collection_overrides must specify decision_status for this collection")
        return overrides[collection_id].decision_status.strip()

    @classmethod
    def from_directory(
        cls,
        directory: Path,
        *,
        skeleton_metadata: Mapping[str, object] | None = None,
        fallback_description: str | None = None,
    ) -> Self:
        """Load collection.csv, any item.csv files below it, and the optional collection-config.yaml.

        The description comes from the skeleton, else collection-config.yaml, else the fallback. When both a
        skeleton and YAML description are present, they must be exactly equal.

        Args:
            directory: The folder holding collection.csv.
            skeleton_metadata: Predefined metadata from the skeleton. Its description must not conflict with the YAML one.
            fallback_description: Used only when neither of the above supplies a description.

        Returns:
            The loaded configuration.

        Raises:
            FileNotFoundError: `directory` has no collection.csv.
            ValueError: A CSV row or YAML key is invalid, or no description is available.
        """
        directory = Path(directory)
        csv_path = directory / COLLECTION_CSV_FILENAME
        if not csv_path.is_file():
            raise FileNotFoundError(f"Collection CSV does not exist: {csv_path}")
        settings, checked = _read_settings(directory / COLLECTION_CONFIG_FILENAME)
        description = _resolve_description(skeleton_metadata, checked.description, fallback_description)
        settings.pop("description", None)
        return cls(
            directory=directory,
            description=Template(description),
            rules=[*cls.read_rules(csv_path), *cls._read_item_rules(directory)],
            settings=settings,
            skeleton_metadata=skeleton_metadata or {},
        )

    @classmethod
    def _read_item_rules(cls, directory: Path) -> list[CollectionRule]:
        """Read every item.csv below a collection, scoping each row's path to the folder that holds it."""
        rules = []
        for item_csv_path in sorted(directory.rglob("item.csv")):
            if item_csv_path.is_symlink():
                raise ValueError(f"Item CSV cannot be a symlink: {item_csv_path}")
            item_root = item_csv_path.parent.relative_to(directory).as_posix()
            for rule in cls.read_rules(item_csv_path, item_file=True):
                if isinstance(rule.ruleset, Item):
                    scoped_path = f"{item_root}/"
                elif rule.bucket_root:
                    scoped_path = rule.path.pattern
                else:
                    scoped_path = f"{item_root}/{rule.path.pattern}"
                rules.append(
                    CollectionRule(
                        path=PathPattern(scoped_path),
                        description=rule.description,
                        role=rule.role,
                        ruleset=rule.ruleset,
                        bucket_root=rule.bucket_root,
                        from_item_file=True,
                    )
                )
        return rules

    @classmethod
    def read_rules(
        cls,
        csv_path: Path,
        *,
        item_file: bool = False,
    ) -> Sequence[CollectionRule]:
        """Read and validate one `collection.csv` or `item.csv`.

        Args:
            csv_path: CSV file whose header must be `path,description,role,ruleset` exactly.
            item_file: Apply the smaller set of rules allowed inside an item.csv and scope rows to its folder.

        Returns:
            A tuple of parsed rules. Rows with no values in any column are ignored.

        Raises:
            FileNotFoundError: The CSV file does not exist.
            ValueError: The header, row shape, path, ruleset, rule order, or item-file restrictions are invalid.
        """
        LOGGER.debug("Reading collection rules: %s", csv_path)
        with csv_path.open(encoding="utf-8-sig", newline="") as collection_file:
            reader = csv.DictReader(collection_file)
            expected_columns = COLLECTION_CSV_COLUMNS
            if tuple(reader.fieldnames or ()) != expected_columns:
                raise ValueError(f"{csv_path} header must be exactly {','.join(expected_columns)}")
            rules = []
            for row_number, row in enumerate(reader, start=2):
                if None in row or any(value is None for value in row.values()):
                    raise ValueError(f"Malformed CSV row {row_number} in {csv_path}")
                values = {key: (value or "").strip() for key, value in row.items()}
                if not any(values.values()):
                    continue
                rules.append(cls._rule_from_values(values, item_file))
        if item_file:
            cls._validate_item_file_rules(rules, csv_path)
        cls._validate_rule_order(rules, csv_path)
        return tuple(rules)

    @staticmethod
    def _rule_from_values(values: Mapping[str, str], item_file: bool) -> CollectionRule:
        """Build the rule one CSV row describes."""
        ruleset = Ruleset.from_name(values["ruleset"])
        raw_path = values["path"]
        bucket_root = raw_path.startswith("/")
        if bucket_root and not ruleset.allows_bucket_root:
            raise ValueError("Bucket-root paths are only supported for link and PrebuiltCollection rules")
        return CollectionRule(
            path=PathPattern(raw_path[1:] if bucket_root else raw_path),
            description=Template(values["description"]),
            role=Role(values["role"]) if values["role"] else None,
            ruleset=ruleset,
            bucket_root=bucket_root,
            from_item_file=item_file,
        )

    @staticmethod
    def _validate_item_file_rules(rules: list[CollectionRule], csv_path: Path) -> None:
        """Require an item.csv to hold one Item row for `.` and only rules an Item file may use."""
        item_rules = [rule for rule in rules if isinstance(rule.ruleset, Item)]
        if len(item_rules) != 1 or item_rules[0].path.pattern != ".":
            raise ValueError(f"{csv_path} must contain exactly one Item row with path '.'")
        if any(not rule.ruleset.allowed_in_item_file for rule in rules):
            raise ValueError(f"{csv_path} supports only Item, ItemAsset, and ItemLink rules")

    @staticmethod
    def _validate_rule_order(rules: list[CollectionRule], csv_path: Path) -> None:
        """Ensure item assets and links follow a compatible item rule."""
        current_item: Ruleset | None = None
        for rule in rules:
            if rule.ruleset.makes_items:
                current_item = rule.ruleset
            elif isinstance(rule.ruleset, ItemAsset):
                if current_item is None:
                    raise ValueError(f"ItemAsset before an item rule in {csv_path}")
                if isinstance(current_item, ItemsFromRecords):
                    raise ValueError(f"ItemsFromRecords supplies its own dataset asset in {csv_path}")
            elif isinstance(rule.ruleset, ItemLink) and current_item is None:
                raise ValueError(f"ItemLink before an item rule in {csv_path}")
            elif rule.ruleset.ends_item_block:
                current_item = None


def package_roots(catalog: CatalogConfig) -> list[tuple[Path, str | None]]:
    """Return every local collection root, each with its group name (None for solo roots). Each holds a collection.csv."""
    group_names = {root.value: group.name for group in catalog.collection_groups for root in group.roots}
    packages = []
    for location in catalog.collection_roots:
        if location.is_s3:
            raise NotImplementedError("S3 collection planning is not implemented yet")
        root = location.local_path
        if not root.is_dir():
            raise FileNotFoundError(f"Catalog input root is not a directory: {root}")
        if not (root / COLLECTION_CSV_FILENAME).is_file():
            raise ValueError(f"No collection.csv found in catalog collection root: {root}")
        packages.append((root, group_names.get(location.value)))
    return packages


def child_packages(config: CollectionConfig, root: Path) -> list[Path]:
    """Return nested package directories matched by ChildCollection rules, in rule order. Each rule must match."""
    # Every candidate is a strict descendant of root, so ChildCollection nesting cannot cycle.
    candidates = [path.parent for path in sorted(root.rglob("collection.csv")) if path.parent != root]
    assert all(root in path.parents for path in candidates)
    children = []
    for rule in config.child_collections:
        matched = [
            child
            for child in candidates
            if rule.path.matches((child / "collection.csv").relative_to(root).as_posix())
            or rule.path.matches(child.relative_to(root).as_posix() + "/", is_directory=True)
        ]
        if not matched:
            raise ValueError(f"ChildCollection path matched no collection.csv: {rule.path.pattern!r} in {root}")
        children.extend(matched)
    return children
