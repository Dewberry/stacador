"""Where a build writes each Collection under the local output root, and the versioned files it writes there."""

from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from stacador.ops.build.plan import PlannedCollection
from stacador.ops.configs.catalog import Location
from stacador.semver import SemVer, SemVerSeries
from stacador.stac import layout
from stacador.stac.navigation import newest_collection


def _in_series(name: str, series: SemVerSeries) -> SemVer | None:
    version = layout.catalog_version(name)
    return version if version is not None and series.contains(version) else None


@dataclass(frozen=True)
class CollectionOutput:
    """The files one Collection gets in one folder at one version.

    Attributes:
        directory: The Collection's output folder.
        version: The version this run writes, such as `0.2`.
        collection_name: The Collection JSON name, when it is not the default for `version`.
    """

    directory: Path
    version: SemVer
    collection_name: str = ""

    @property
    def collection_path(self) -> Path:
        """The Collection JSON."""
        return self.directory / (self.collection_name or layout.collection_file(self.version))

    def parquet_path(self, collection_id: str) -> Path:
        """The one Parquet file holding every Item."""
        return self.directory / layout.items_parquet(collection_id, self.version)

    def item_path(self, item_id: str) -> Path:
        """The JSON file of one Item."""
        return self.directory / layout.item_json(item_id, self.version)


class OutputFolders:
    """The folders of a local output root, one per Collection, and the versions already published in them."""

    def __init__(self, root: Path, published_output: Location, overwrite_current: bool) -> None:
        """Keep the root, where results are published, and whether to rewrite the current version.

        Args:
            root: The local output root.
            published_output: Where results are published, which names folders when the output is on S3.
            overwrite_current: Rewrite the newest version instead of creating the next one.
        """
        self.root = root
        self.published_output = published_output
        self.overwrite_current = overwrite_current

    def directory(self, collection: PlannedCollection) -> Path:
        """Return a Collection's output folder, below any `out_prefix` or skeleton path."""
        relative_path = collection.naming.output_path(self.published_output)
        return self.root.joinpath(*PurePosixPath(relative_path).parts)

    def output(self, collection: PlannedCollection) -> CollectionOutput:
        """Return the folder and the version this run writes for a Collection."""
        directory = self.directory(collection)
        version = self.next_version(directory)
        # Overwriting rewrites the current file, even under an older `collection-v.N.n.json` name.
        current = self.newest_collection_path(directory) if self.overwrite_current else None
        return CollectionOutput(directory, version, current.name if current else "")

    def next_version(self, directory: Path) -> SemVer:
        """Return the initial version, or the newest minor version plus one, or the newest if overwriting."""
        return layout.next_version(self._versions(directory), overwrite_current=self.overwrite_current)

    def newest_version(self, directory: Path) -> SemVer:
        """Return the newest version in a folder, or the initial version when it has none."""
        return layout.next_version(self._versions(directory), overwrite_current=True)

    def newest_collection_path(self, directory: Path) -> Path | None:
        """Return the newest Collection JSON already in a folder, or None when it has none."""
        return newest_collection(directory.glob(layout.COLLECTION_GLOB))

    def previous_collection_name(self, directory: Path, version: SemVer) -> str | None:
        """Return the newest Collection JSON in a folder that is older than `version`, or None."""
        names = (path.name for path in directory.glob(layout.COLLECTION_GLOB))
        return layout.previous_name(names, layout.collection_version, version)

    def previous_catalog_name(self, series: SemVerSeries, version: SemVer) -> str | None:
        """Return the newest versioned catalog of one major series that is older than `version`, or None."""
        names = (path.name for path in self.root.glob(layout.CATALOG_GLOB))
        return layout.previous_name(names, lambda name: _in_series(name, series), version)

    def newest_catalog(self, series: SemVerSeries) -> tuple[SemVer, Path] | None:
        """Return the newest versioned catalog of one major series in the root folder, or None."""
        found = [
            (version, path)
            for path in self.root.glob(layout.CATALOG_GLOB)
            if (version := layout.catalog_version(path.name)) is not None and series.contains(version)
        ]
        return max(found, key=lambda entry: entry[0]) if found else None

    def next_catalog_version(self, series: SemVerSeries) -> SemVer:
        """Return the next version of the catalog series: `0.1` first for major 0, then one minor higher."""
        return series.next(layout.catalog_version(path.name) for path in self.root.glob(layout.CATALOG_GLOB))

    def paths_to_write(self, collection: PlannedCollection, output_format: str) -> list[Path]:
        """Return the Collection JSON and the Item files a build writes for a Collection in this format."""
        output = self.output(collection)
        paths = [output.collection_path]
        if output_format == "parquet":
            paths.append(output.parquet_path(collection.naming.id))
        elif output_format == "json":
            paths.extend(output.item_path(item.id) for item in (*collection.metadata_items, *collection.items))
        return paths

    @staticmethod
    def _versions(directory: Path) -> list[SemVer | None]:
        return [layout.collection_version(path.name) for path in directory.glob(layout.COLLECTION_GLOB)]
