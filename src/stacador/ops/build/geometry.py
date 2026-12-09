"""Parse, validate, and apply a collection's item_geometry rules."""

import csv
import io
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal, Self

from botocore.client import BaseClient
from pydantic import BeforeValidator, Discriminator, Tag, model_validator
from pyproj import Transformer
from shapely import get_parts, make_valid, union_all
from shapely.geometry import GeometryCollection, MultiLineString, Point, shape
from shapely.geometry.base import BaseGeometry

from stacador.constants import DEFAULT_ITEM_GEOMETRY_MODE, PARQUET_SUFFIXES, WGS84_CRS
from stacador.ops.build.inventory import CollectionFiles
from stacador.ops.build.paths import vector_layer_source as _vector_layer_source
from stacador.ops.configs.collection import CollectionConfig
from stacador.ops.configs.rules import PathPattern
from stacador.ops.provenance import SourceProvenance
from stacador.stac.items import Item
from stacador.stac.templates import Template
from stacador.utils.geometry import (
    Simplification,
    centroid_geometry,
    geometry_bounds,
    geometry_from_bounds,
    simplify_geometry,
)
from stacador.utils.gis import (
    GeometryFilterError,
    raster_bounds_geometry,
    read_vector_features,
    vector_bounds_geometries,
)
from stacador.utils.s3 import open_source
from stacador.utils.schema import NonBlank, StrictModel, validated

LOGGER = logging.getLogger("stacador.build.plan")


def _pattern(value: object) -> object:
    return PathPattern(value) if isinstance(value, str) else value


Pattern = Annotated[PathPattern, BeforeValidator(_pattern)]


class SourceGeometryRule(StrictModel):
    """An `item_geometry` rule that reads geometry from a source file and gives it to the Items `item_path` names.

    Attributes:
        source: Pattern naming the geometry files, a `.gdb` folder, or a CSV of coordinates.
        item_path: Template for the Item each source feature belongs to.
        mode: `features` (the source's own shapes), `bbox` (one box around everything), or `bbox_each_feature`.
        simplification: Vertex and byte limits to simplify under, or None.
        layer: The layer to read, or None for the source's own or default layer.
        where: SQL filter on source features, or None.
        x_col: With `y_col` and `crs`, the CSV columns and CRS that points are built from.
        repair_invalid: Repair invalid geometries instead of failing the build.
        no_warn_no_matching_item: Skip the warning when a feature names an Item that does not exist.
    """

    source: Pattern
    item_path: str
    mode: Literal["features", "bbox", "bbox_each_feature"] = "features"
    simplification: Simplification | None = None
    layer: str | None = None
    where: NonBlank | None = None
    x_col: NonBlank | None = None
    y_col: NonBlank | None = None
    crs: NonBlank | None = None
    repair_invalid: bool = False
    no_warn_no_matching_item: bool = False

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.mode != "features" and self.simplification is not None:
            raise ValueError(f"{self.mode} mode cannot use simplification")
        if len({self.x_col is None, self.y_col is None, self.crs is None}) != 1:
            raise ValueError("CSV geometry requires x_col, y_col, and crs")
        return self

    @property
    def coordinates(self) -> tuple[str, str, str] | None:
        """Return the CSV columns and CRS that points are built from, or None."""
        if self.x_col is None or self.y_col is None or self.crs is None:
            return None
        return self.x_col, self.y_col, self.crs

    def read_features(
        self,
        source_file: Path,
        source_path: str,
        layer: str | None,
        remote_source: str | Path | None = None,
        client: BaseClient | None = None,
    ) -> Sequence[dict[str, Any]]:
        """Read source vector features, a raster's bounds, or points built from the configured CSV columns."""
        if source_file.suffix.casefold() in {".asc", ".tif", ".tiff"}:
            return (
                {
                    "type": "Feature",
                    "properties": {"_raster_bbox": True},
                    "geometry": raster_bounds_geometry(remote_source or source_file),
                },
            )
        coordinates = self.coordinates
        if coordinates is None:
            vector_source = remote_source or source_file
            if self.mode == "bbox" and self.where is None and source_file.suffix.casefold() not in PARQUET_SUFFIXES:
                return tuple(
                    {"type": "Feature", "properties": {}, "geometry": geometry}
                    for geometry in vector_bounds_geometries(vector_source, layer=layer)
                )
            return read_vector_features(
                vector_source, layer=layer, where=self.where, shapely_geometry=True, client=client
            )
        if source_file.suffix.casefold() != ".csv":
            raise ValueError(f"Coordinate-column geometry source must be CSV: {source_path}")
        return self._read_points(coordinates, source_file, source_path, remote_source, client)

    @staticmethod
    def _read_points(
        coordinates: tuple[str, str, str],
        source_file: Path,
        source_path: str,
        remote_source: str | Path | None,
        client: BaseClient | None,
    ) -> Sequence[dict[str, Any]]:
        """Build a WGS84 point for each row of a CSV from its configured x and y columns and CRS."""
        x_column, y_column, crs = coordinates
        LOGGER.debug("Reading coordinate geometry CSV: %s", source_file)
        source_stream = io.TextIOWrapper(
            open_source(remote_source or source_file, client), encoding="utf-8-sig", newline=""
        )
        with source_stream as source:
            reader = csv.DictReader(source)
            if x_column not in (reader.fieldnames or []) or y_column not in (reader.fieldnames or []):
                raise ValueError(f"Geometry CSV {source_path} is missing {x_column!r} or {y_column!r}")
            transformer = Transformer.from_crs(crs, WGS84_CRS, always_xy=True)
            features = []
            for row in reader:
                try:
                    x_value, y_value = float(row[x_column]), float(row[y_column])
                except (TypeError, ValueError) as error:
                    raise ValueError(f"Invalid coordinate values in {source_path}") from error
                longitude, latitude = transformer.transform(x_value, y_value)
                features.append(
                    {"type": "Feature", "properties": row, "geometry": Point(longitude, latitude).__geo_interface__}
                )
        return tuple(features)


class RecordGeometryRule(StrictModel):
    """An `item_geometry` rule that changes the geometry of the `ItemsFromRecords` Items its `item_path` matches.

    Attributes:
        item_path: Pattern for the record Items it applies to.
        mode: `features` (keep the record's shape), `bbox`, `centroid`, or `ignore` (no geometry).
        simplification: Vertex and byte limits to simplify under, or None. Only valid with `features` and `centroid`.
    """

    item_path: Pattern
    mode: Literal["features", "bbox", "centroid", "ignore"] = DEFAULT_ITEM_GEOMETRY_MODE
    simplification: Simplification | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.simplification is not None and self.mode in {"bbox", "ignore"}:
            raise ValueError(f"{self.mode} mode cannot use simplification")
        return self

    def apply(self, geometry: dict[str, Any] | None, item_path: str) -> tuple[dict[str, Any] | None, bool, bool]:
        """Return the Item's geometry, whether it was reduced to a box, and whether it was simplified."""
        if self.mode == DEFAULT_ITEM_GEOMETRY_MODE:
            if self.simplification is None:
                return geometry, False, False
            geometry, simplified = simplify_geometry(geometry, self.simplification, item_path=item_path)
            return geometry, False, simplified
        if self.mode == "bbox":
            bounds = geometry_bounds(geometry)
            return (None, True, False) if bounds is None else (geometry_from_bounds(bounds), True, False)
        if self.mode == "centroid":
            return centroid_geometry(geometry), False, False
        return None, False, False


def _rule_kind(value: object) -> str:
    return "source" if isinstance(value, Mapping) and "source" in value else "record"


class _Rules(StrictModel):
    item_geometry: list[
        Annotated[
            Annotated[SourceGeometryRule, Tag("source")] | Annotated[RecordGeometryRule, Tag("record")],
            Discriminator(_rule_kind),
        ]
    ]


@dataclass(frozen=True)
class GeometryRules:
    """A collection's `item_geometry` rules, parsed and validated once.

    Build one with `GeometryRules.from_config`. A malformed rule fails there, before any Item is planned.

    Attributes:
        source: Rules that read geometry from files.
        records: Rules that change the geometry of `ItemsFromRecords` Items.
    """

    source: Sequence[SourceGeometryRule] = ()
    records: Sequence[RecordGeometryRule] = ()

    @classmethod
    def from_config(cls, config: CollectionConfig) -> Self:
        """Validate the `item_geometry` list of a collection-config.yaml and split it into source and record rules."""
        parsed = validated(
            _Rules,
            {"item_geometry": config.settings.get("item_geometry", [])},
            config.directory / "collection-config.yaml",
        )
        return cls(
            tuple(rule for rule in parsed.item_geometry if isinstance(rule, SourceGeometryRule)),
            tuple(rule for rule in parsed.item_geometry if isinstance(rule, RecordGeometryRule)),
        )

    def apply_to_record(
        self, item_path: str, geometry: dict[str, Any] | None
    ) -> tuple[dict[str, Any] | None, bool, bool]:
        """Apply the one record rule that matches an Item, if any.

        Args:
            item_path: The record Item's path, such as `buildings.geojson/1234`.
            geometry: The record's own geometry.

        Returns:
            The geometry to use, whether it was reduced to a box, and whether it was simplified.

        Raises:
            ValueError: More than one rule matches the Item.
        """
        matched = [rule for rule in self.records if rule.item_path.matches(item_path)]
        if len(matched) > 1:
            raise ValueError(f"Conflicting item_geometry rules match {item_path!r}")
        if not matched:
            return geometry, False, False
        return matched[0].apply(geometry, item_path)


class _SourceGeometryApplier:
    """Read each source rule's features, then give every Item the geometry its features add up to."""

    def __init__(
        self,
        rules: Sequence[SourceGeometryRule],
        collection_root: Path,
        collection_files: CollectionFiles,
        items: list[Item],
        provenance: SourceProvenance,
    ) -> None:
        """Index the Items by source path and start with nothing collected."""
        self.rules = rules
        self.root = collection_root
        self.collection_files = collection_files
        self.provenance = provenance
        self.items_by_path = {item.source_path: item for item in items}
        self.warnings: list[dict[str, str]] = []
        self.repaired_count = 0
        self.geometries_by_item: dict[str, list[Any]] = {}
        self.settings_by_item: dict[str, tuple[str, Any]] = {}
        self.raster_bbox_items: set[str] = set()

    def apply(self) -> tuple[list[dict[str, str]], int]:
        """Collect every rule's geometries, set each Item's geometry, and return the warnings and repaired count."""
        for rule in self.rules:
            self._collect(rule)
        self._combine()
        return self.warnings, self.repaired_count

    def _collect(self, rule: SourceGeometryRule) -> None:
        """Read the features of every source file a rule names and add their geometries to the Items they name."""
        files = self.collection_files
        source_paths = files.match_dataset(rule.source)
        if not source_paths:
            if files.unreadable_under(rule.source.pattern):
                return
            raise ValueError(f"Source item_geometry path matched no package files: {rule.source.pattern}")
        for source_path in source_paths:
            source_file, virtual_layer = _vector_layer_source(source_path)
            layer = rule.layer or virtual_layer
            try:
                features = rule.read_features(
                    self.root / source_file,
                    source_path,
                    layer,
                    self.provenance.read_location(self.root / source_file),
                    self.provenance.client,
                )
            except GeometryFilterError:
                raise
            except Exception as error:
                if rule.coordinates is not None:
                    raise
                files.record_unreadable(source_path, error, layer=layer is not None)
                continue
            for feature in features:
                self._add_feature(rule, source_path, layer, feature)

    def _add_feature(
        self, rule: SourceGeometryRule, source_path: str, layer: str | None, feature: dict[str, Any]
    ) -> None:
        """Add one source feature's geometry to the Item its `item_path` template names."""
        values = dict(feature.get("properties") or {})
        ancestors = PurePosixPath(source_path).parents
        values.update(
            {
                "source": source_path,
                "source_parent": str(ancestors[0]),
                "source_grandparent": str(ancestors[1]) if len(ancestors) > 1 else ".",
                "source_great_grandparent": str(ancestors[2]) if len(ancestors) > 2 else ".",
            }
        )
        item_path = Template(rule.item_path).format(values, layer=layer)
        if item_path is None:
            return
        if item_path not in self.items_by_path:
            if not rule.no_warn_no_matching_item:
                LOGGER.warning("Geometry source resolved to an unknown Item path %s", item_path)
                self.warnings.append({"path": source_path, "message": f"No matching Item for {item_path}"})
            return
        raw_geometry = feature.get("geometry")
        if raw_geometry is None:
            return
        if (feature.get("properties") or {}).get("_raster_bbox"):
            self.raster_bbox_items.add(item_path)
        geometry = self._valid_geometry(rule, raw_geometry, item_path, source_path)
        if geometry is None:
            return
        item_settings = (rule.mode, rule.simplification)
        if item_path in self.settings_by_item and self.settings_by_item[item_path] != item_settings:
            raise ValueError(f"Conflicting geometry rules for Item {item_path}")
        self.settings_by_item[item_path] = item_settings
        self.geometries_by_item.setdefault(item_path, []).append(geometry)

    def _valid_geometry(
        self, rule: SourceGeometryRule, raw: BaseGeometry | dict[str, Any], item_path: str, source_path: str
    ) -> BaseGeometry | None:
        """Return a feature's geometry, repaired when the rule allows, or None when it is empty."""
        geometry = raw if isinstance(raw, BaseGeometry) else shape(raw)
        if geometry.is_empty:
            return None
        if geometry.is_valid:
            return geometry
        if not rule.repair_invalid:
            raise ValueError(f"Invalid geometry for {item_path} from {source_path}")
        geometry = make_valid(geometry)
        if geometry.is_empty or not geometry.is_valid:
            raise ValueError(f"Could not repair geometry for {item_path} from {source_path}")
        self.repaired_count += 1
        self.warnings.append({"path": source_path, "message": "Repaired invalid geometry feature"})
        return geometry

    def _combine(self) -> None:
        """Combine each Item's source geometries, apply its bbox mode, then simplify once."""
        raster_bbox_items = self.raster_bbox_items
        for item_path, geometries in self.geometries_by_item.items():
            item = self.items_by_path[item_path]
            mode, simplification = self.settings_by_item[item_path]
            geometry = self._combined(geometries, mode, item_path in raster_bbox_items)
            if not geometry.is_valid or geometry.is_empty:
                raise ValueError(f"Source geometry is empty or invalid for Item {item_path}")
            original_bounds = geometry_bounds(geometry_from_bounds(geometry.bounds))
            simplified = False
            if simplification is not None:
                simplified_mapping, simplified = simplify_geometry(
                    geometry,
                    simplification,
                    item_path=item_path,
                )
                geometry = shape(simplified_mapping) if simplified_mapping is not None else geometry
            item.set_geometry(
                geometry.__geo_interface__,
                bboxed=mode in {"bbox", "bbox_each_feature"} or item_path in raster_bbox_items,
                simplified=simplified,
                original_bounds=original_bounds,
            )

    @staticmethod
    def _combined(geometries: list[BaseGeometry], mode: str, is_raster_bbox: bool) -> BaseGeometry:
        """Merge an Item's source geometries into one, as its bbox mode and kind of source say."""
        if mode == "bbox":
            return shape(geometry_from_bounds(union_all(geometries).bounds))
        if mode == "bbox_each_feature":
            return GeometryCollection([shape(geometry_from_bounds(part.bounds)) for part in geometries])
        if is_raster_bbox:
            return GeometryCollection(geometries)
        if all(part.geom_type in {"LineString", "MultiLineString"} for part in geometries):
            return MultiLineString([line for part in geometries for line in get_parts(part)])
        return union_all(geometries)


def apply_source_item_geometry(
    rules: Sequence[SourceGeometryRule],
    collection_root: Path,
    collection_files: CollectionFiles,
    items: list[Item],
    remote_sources: SourceProvenance,
) -> tuple[list[dict[str, str]], int]:
    """Give the Items that source rules name their geometry, and return the warnings and the repaired count."""
    if not rules:
        return [], 0
    return _SourceGeometryApplier(rules, collection_root, collection_files, items, remote_sources).apply()
