"""The structure every STAC Catalog, Collection, and Item we read or write must have, each problem fatal or a warning."""

import math
from collections.abc import Callable, Mapping

from stacador.constants import BBOX_2D_SIZE, BBOX_3D_SIZE

# Called as add(message) for a fatal problem, or add(message, fatal=False) for a warning.
Add = Callable[..., None]


def check_catalog(document: Mapping[str, object], add: Add) -> None:
    """Report what a Catalog document lacks through `add`."""
    if document.get("type") != "Catalog":
        add("STAC Catalog type must be 'Catalog'")
    _version(document, "STAC Catalog", add)
    for key in ("id", "description"):
        _text(document, key, "STAC Catalog", add)
    _links(document.get("links"), "STAC Catalog", add)


def check_item(document: Mapping[str, object], add: Add) -> None:
    """Report what an Item document lacks through `add`."""
    if document.get("type") != "Feature":
        add("STAC Item type must be 'Feature'")
    _version(document, "STAC Item", add)
    _text(document, "id", "STAC Item", add)
    properties = document.get("properties")
    if not isinstance(properties, Mapping):
        add("STAC Item properties must be an object")
    geometry = document.get("geometry")
    if geometry is not None and not isinstance(geometry, Mapping):
        add("STAC Item geometry must be an object or null")
    if "bbox" in document:
        _bbox(document["bbox"], "STAC Item bbox", add)
    _links(document.get("links"), "STAC Item", add)
    _assets(document.get("assets"), "STAC Item", add, required=True)


def check_collection(document: Mapping[str, object], add: Add) -> None:
    """Report what a Collection document lacks through `add`."""
    if document.get("type") != "Collection":
        add("STAC Collection type must be 'Collection'")
    _version(document, "STAC Collection", add)
    for key in ("id", "description", "license"):
        _text(document, key, "STAC Collection", add)
    for key in ("title", "version"):
        _text(document, key, "STAC Collection", add, fatal=False)
    _extent(document.get("extent"), add)
    _links(document.get("links"), "STAC Collection", add)
    _assets(document.get("assets"), "STAC Collection", add, required=False)


def _extent(extent: object, add: Add) -> None:
    if not isinstance(extent, Mapping):
        add("STAC Collection extent must be an object")
        return
    spatial = extent.get("spatial")
    if not isinstance(spatial, Mapping):
        add("STAC Collection spatial extent must be an object")
    else:
        boxes = spatial.get("bbox")
        if not isinstance(boxes, list) or not boxes:
            add("STAC Collection spatial bbox must contain at least one box")
        else:
            for bbox in boxes:
                _bbox(bbox, "STAC Collection spatial bbox", add)
    temporal = extent.get("temporal")
    if not isinstance(temporal, Mapping):
        add("STAC Collection temporal extent must be an object")
        return
    intervals = temporal.get("interval")
    if not isinstance(intervals, list) or not intervals:
        add("STAC Collection temporal interval must contain at least one interval")
        return
    for interval in intervals:
        if (
            not isinstance(interval, list)
            or len(interval) != 2
            or any(value is not None and not isinstance(value, str) for value in interval)
        ):
            add("STAC Collection temporal intervals must contain two strings or nulls")


def _version(document: Mapping[str, object], label: str, add: Add) -> None:
    """Accept any declared STAC version. A missing one is read as the output version."""
    if "stac_version" in document and (
        not isinstance(document["stac_version"], str) or not document["stac_version"].strip()
    ):
        add(f"{label} stac_version must be a nonempty string", fatal=False)


def _text(document: Mapping[str, object], key: str, label: str, add: Add, *, fatal: bool = True) -> None:
    """Require a nonempty string field in a metadata document."""
    value = document.get(key)
    if not isinstance(value, str) or not value.strip():
        add(f"{label} {key} must be a nonempty string", fatal=fatal)


def _bbox(value: object, label: str, add: Add) -> None:
    """Require a finite 2D or 3D bounding box."""
    if not isinstance(value, list) or len(value) not in {BBOX_2D_SIZE, BBOX_3D_SIZE}:
        add(f"{label} must contain four or six numbers")
    elif any(not isinstance(number, (int, float)) or not math.isfinite(number) for number in value):
        add(f"{label} values must be finite numbers")
    else:
        dimensions = len(value) // 2
        minimums, maximums = value[:dimensions], value[dimensions:]
        if any(minimum > maximum for minimum, maximum in zip(minimums, maximums, strict=True)):
            add(f"{label} minima must not exceed maxima")


def _links(value: object, label: str, add: Add) -> None:
    """Require a list of links with nonempty relation and href strings. A missing list is read as empty."""
    if value is None:
        add(f"{label} has no links list, read as empty", fatal=False)
        return
    if not isinstance(value, list):
        add(f"{label} links must be a list")
        return
    for link in value:
        if not isinstance(link, Mapping):
            add(f"{label} links must contain objects")
            continue
        for key in ("rel", "href"):
            if not isinstance(link.get(key), str) or not link[key].strip():
                add(f"{label} link {key} must be a nonempty string")


def _assets(value: object, label: str, add: Add, *, required: bool) -> None:
    """Require an asset mapping with nonempty href values. A missing mapping is read as empty."""
    if value is None:
        if required:
            add(f"{label} has no assets, read as empty", fatal=False)
        return
    if not isinstance(value, Mapping):
        add(f"{label} assets must be an object")
        return
    for key, asset in value.items():
        if not isinstance(key, str) or not key or not isinstance(asset, Mapping):
            add(f"{label} assets must map string keys to objects")
        elif not isinstance(asset.get("href"), str) or not asset["href"].strip():
            add(f"{label} asset href must be a nonempty string")


def problems(
    check: Callable[[Mapping[str, object], Add], None], document: Mapping[str, object]
) -> list[tuple[str, bool]]:
    """Run a check on a document and return each problem found with whether it is fatal."""
    found: list[tuple[str, bool]] = []

    def add(message: str, *, fatal: bool = True) -> None:
        found.append((message, fatal))

    check(document, add)
    return found


def _raise_first_fatal(check: Callable[[Mapping[str, object], Add], None], document: Mapping[str, object]) -> None:
    for message, fatal in problems(check, document):
        if fatal:
            raise ValueError(message)


def validate_catalog_document(document: Mapping[str, object]) -> None:
    """Raise ValueError for the first fatal problem of a Catalog document."""
    _raise_first_fatal(check_catalog, document)


def validate_item_document(document: Mapping[str, object]) -> None:
    """Raise ValueError for the first fatal problem of an Item document."""
    _raise_first_fatal(check_item, document)


def validate_collection_document(document: Mapping[str, object]) -> None:
    """Raise ValueError for the first fatal problem of a Collection document."""
    _raise_first_fatal(check_collection, document)
