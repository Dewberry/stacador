"""Name and recognize every published STAC file and metadata Item, so build, clear, and promote agree."""

import re
from collections.abc import Callable, Iterable
from typing import NamedTuple

from stacador.semver import SemVer

INITIAL_VERSION = SemVer.from_parts(0, 1)
CATALOG_FILE = "catalog.json"
CATALOG_GLOB = "catalog-v*.json"
COLLECTION_GLOB = "collection-v*.json"

STAC_CONFIG = "stac-config"
WARNINGS = "warnings"
DROPPED_ASSETS = "dropped-assets"

UNTRACKED_ASSETS = "untracked-assets"
BROKEN_HREFS = "broken-hrefs"
HECSTAC_WARNINGS = "hecstac-warnings"
VALIDATION_WARNINGS = "validation-warnings"
REPORTS = (UNTRACKED_ASSETS, BROKEN_HREFS, HECSTAC_WARNINGS, VALIDATION_WARNINGS, DROPPED_ASSETS)


class ReportName(NamedTuple):
    """The owning Item ID and kind parsed from a report CSV name."""

    item_id: str
    kind: str


_VERSION = r"\d+(?:\.\d+)*"
# A dot after the `v` (`collection-v.0.1.json`) and a `-` before the report kind (`<id>-v0.1-<report>.csv`) are read too, and never written.
_COLLECTION = re.compile(rf"collection-v\.?({_VERSION})\.json")
_CATALOG = re.compile(rf"catalog-v\.?({_VERSION})\.json")
_COLLECTION_EDITS = re.compile(rf"collection-v\.?{_VERSION}\.edits\.json")
_REPORT = re.compile(rf"(?P<item>.+)-v{_VERSION}[.-](?P<report>{'|'.join(REPORTS)})\.csv")
_ANY_VERSION = re.compile(
    rf"(?:collection|catalog)-v\.?({_VERSION})\.json$|-v({_VERSION})(?:\.json|\.pq|[.-][a-z-]+\.csv)$"
)


def collection_file(version: SemVer) -> str:
    """Return a Collection document name."""
    return f"collection-{version.as_vstr()}.json"


def catalog_file(version: SemVer) -> str:
    """Return a promotion tier's versioned catalog name."""
    return f"catalog-{version.as_vstr()}.json"


def _version(pattern: re.Pattern[str], name: str) -> SemVer | None:
    match = pattern.fullmatch(name.rsplit("/", 1)[-1])
    return SemVer.from_str(match.group(1)) if match else None


def catalog_version(name: str) -> SemVer | None:
    """Return the version of a tier catalog name or path, or None for any other file."""
    return _version(_CATALOG, name)


def items_parquet(collection_id: str, version: SemVer) -> str:
    """Return a Collection's Item Parquet path relative to the Collection folder."""
    return f"items/{collection_id}-{version.as_vstr()}.pq"


def item_json(item_id: str, version: SemVer) -> str:
    """Return an Item document path relative to the Collection folder."""
    return f"items/{item_id}-{version.as_vstr()}.json"


def report_file(item_id: str, version: SemVer, report: str) -> str:
    """Return a report CSV path relative to the Collection folder."""
    return f"items/{item_id}-{version.as_vstr()}.{report}.csv"


def collection_version(name: str) -> SemVer | None:
    """Return the version of a Collection document name or path, or None for any other file."""
    return _version(_COLLECTION, name)


def is_collection_edits(name: str) -> bool:
    """Recognize a Collection's `.edits.json` companion."""
    return bool(_COLLECTION_EDITS.fullmatch(name))


def published_version(name: str) -> SemVer | None:
    """Return the version in any published document, Parquet, or report name."""
    match = _ANY_VERSION.search(name)
    return SemVer.from_str(match.group(1) or match.group(2)) if match else None


def previous_name(names: Iterable[str], parse: Callable[[str], SemVer | None], before: SemVer) -> str | None:
    """Return the name with the newest version older than `before`, or None when there is none."""
    older = [(version, name) for name in names if (version := parse(name)) is not None and version < before]
    return max(older)[1] if older else None


def next_version(versions: Iterable[SemVer | None], *, overwrite_current: bool = False) -> SemVer:
    """Return the initial version, the current one when overwriting, or the next minor."""
    existing = [version for version in versions if version is not None]
    if not existing:
        return INITIAL_VERSION
    latest = max(existing)
    return latest if overwrite_current else latest.next_minor()


def report_of(name: str) -> ReportName | None:
    """Return the named owner ID and report kind of a report CSV name, in either spelling."""
    match = _REPORT.fullmatch(name.rsplit("/", 1)[-1])
    return ReportName(match.group("item"), match.group("report")) if match else None


def is_item_file(name: str, *, owner: str | None = None, suffixes: Iterable[str] = ("json", "pq", "parquet")) -> bool:
    """Recognize a versioned Item JSON or Parquet name, optionally for one owner ID."""
    stem = re.escape(owner) if owner else ".+"
    return bool(re.fullmatch(rf"{stem}-v{_VERSION}(?:[.-][\w.-]+)?\.(?:{'|'.join(suffixes)})", name))


def metadata_kind(source_path: object) -> str | None:
    """Return STAC_CONFIG, WARNINGS, or DROPPED_ASSETS when an Item's `source:path` names generated metadata."""
    return source_path if source_path in {STAC_CONFIG, WARNINGS, DROPPED_ASSETS} else None  # type: ignore[return-value]
