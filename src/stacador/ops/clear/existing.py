"""Recognize the published files a Collection owns."""

import json
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from stacador.constants import PARQUET_SUFFIXES
from stacador.stac import layout
from stacador.utils.schema import json_object


def is_generated_item(name: str, collection_id: str) -> bool:
    """Recognize collection Parquet and warning-report naming conventions."""
    report = layout.report_of(name)
    if report:
        return report.item_id.startswith(f"{collection_id}_{layout.WARNINGS}")
    return layout.is_item_file(name, owner=collection_id, suffixes=("pq", "parquet"))


def belongs_to_collection(content: bytes, collection_id: str) -> bool:
    """Recognize an Item document belonging to the selected Collection."""
    try:
        document = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return (
        isinstance(document, dict) and document.get("type") == "Feature" and document.get("collection") == collection_id
    )


def linked_items(content: bytes, label: str) -> set[str]:
    """Find direct Item artifacts linked by an existing Collection."""
    document = json_object(content, f"existing Collection {label}")
    if not isinstance(document.get("links"), list):
        raise ValueError(f"Existing Collection has no links list: {label}")
    names = set()
    for link in document["links"]:
        if not isinstance(link, dict) or link.get("rel") not in {"item", "alternate"}:
            continue
        href = link.get("href")
        if not isinstance(href, str):
            continue
        parsed = urlsplit(href)
        path = PurePosixPath(unquote(parsed.path))
        if parsed.scheme == "s3":
            owner = urlsplit(label)
            owner_directory = PurePosixPath(unquote(owner.path)).parent
            if owner.scheme != "s3" or owner.netloc != parsed.netloc or path.parent != owner_directory / "items":
                continue
        elif parsed.scheme or parsed.netloc or path.is_absolute() or len(path.parts) != 2 or path.parts[0] != "items":
            continue
        suffix = path.suffix.casefold()
        if (link["rel"] == "item" and suffix in {".json", ".geojson"}) or (
            link["rel"] == "alternate" and suffix in PARQUET_SUFFIXES
        ):
            names.add(path.name)
    return names
