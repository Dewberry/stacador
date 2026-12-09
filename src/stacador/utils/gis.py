"""Provide input and output helpers for geospatial data formats."""

import logging
import math
import mimetypes
import warnings
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import duckdb
import geopandas
import pyarrow as pa
import pyarrow.parquet as parquet
import pyogrio
from botocore.client import BaseClient
from pyproj import Transformer

from stacador.constants import BBOX_2D_SIZE, GEOJSON_MEDIA_TYPE, PARQUET_SUFFIXES, PARQUET_TYPE, WGS84_CRS
from stacador.utils.geometry import geometry_from_bounds
from stacador.utils.paths import is_s3, split_archive
from stacador.utils.s3 import open_source

LOGGER = logging.getLogger(__name__)
BOUNDS_DENSIFY_POINTS = 21


class GeometryFilterError(ValueError):
    """An invalid geometry filter, distinct from an unreadable GIS source."""


def media_type(path: str | Path) -> str:
    """Infer a MIME media type for a geospatial or common file name.

    Args:
        path: File path or name whose suffix selects the media type.

    Returns:
        A known type/subtype string, or `application/octet-stream` when neither the explicit mapping nor Python's
        MIME database recognizes the suffix.
    """
    suffix = Path(path).suffix.lower()
    spatial_types = {
        ".tif": "image/tiff; application=geotiff",
        ".tiff": "image/tiff; application=geotiff",
        ".parquet": PARQUET_TYPE,
        ".gpkg": "application/geopackage+sqlite3",
        ".shp": "application/x-shapefile",
        ".gdb": "application/x-filegdb",
        ".geojson": GEOJSON_MEDIA_TYPE,
        # ESRI ASCII grid, which mimetypes guesses as a PGP key.
        ".asc": "text/plain",
    }
    return spatial_types.get(suffix) or mimetypes.guess_type(str(path))[0] or "application/octet-stream"


_M_CONVERSION = r"Measured \(M\) geometry types are not supported"


class ReaderNotes:
    """The distinct warnings GDAL and Pyogrio raised while one collection's vector files were read."""

    def __init__(self) -> None:
        """Start with nothing seen."""
        self.counts: dict[str, int] = {}
        self.first_source: dict[str, str] = {}

    def lines(self) -> list[str]:
        """Return one line per distinct message, with its count and the first source that raised it."""
        return [
            f"{message} ({count} times, first in {self.first_source[message]})"
            for message, count in self.counts.items()
        ]


_NOTES: ContextVar[ReaderNotes | None] = ContextVar("reader_notes", default=None)


@contextmanager
def collecting_reader_notes() -> Iterator[ReaderNotes]:
    """Collect reader warnings raised inside the block, so a collection reports each distinct message once."""
    notes = ReaderNotes()
    token = _NOTES.set(notes)
    try:
        yield notes
    finally:
        _NOTES.reset(token)


@contextmanager
def captured_reader_warnings(source: str | Path) -> Iterator[None]:
    """Record warnings raised while reading one source, dropping the M-conversion one that XY-only geometry expects."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        warnings.filterwarnings("ignore", message=_M_CONVERSION, category=UserWarning)
        yield
    notes = _NOTES.get()
    for entry in caught:
        if notes is None:
            warnings.warn_explicit(entry.message, entry.category, entry.filename, entry.lineno)
            continue
        message = str(entry.message)
        notes.counts[message] = notes.counts.get(message, 0) + 1
        notes.first_source.setdefault(message, str(source))


def read_vector_features(
    path: str | Path,
    *,
    layer: str | None = None,
    where: str | None = None,
    shapely_geometry: bool = False,
    client: BaseClient | None = None,
) -> Sequence[dict[str, Any]]:
    """Read vector features as WGS84 GeoJSON mappings, optionally keeping shapely geometries."""
    source = path if is_s3(path) else Path(path)
    LOGGER.debug("Reading vector source: %s", source)
    suffix = Path(urlsplit(source).path).suffix if isinstance(source, str) else source.suffix
    if suffix.casefold() not in PARQUET_SUFFIXES:
        return _read_gdal_features(source, layer, where, shapely_geometry)
    data = _read_geoparquet(source, layer, where, client)
    _require_crs(data, source)
    return tuple(_wgs84_features(data, shapely_geometry))


def _require_crs(data: geopandas.GeoDataFrame, source: str | Path) -> None:
    """Refuse a vector source that does not declare its CRS."""
    if data.crs is None:
        raise ValueError(f"Vector source must declare a CRS: {source}")


def _read_gdal_features(
    source: str | Path, layer: str | None, where: str | None, shapely_geometry: bool
) -> Sequence[dict[str, Any]]:
    """Read the named layer, or every spatial layer, of a GDAL-readable source."""
    gdal_source = _gdal_source(source)
    with captured_reader_warnings(source):
        if layer is not None:
            data = geopandas.read_file(gdal_source, layer=layer, where=where)
            _require_crs(data, source)
            return tuple(_wgs84_features(data, shapely_geometry))
        layers = geopandas.list_layers(gdal_source)
        features: list[dict[str, Any]] = []
        for name, geometry_type in zip(layers["name"], layers["geometry_type"], strict=True):
            if geometry_type is None:
                continue
            data = geopandas.read_file(gdal_source, layer=name, where=where)
            _require_crs(data, source)
            features.extend(_wgs84_features(data, shapely_geometry))
        return tuple(features)


def _read_geoparquet(
    source: str | Path, layer: str | None, where: str | None, client: BaseClient | None
) -> geopandas.GeoDataFrame:
    """Read a GeoParquet file, using `layer` as the geometry column and `where` as a row filter."""
    with open_source(source, client) as parquet_source:
        data = geopandas.read_parquet(cast(Any, parquet_source))
    if layer is not None:
        data = data.set_geometry(layer)
    if where is None:
        return data
    with open_source(source, client) as parquet_source:
        table = parquet.read_table(parquet_source)
    return data.iloc[_matching_rows(table, where, source)]


def _matching_rows(table: pa.Table, where: str, source: str | Path) -> list[int]:
    """Return the positions of the rows a SQL predicate selects, run without file or network access."""
    index_name = "__geometry_filter_index"
    while index_name in table.column_names:
        index_name += "_"
    table = table.append_column(index_name, pa.array(range(table.num_rows), type=pa.int64()))
    query = f'SELECT "{index_name}" FROM geometry_records WHERE ({where}) ORDER BY "{index_name}"'
    try:
        with duckdb.connect(
            ":memory:",
            config={
                "enable_external_access": "false",
                "autoload_known_extensions": "false",
                "autoinstall_known_extensions": "false",
            },
        ) as connection:
            if len(connection.extract_statements(query)) != 1:
                raise GeometryFilterError("item_geometry where must be a single SQL predicate")
            connection.register("geometry_records", table)
            return [row[0] for row in connection.execute(query).fetchall()]
    except duckdb.Error as error:
        raise GeometryFilterError(f"Invalid item_geometry where for {source}: {error}") from error


def _wgs84_features(data: geopandas.GeoDataFrame, shapely_geometry: bool) -> Sequence[dict[str, Any]]:
    """Reproject to WGS84 and return features, skipping the costly GeoJSON copy when asked."""
    # STAC geometry is XY only (ADR 0005), so drop Z and M before anything else sees the shape.
    data[data.geometry.name] = data.geometry.force_2d()
    data = data.to_crs(WGS84_CRS)
    if not shapely_geometry:
        return tuple(data.iterfeatures(drop_id=True))
    properties = data.drop(columns=data.geometry.name).astype(object)
    properties = properties.where(properties.notna(), None)
    return tuple(
        {"type": "Feature", "properties": row, "geometry": geometry}
        for row, geometry in zip(properties.to_dict("records"), data.geometry, strict=True)
    )


def vector_bounds_geometries(path: str | Path, *, layer: str | None = None) -> Sequence[dict[str, Any]]:
    """Read WGS84 bounds for each selected spatial layer without loading features."""
    source = _gdal_source(path)
    with captured_reader_warnings(path):
        layers = pyogrio.list_layers(source)
    geometries = []
    for name, geometry_type in layers:
        if geometry_type is None or (layer is not None and name != layer):
            continue
        with captured_reader_warnings(path):
            info = pyogrio.read_info(source, layer=name)
        if info.get("crs") is None:
            raise ValueError(f"Vector source must declare a CRS: {path}, layer {name}")
        bounds = info.get("total_bounds")
        if bounds is None or len(bounds) != BBOX_2D_SIZE or not all(math.isfinite(value) for value in bounds):
            raise ValueError(f"Vector source has no usable bounds: {path}, layer {name}")
        transformer = Transformer.from_crs(info["crs"], WGS84_CRS, always_xy=True)
        geometries.append(
            geometry_from_bounds(
                transformer.transform_bounds(*bounds, densify_pts=BOUNDS_DENSIFY_POINTS, errcheck=True)
            )
        )
    if not geometries:
        raise ValueError(f"Vector source has no matching spatial layers: {path}, layer {layer}")
    return tuple(geometries)


def vector_layers(path: str | Path) -> Sequence[str]:
    """List named layers in a local GeoPackage or file geodatabase."""
    source = path if is_s3(path) else Path(path)
    LOGGER.debug("Reading vector layer list: %s", source)
    with captured_reader_warnings(source):
        return tuple(str(name) for name in geopandas.list_layers(_gdal_source(source))["name"])


def raster_bounds_geometry(path: str | Path) -> dict[str, Any]:
    """Return a GeoJSON footprint from raster metadata without reading pixels."""
    import rasterio
    from rasterio.warp import transform_bounds

    source: str | Path = path
    LOGGER.debug("Reading raster spatial metadata: %s", source)
    with rasterio.open(_gdal_source(source)) as dataset:
        if dataset.crs is None:
            raise ValueError(f"Raster has no CRS: {source}")
        bounds = transform_bounds(dataset.crs, WGS84_CRS, *dataset.bounds, densify_pts=BOUNDS_DENSIFY_POINTS)
    return geometry_from_bounds(bounds)


def _gdal_source(source: str | Path) -> str | Path:
    """Resolve a virtual path inside a ZIP archive to GDAL's VSI spelling."""
    if is_s3(source):
        parsed = urlsplit(source)
        if not parsed.netloc or not parsed.path.strip("/"):
            raise ValueError(f"Invalid S3 raster path: {source!r}")
        if split_archive(parsed.path) is not None:
            return f"/vsizip//vsis3/{parsed.netloc}{parsed.path}"
        return f"/vsis3/{parsed.netloc}{parsed.path}"
    path = Path(source).as_posix()
    archive = split_archive(path)
    if archive is None:
        return source
    return f"/vsizip/{archive[0]}/{archive[1]}"
