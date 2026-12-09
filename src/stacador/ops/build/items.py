"""Plan specialized item-producing rulesets."""

import logging
import re
from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import Annotated, Any

from pydantic import AfterValidator, Field

from stacador.constants import DEFAULT_ASSET_ROLE
from stacador.ops.build.geometry import GeometryRules
from stacador.ops.build.inventory import CollectionFiles
from stacador.ops.build.paths import asset_key as _asset_key
from stacador.ops.build.paths import local_asset_href as _local_asset_href
from stacador.ops.build.paths import rule_asset, rule_link
from stacador.ops.build.paths import vector_layer_source as _vector_layer_source
from stacador.ops.configs.collection import CollectionConfig
from stacador.ops.configs.rules import (
    CollectionRule,
    HECSTACRASItem,
    Item,
    ItemBlock,
    ItemsFromRecords,
    PathPattern,
    PrebuiltItem,
)
from stacador.ops.provenance import SourceProvenance
from stacador.stac.hecstac.builder import create_hec_ras_item
from stacador.stac.items import Item as StacItem
from stacador.stac.items import (
    create_asset,
    load_prebuilt_item,
)
from stacador.stac.templates import Template
from stacador.stac.validate import DocumentValidator
from stacador.utils.geometry import geometry_bounds
from stacador.utils.gis import read_vector_features
from stacador.utils.paths import has_control_character
from stacador.utils.s3 import open_source
from stacador.utils.schema import StrictModel, validated

LOGGER = logging.getLogger("stacador.build.plan")


def _role(rule: CollectionRule) -> str:
    return rule.role.value if rule.role else DEFAULT_ASSET_ROLE


def _check_record_key(record_key: str, seen: set[str], source_path: str) -> None:
    """Require a record key that is one safe path segment and unique within its source, then remember it."""
    if record_key in {".", ".."} or "/" in record_key or "\\" in record_key or has_control_character(record_key):
        raise ValueError(f"ItemsFromRecords key must be one path segment: {record_key!r}")
    if record_key in seen:
        raise ValueError(f"Duplicate ItemsFromRecords key {record_key!r} in {source_path}")
    seen.add(record_key)


class ItemPlanner:
    """Plan the Items of one collection from its item blocks, and record which input files they claim."""

    def __init__(
        self,
        config: CollectionConfig,
        collection_id: str,
        collection_files: CollectionFiles,
        geometry_rules: GeometryRules,
        provenance: SourceProvenance,
        validator: DocumentValidator,
    ) -> None:
        """Keep the collection's rules and inventory."""
        self.config = config
        self.collection_id = collection_id
        self.root = collection_files.root
        self.collection_files = collection_files
        self.geometry_rules = geometry_rules
        self.files = collection_files.files
        self.provenance = provenance
        self.validator = validator
        self.key_rules = asset_key_rules(config)
        self.items: list[StacItem] = []

    def plan(self) -> list[StacItem]:
        """Create each block's Items and attach its assets and links, claiming the files they use."""
        item_csv_roots = {
            rule.path.pattern.rstrip("/")
            for rule in self.config.rules
            if rule.from_item_file and isinstance(rule.ruleset, Item)
        }
        for block in self.config.item_blocks:
            matches = self.collection_files.match(block.item.path)
            if not block.item.from_item_file:
                matches = tuple(path for path in matches if path not in item_csv_roots)
            block_items = self._block_items(block, matches)
            if block_items is None:
                continue
            self.items.extend(block_items)
            self._attach_assets(block, block_items)
            self.collection_files.claim(path for path in matches if path in self.files)
            self._attach_links(block, block_items)
        return self.items

    def _block_items(self, block: ItemBlock, matches: Sequence[str]) -> list[StacItem] | None:
        """Create the Items one block's rule describes, or None to skip the block."""
        rule = block.item
        if isinstance(rule.ruleset, HECSTACRASItem):
            return self._hec_items(rule, matches)
        if isinstance(rule.ruleset, ItemsFromRecords):
            return self._record_items(rule, matches)
        if isinstance(rule.ruleset, PrebuiltItem):
            loaded = (
                load_prebuilt_item(
                    self.provenance.read_location(self.root / source_path),
                    source_path,
                    self.collection_id,
                    _role(rule),
                    client=self.provenance.client,
                    validator=self.validator,
                )
                for source_path in matches
            )
            return [item for item in loaded if item is not None]
        return [StacItem.for_source(self.collection_id, path, rule.description.text, _role(rule)) for path in matches]

    def _hec_items(self, rule: CollectionRule, matches: Sequence[str]) -> list[StacItem]:
        """Plan one HEC-RAS Item per matched directory and claim its files."""
        if not rule.path.pattern.endswith("/"):
            raise ValueError(f"HECSTACRASItem must target directories: {rule.path.pattern!r}")
        items = []
        for directory in matches:
            source_paths = tuple(path for path in self.files if path.startswith(directory.rstrip("/") + "/"))
            project_paths = [path for path in source_paths if self._is_hec_project(path, directory)]
            if len(project_paths) != 1:
                raise ValueError(
                    f"HECSTACRASItem directory {directory!r} must contain exactly one HEC-RAS project, "
                    f"found {len(project_paths)}"
                )
            items.append(
                create_hec_ras_item(
                    collection_id=self.collection_id,
                    collection_root=self.root,
                    directory=directory,
                    project_path=project_paths[0],
                    description=rule.description.text,
                    role=_role(rule),
                    source_paths=source_paths,
                    remote_sources=self.provenance.remote_sources,
                )
            )
            self.collection_files.claim(source_paths)
        return items

    def _is_hec_project(self, source_path: str, directory: str) -> bool:
        """Recognize a .prj file directly in the directory whose header names a current plan."""
        if source_path.rpartition("/")[0] != directory or not source_path.casefold().endswith(".prj"):
            return False
        project_file = self.root / source_path
        LOGGER.debug("Reading HEC-RAS project header: %s", project_file)
        with open_source(self.provenance.read_location(project_file), self.provenance.client) as stream:
            return any(re.search(rb"(?im)^\s*Current\s+Plan\s*=", line) for line in stream)

    def _record_items(self, rule: CollectionRule, matches: Sequence[str]) -> list[StacItem] | None:
        """Expand one vector file into an Item per record, or None when the file could not be inventoried."""
        pattern = rule.path.pattern
        if Template(pattern).fields:
            raise ValueError("ItemsFromRecords path must name a dataset directly")
        unreadable = self.collection_files.unreadable_under(pattern)
        if not matches and unreadable:
            self.collection_files.claim(unreadable)
            return None
        if len(matches) != 1 or pattern.endswith("/"):
            raise ValueError(f"ItemsFromRecords must target one vector file: {pattern!r}")
        source_path = matches[0]
        source_file, layer = _vector_layer_source(source_path)
        description_fields = [field for field in rule.description.fields if field not in {"name", "parent"}]
        if not description_fields:
            raise ValueError(f"ItemsFromRecords description must reference a record field: {pattern!r}")
        try:
            source = self.provenance.read_location(self.root / source_file)
            features = read_vector_features(source, layer=layer, client=self.provenance.client)
        except Exception as error:
            self.collection_files.record_unreadable(source_path, error, layer=layer is not None)
            features = ()
        items = []
        record_keys: set[str] = set()
        for feature in features:
            record_key = Template("{" + description_fields[0] + "}").format(feature["properties"], layer=layer)
            if record_key is None:
                continue
            _check_record_key(record_key, record_keys, source_path)
            items.append(self._record_item(rule, feature, f"{source_path}/{record_key}", source_file, layer))
        self.collection_files.claim([source_file])
        return items

    def _record_item(
        self, rule: CollectionRule, feature: dict[str, Any], item_path: str, source_file: str, layer: str | None
    ) -> StacItem:
        """Create the Item for one record, with its geometry and the vector file as its asset."""
        description = rule.description.format(feature["properties"], layer=layer) or ""
        item = StacItem.for_source(self.collection_id, item_path, description, _role(rule))
        geometry, geometry_bboxed, geometry_simplified = self.geometry_rules.apply_to_record(
            item_path, feature.get("geometry")
        )
        item.set_geometry(
            geometry,
            bboxed=geometry_bboxed,
            simplified=geometry_simplified,
            original_bounds=geometry_bounds(feature.get("geometry")) if geometry_simplified else None,
        )
        title = PurePosixPath(source_file).name
        asset = create_asset(
            href=_local_asset_href(self.root, source_file),
            path=source_file,
            title=title,
            role=_role(rule),
            description=title,
        )
        if layer is not None and PurePosixPath(source_file).suffix.casefold() == ".gpkg":
            asset.extra_fields["source:layer"] = layer
        item.assets[_asset_key(item.assets, source_file, item_path=item_path, rules=self.key_rules)] = asset
        return item

    def _attach_assets(self, block: ItemBlock, block_items: list[StacItem]) -> None:
        """Attach each ItemAsset file that follows the block's rule to the one Item that owns it."""
        for asset_rule in block.assets:
            if asset_rule.path.pattern.endswith("/"):
                raise ValueError(f"ItemAsset rule must target files: {asset_rule.path.pattern!r}")
            for source_path in self.collection_files.match(asset_rule.path):
                if source_path in self.collection_files.owned:
                    continue
                owners = [item for item in block_items if item.owns(source_path)]
                if not owners and len(block_items) == 1:
                    owners = block_items
                if len(owners) != 1:
                    raise ValueError(
                        f"ItemAsset {source_path!r} has ambiguous ownership for {block.item.path.pattern!r}"
                    )
                owner = owners[0]
                asset = rule_asset(self.root, source_path, asset_rule, owner.properties["source:role"])
                key = _asset_key(owner.assets, source_path, item_path=owner.source_path, rules=self.key_rules)
                owner.assets[key] = asset
                self.collection_files.claim([source_path])

    def _attach_links(self, block: ItemBlock, block_items: list[StacItem]) -> None:
        """Add each ItemLink that follows the block's rule to every Item the block created."""
        for link_rule in block.links:
            for item in block_items:
                item.links.append(rule_link(self.root, link_rule))


def _braces_only_as_parent(value: str) -> str:
    bare = value.replace("{parent}", "")
    if "{" in bare or "}" in bare:
        raise ValueError("may only use the {parent} placeholder")
    return value


def _not_a_folder(value: str) -> str:
    if value.endswith("/"):
        raise ValueError("must be a relative file or Item path pattern, not a folder")
    return value


class _AssetKeyRule(StrictModel):
    item_path: Annotated[str, AfterValidator(_not_a_folder)]
    remove_from_basename: Annotated[
        list[Annotated[str, Field(min_length=1), AfterValidator(_braces_only_as_parent)]], Field(min_length=1)
    ]


class _AssetKeyRules(StrictModel):
    asset_key_rules: list[_AssetKeyRule]


def asset_key_rules(config: CollectionConfig) -> Sequence[tuple[PathPattern, Sequence[str]]]:
    """Validate configured Item asset-key transformations."""
    parsed = validated(
        _AssetKeyRules,
        {"asset_key_rules": config.settings.get("asset_key_rules", [])},
        config.directory / "collection-config.yaml",
    )
    return tuple((PathPattern(rule.item_path), tuple(rule.remove_from_basename)) for rule in parsed.asset_key_rules)
