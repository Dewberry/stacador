"""Work on GeoJSON geometries: bounds, bounding boxes, centroids, and simplification."""

import json
import math
from collections.abc import Sequence
from typing import Annotated, Any, NamedTuple, Self

from pydantic import Field, PositiveInt, model_validator
from pyproj import Transformer
from shapely import get_num_coordinates, get_parts
from shapely import transform as transform_geometry
from shapely.geometry import LineString, MultiLineString, Point, box, shape
from shapely.geometry.base import BaseGeometry

from stacador.constants import BBOX_2D_SIZE, BBOX_3D_SIZE, EQUAL_AREA_CRS, WGS84_CRS, WGS84_WORLD_BOUNDS
from stacador.utils.schema import StrictModel


class Bounds2D(NamedTuple):
    """Named horizontal bounds in STAC bounding-box order."""

    west: float
    south: float
    east: float
    north: float


def bounds_2d(values: Sequence[float]) -> Bounds2D:
    """Return horizontal bounds from a 2D or 3D STAC bounding box."""
    if len(values) == BBOX_2D_SIZE:
        west, south, east, north = values
    elif len(values) == BBOX_3D_SIZE:
        west, south, _minimum_altitude, east, north, _maximum_altitude = values
    else:
        raise ValueError(f"Bounding boxes must contain {BBOX_2D_SIZE} or {BBOX_3D_SIZE} values")
    return Bounds2D(float(west), float(south), float(east), float(north))


def geometry_bounds(geometry: dict[str, Any] | None) -> list[float] | None:
    """Return the finite WGS84 bounds of a GeoJSON geometry.

    Args:
        geometry: GeoJSON geometry, or `None`.

    Returns:
        `[west, south, east, north]`, or `None` for `None` input or an empty GeometryCollection.

    Raises:
        ValueError: The geometry is invalid, empty outside a GeometryCollection, or outside finite WGS84 bounds.
    """
    if geometry is None:
        return None
    geometry_type = geometry.get("type")
    if geometry_type == "GeometryCollection":
        geometries = geometry.get("geometries")
        if not isinstance(geometries, list):
            raise ValueError("GeoJSON GeometryCollection geometries must be a list")
    try:
        geometry_shape = shape(geometry)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Invalid GeoJSON geometry: {error}") from error
    if geometry_shape.is_empty:
        if geometry_type == "GeometryCollection":
            return None
        raise ValueError("GeoJSON geometry has no coordinate pairs")
    bounds = [float(value) for value in geometry_shape.bounds]
    horizontal = bounds_2d(bounds)
    world = bounds_2d(WGS84_WORLD_BOUNDS)
    if (
        not all(math.isfinite(value) for value in bounds)
        or horizontal.west < world.west
        or horizontal.east > world.east
        or horizontal.south < world.south
        or horizontal.north > world.north
    ):
        raise ValueError(f"GeoJSON geometry has invalid WGS84 bounds: {bounds}")
    return bounds


def union_bounds(bounds: Sequence[Sequence[float]]) -> list[float]:
    """Return the 2D box that covers every four-value bounding box.

    Args:
        bounds: Nonempty sequence of `[west, south, east, north]` boxes.

    Returns:
        One `[west, south, east, north]` box covering every input.

    Raises:
        ValueError: `bounds` is empty.
    """
    boxes = [bounds_2d(values) for values in bounds]
    return [
        min(box.west for box in boxes),
        min(box.south for box in boxes),
        max(box.east for box in boxes),
        max(box.north for box in boxes),
    ]


def widen_bounds(bounds: list[float], original: list[float] | None) -> list[float]:
    """Grow bounds to also cover the unsimplified geometry, so simplifying never shrinks a bbox."""
    if original is None:
        return bounds
    current, previous = bounds_2d(bounds), bounds_2d(original)
    return [
        min(current.west, previous.west),
        min(current.south, previous.south),
        max(current.east, previous.east),
        max(current.north, previous.north),
    ]


def geometry_from_bounds(bounds: Sequence[float]) -> dict[str, Any]:
    """Create the lowest-dimensional GeoJSON geometry matching a 2D bbox.

    Args:
        bounds: `[west, south, east, north]` values. Finite values may describe a point, line, or polygon.

    Returns:
        A GeoJSON Point, LineString, or Polygon.

    Raises:
        ValueError: The bounds do not contain exactly four finite numeric values.
    """
    if len(bounds) != BBOX_2D_SIZE or not all(math.isfinite(float(value)) for value in bounds):
        raise ValueError("Geometry bounds must contain four finite values")
    left, bottom, right, top = bounds_2d(bounds)
    if left == right and bottom == top:
        geometry = Point(left, bottom)
    elif left == right or bottom == top:
        geometry = LineString([(left, bottom), (right, top)])
    else:
        geometry = box(left, bottom, right, top)
    return geometry.__geo_interface__


def centroid_geometry(geometry: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return a valid geometry's centroid as a GeoJSON Point."""
    if geometry is None:
        return None
    geometry_shape = shape(geometry)
    if geometry_shape.is_empty or not geometry_shape.is_valid:
        raise ValueError("Cannot find the centroid of an empty or invalid geometry")
    centroid = geometry_shape.centroid
    point = {"type": "Point", "coordinates": (float(centroid.x), float(centroid.y))}
    geometry_bounds(point)
    return point


class Simplification(StrictModel):
    """The limits `simplify_geometry` works to, checked once when the config is read.

    Attributes:
        max_vertices: Most coordinates a simplified geometry may have.
        max_bytes: Most bytes its GeoJSON may take.
        tolerance_m: First simplification tolerance in meters. It doubles until the limits are met.
        max_tolerance_m: Largest tolerance to try before failing.
        preserve_topology: Keep shapes valid while simplifying.
    """

    max_vertices: PositiveInt
    max_bytes: PositiveInt
    tolerance_m: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    max_tolerance_m: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    preserve_topology: bool

    @model_validator(mode="after")
    def _tolerances_in_order(self) -> Self:
        if self.max_tolerance_m < self.tolerance_m:
            raise ValueError("max_tolerance_m must be >= tolerance_m")
        return self


def simplify_geometry(
    geometry: dict[str, Any] | BaseGeometry | None,
    settings: Simplification,
    *,
    item_path: str,
) -> tuple[dict[str, Any] | None, bool]:
    """Simplify a WGS84 geometry until it meets the configured vertex and byte limits.

    Args:
        geometry: GeoJSON geometry, Shapely geometry, or `None`.
        settings: Simplification limits and topology behavior.
        item_path: Item source path included in simplification errors.

    Returns:
        A tuple of the resulting GeoJSON geometry and whether simplification changed it. For `None`, the tuple is
        `(None, False)`.

    Raises:
        ValueError: The input is empty or invalid, or no tolerance up to `max_tolerance_m` meets the limits.
    """
    if geometry is None:
        return None, False

    geometry_shape = geometry if isinstance(geometry, BaseGeometry) else shape(geometry)
    if geometry_shape.is_empty or not geometry_shape.is_valid:
        raise ValueError(f"Cannot simplify an empty or invalid geometry for {item_path}")
    if _within_geometry_limits(geometry_shape, settings):
        return geometry_shape.__geo_interface__, False
    projected_transformer = Transformer.from_crs(WGS84_CRS, EQUAL_AREA_CRS, always_xy=True)
    geographic_transformer = Transformer.from_crs(EQUAL_AREA_CRS, WGS84_CRS, always_xy=True)
    projected = transform_geometry(
        geometry_shape,
        getattr(projected_transformer, "transform"),
        interleaved=False,
    )
    tolerance = float(settings.tolerance_m)
    max_tolerance = float(settings.max_tolerance_m)
    while True:
        candidate_shape = _simplified(projected, tolerance, settings.preserve_topology)
        candidate_shape = transform_geometry(
            candidate_shape,
            getattr(geographic_transformer, "transform"),
            interleaved=False,
        )
        if (
            not candidate_shape.is_empty
            and candidate_shape.is_valid
            and _within_geometry_limits(candidate_shape, settings)
        ):
            return candidate_shape.__geo_interface__, True
        if tolerance >= max_tolerance:
            raise ValueError(f"Geometry simplification could not meet configured limits for {item_path}")
        tolerance = min(tolerance * 2, max_tolerance)


def _simplified(projected: BaseGeometry, tolerance: float, preserve_topology: bool) -> BaseGeometry:
    """Simplify a projected geometry, falling back to part by part for a MultiLineString that came out invalid."""
    candidate = projected.simplify(tolerance, preserve_topology=preserve_topology)
    if preserve_topology or projected.geom_type != "MultiLineString" or candidate.is_valid:
        return candidate
    original_parts = get_parts(projected)
    simplified_parts = [part.simplify(tolerance, preserve_topology=False) for part in original_parts]
    for index, part in enumerate(simplified_parts):
        if part.is_empty or not part.is_valid:
            simplified_parts[index] = original_parts[index].simplify(tolerance, preserve_topology=True)
    return MultiLineString([part.coords for part in simplified_parts])


def _within_geometry_limits(geometry: BaseGeometry, settings: Simplification) -> bool:
    """Return whether a geometry meets its configured vertex and byte limits."""
    if int(get_num_coordinates(geometry)) > settings.max_vertices:
        return False
    serialized_size = len(json.dumps(geometry.__geo_interface__, allow_nan=False).encode("utf-8"))
    return serialized_size <= settings.max_bytes
