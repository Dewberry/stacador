"""Serialize STAC documents and warning reports to the bytes written to storage."""

import csv
import io
import json
import logging
import tempfile
from collections.abc import Mapping, Sequence
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
from stac_geoparquet.arrow import parse_stac_items_to_arrow, to_parquet

from stacador.constants import BBOX_2D_SIZE, STAC_VERSION

LOGGER = logging.getLogger(__name__)


def warnings_csv(records: Sequence[Mapping[str, str]], *, quote_all: bool = False) -> bytes:
    """Write warning records as a `path,message` CSV. Promote quotes every row and build only where needed."""
    buffer = io.StringIO(newline="")
    buffer.write("path,message\n")
    quoting = csv.QUOTE_ALL if quote_all else csv.QUOTE_MINIMAL
    writer: csv.DictWriter[str] = csv.DictWriter(
        buffer, fieldnames=("path", "message"), lineterminator="\n", quoting=quoting, extrasaction="ignore"
    )
    writer.writerows(records)
    return buffer.getvalue().encode("utf-8")


def serialize_json(document: dict[str, Any]) -> bytes:
    """Serialize JSON metadata deterministically with a trailing newline."""
    return (json.dumps(document, indent=2, allow_nan=False) + "\n").encode("utf-8")


def serialize_geoparquet(items: list[dict[str, Any]], collection: dict[str, Any]) -> bytes:
    """Serialize STAC items with collection metadata to STAC-GeoParquet bytes."""
    serial_items = [
        {
            key: _null_empty_mappings(value) if key in {"properties", "assets"} else value
            for key, value in item.items()
            if not key.startswith("_")
        }
        for item in items
    ]
    serialization_items = serial_items or [_empty_item(collection["id"])]
    # The parser rejects null geometries and empty input batches.
    missing_geometry = [item.get("geometry") is None for item in serialization_items]
    serializable = [
        {
            **item,
            "geometry": {"type": "GeometryCollection", "geometries": []},
            "bbox": [float("nan")] * BBOX_2D_SIZE,
        }
        if missing
        else item
        for item, missing in zip(serialization_items, missing_geometry, strict=True)
    ]
    table = parse_stac_items_to_arrow(serializable, drop_invalid_properties=False)
    if any(missing_geometry):
        table = _null_missing_geometries(table.read_all(), missing_geometry)
    if not serial_items:
        table = table.slice(0, 0)
    with tempfile.NamedTemporaryFile(suffix=".pq") as output:
        to_parquet(table, output.name, collections={collection["id"]: collection}, compression="zstd")
        output.seek(0)
        LOGGER.debug("Reading serialized STAC GeoParquet: %s", output.name)
        return output.read()


def _empty_item(collection_id: str) -> dict[str, Any]:
    """Return a placeholder Item that gives an empty Parquet file its columns."""
    return {
        "type": "Feature",
        "stac_version": STAC_VERSION,
        "id": "empty",
        "collection": collection_id,
        "stac_extensions": [],
        "geometry": None,
        "properties": {"datetime": None},
        "links": [],
        "assets": {},
    }


def _null_missing_geometries(table: pa.Table, missing_geometry: list[bool]) -> pa.Table:
    """Null the `geometry` and `bbox` of the rows that had none, undoing the placeholders the parser needed."""
    for column_name in ("geometry", "bbox"):
        column = table[column_name]
        table = table.set_column(
            table.schema.get_field_index(column_name),
            table.schema.field(column_name),
            getattr(pc, "if_else")(pa.array(missing_geometry), pa.scalar(None, type=column.type), column),
        )
    return table


def _null_empty_mappings(value: object) -> object:
    """Replace nested empty mappings with null, since Parquet cannot store a struct with no fields."""
    if isinstance(value, dict):
        return {key: (None if child == {} else _null_empty_mappings(child)) for key, child in value.items()}
    if isinstance(value, list):
        return [None if child == {} else _null_empty_mappings(child) for child in value]
    return value
