"""Describe STAC warning Items and the report assets attached to them."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlsplit

from stacador.constants import WARNING_COUNTS
from stacador.stac import layout
from stacador.stac.items import Item


@dataclass(frozen=True)
class Report:
    """A warning report CSV: its published name and its asset text."""

    name: str
    title: str
    description: str


UNTRACKED = Report(layout.UNTRACKED_ASSETS, "Untracked assets", "Files not matched by collection.csv")
BROKEN = Report(layout.BROKEN_HREFS, "Broken hrefs", "Asset and link targets that do not exist")
HECSTAC = Report(layout.HECSTAC_WARNINGS, "HEC-STAC warnings", "Model files retained without HEC-STAC metadata")
VALIDATION = Report(
    layout.VALIDATION_WARNINGS, "Validation warnings", "Problems in ingested STAC documents that were tolerated"
)
REPORTS = (UNTRACKED, BROKEN, HECSTAC, VALIDATION)


class WarningsItem(Item):
    """The Warnings metadata Item of one Collection, with the records behind its report CSVs.

    The records and the warning count are kept on the object. They are written as report files, not in the Item.
    """

    warning_count: int
    reports: dict[str, list[dict[str, Any]]]

    @classmethod
    def for_collection(cls, collection_id: str) -> Self:
        """Create an empty Warnings Item for a Collection."""
        item = cls.for_source(collection_id, layout.WARNINGS, "Warnings", "metadata")
        item.warning_count = 0
        item.reports = {report.name: [] for report in REPORTS}
        return item

    @property
    def total(self) -> int:
        """Return the warning count used by build policies and summaries.

        Returns:
            The total number of warning records across all warning categories.
        """
        return self.warning_count

    @property
    def counts(self) -> dict[str, int]:
        """Return the per-category counts published as `warning-counts`."""
        return self.properties[WARNING_COUNTS]

    def records(self, report: Report) -> list[dict[str, Any]]:
        """Return the path and message records behind one report."""
        return self.reports.get(report.name, [])

    def prefix_paths(self, root: str) -> None:
        """Identify the originating root in grouped collection reports."""
        for report in REPORTS:
            for record in self.records(report):
                if not urlsplit(record["path"]).scheme and not Path(record["path"]).is_absolute():
                    record["path"] = root + record["path"]

    def merge(self, other: "WarningsItem") -> None:
        """Combine grouped warning counts and report records."""
        self.warning_count += other.total
        for key, count in other.counts.items():
            self.counts[key] = self.counts.get(key, 0) + count
        for report in REPORTS:
            self.reports.setdefault(report.name, []).extend(other.records(report))
