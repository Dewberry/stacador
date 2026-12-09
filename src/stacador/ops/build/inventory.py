"""List the files and folders a collection owns, including ZIP members and GeoPackage or geodatabase layers."""

import logging
import zipfile
from collections.abc import Iterable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from stacador.constants import CONFIG_FILENAMES
from stacador.ops.build.paths import local_asset_href
from stacador.ops.configs.collection import CollectionConfig
from stacador.ops.configs.rules import PathPattern
from stacador.ops.datafiles.sidecars import sidecar_candidates
from stacador.ops.provenance import SourceProvenance
from stacador.utils.gis import vector_layers
from stacador.utils.paths import has_unsafe_segment, is_gdb
from stacador.utils.s3 import open_source

LOGGER = logging.getLogger("stacador.build.inventory")
VECTOR_SUFFIXES = {".shp", ".geojson", ".fgb", ".kml", ".gml", ".tab", ".sqlite"}


def record_unreadable(records: list[dict[str, str]], path: str, error: Exception, *, layer: bool = False) -> None:
    """Record a failed GIS dataset or layer read once."""
    kind = "layer" if layer else "dataset"
    if any(record["path"] == path and record["kind"] == kind for record in records):
        return
    message = f"Could not read GIS {kind}: {type(error).__name__}: {error}"
    records.append({"path": path, "message": message, "kind": kind})


@dataclass
class CollectionFiles:
    """The files and folders one collection owns, and the GIS datasets that could not be read.

    Paths are relative to the collection root and use `/`. Files inside ZIP archives and layers of
    GeoPackages and file geodatabases are listed as virtual paths below the container.

    Attributes:
        files: Every owned file, sorted.
        directories: Every owned folder, sorted, including `.` for the root.
        unreadable: One record per dataset or layer GDAL could not open, with `path`, `message`, and `kind`.
        root: The local collection folder, for checking that a listed file is a real file.
        child_prefixes: Folder prefixes, ending in `/`, of ChildCollection packages, which are not this collection's.
        owned: The files that a rule, an asset href, or a sidecar has claimed so far.
    """

    files: Sequence[str]
    directories: Sequence[str]
    unreadable: list[dict[str, str]] = field(default_factory=list)
    root: Path = field(default_factory=Path)
    child_prefixes: Sequence[str] = ()
    owned: set[str] = field(default_factory=set)

    def claim(self, paths: Iterable[str]) -> None:
        """Mark files as accounted for, so they are not reported as untracked."""
        self.owned.update(paths)

    def untracked(self) -> list[dict[str, str]]:
        """Return a record for each file that nothing claimed, leaving out sidecars of claimed files and child collections."""
        owned_containers = {
            parent.as_posix()
            for owned in self.owned
            for parent in PurePosixPath(owned).parents
            if parent.as_posix() != "."
        }
        sidecars = {candidate.casefold() for owned in self.owned for candidate in sidecar_candidates(owned)}
        untracked = []
        for path in self.files:
            if not (self.root / path).is_file() or path in self.owned or path in owned_containers:
                continue
            if path.casefold() in sidecars:
                continue
            if any(path.startswith(child_root) for child_root in self.child_prefixes):
                continue
            untracked.append({"path": path, "message": "File not matched by collection.csv"})
        return untracked

    def href_index(self, paths: Iterable[str], provenance: SourceProvenance) -> dict[str, str]:
        """Map the staged and the published asset href of each path back to the path."""
        index: dict[str, str] = {}
        for path in paths:
            href = local_asset_href(self.root, path)
            index[href] = path
            index[provenance.published_href(href)] = path
        return index

    def nested_archives(self) -> list[str]:
        """Return the ZIP archives found inside other ZIP archives."""
        return [path for path in self.files if ".zip/" in path.casefold() and path.casefold().endswith(".zip")]

    def match(self, pattern: PathPattern, *, files_only: bool = False) -> Sequence[str]:
        """Return the paths a pattern matches: folders if it ends in `/`, else files.

        Args:
            pattern: The collection.csv path pattern.
            files_only: Ignore folders, so `.` and patterns ending in `/` match nothing.
        """
        directories = () if files_only else self.directories
        if pattern.pattern == ".":
            return (".",) if "." in directories else ()
        if pattern.pattern.endswith("/"):
            return tuple(path for path in directories if path != "." and pattern.matches(path, is_directory=True))
        return tuple(path for path in self.files if pattern.matches(path))

    def match_dataset(self, pattern: PathPattern) -> Sequence[str]:
        """Return what a geometry source pattern names: its files, plus `.gdb` folders when it has no trailing `/`."""
        paths = self.match(pattern)
        if pattern.pattern.endswith("/"):
            return paths
        directory_pattern = PathPattern(pattern.pattern + "/")
        geodatabases = (
            path for path in self.directories if is_gdb(path) and directory_pattern.matches(path, is_directory=True)
        )
        return tuple(sorted({*paths, *geodatabases}))

    def unreadable_under(self, pattern: str) -> list[str]:
        """Return the unreadable dataset paths that contain a pattern, such as a `.gdb` above a layer pattern."""
        return [record["path"] for record in self.unreadable if pattern.startswith(record["path"] + "/")]

    def record_unreadable(self, path: str, error: Exception, *, layer: bool = False) -> None:
        """Record a failed dataset or layer read once."""
        record_unreadable(self.unreadable, path, error, layer=layer)


def inventory(
    root: Path, config: CollectionConfig, child_prefixes: Sequence[str], provenance: SourceProvenance
) -> CollectionFiles:
    """List the files and folders this collection owns, and the vector files GDAL cannot open."""
    unreadable_gis: list[dict[str, str]] = []
    files, directories = inventory_paths(root, unreadable_gis, provenance)
    files, directories = apply_exclusions(config, files, directories)

    def in_child(path: str) -> bool:
        return any(path.startswith(prefix) for prefix in child_prefixes)

    unreadable_gis[:] = [
        record
        for record in unreadable_gis
        if (record["path"] in files or record["path"] in directories) and not in_child(record["path"])
    ]
    for path in files:
        if PurePosixPath(path).suffix.casefold() in VECTOR_SUFFIXES and not in_child(path):
            try:
                vector_layers(provenance.read_location(root / path))
            except Exception as error:
                record_unreadable(unreadable_gis, path, error)
    return CollectionFiles(files, directories, unreadable_gis, root, child_prefixes)


def inventory_paths(
    collection_root: Path,
    unreadable_gis: list[dict[str, str]] | None = None,
    remote_sources: SourceProvenance | None = None,
) -> tuple[Sequence[str], Sequence[str]]:
    """List relative file and directory paths without following directory symlinks."""
    return _Scan(collection_root, [] if unreadable_gis is None else unreadable_gis, remote_sources).walk()


class _Scan:
    """One walk of a collection root that collects its files and folders, with ZIP members and dataset layers inside them."""

    def __init__(self, root: Path, unreadable: list[dict[str, str]], provenance: SourceProvenance | None) -> None:
        """Start empty. Datasets GDAL cannot open are recorded in `unreadable`."""
        self.root = root
        self.unreadable = unreadable
        self.provenance = provenance
        self.files: set[str] = set()
        self.directories: set[str] = {"."}

    def walk(self) -> tuple[Sequence[str], Sequence[str]]:
        """Return the sorted files and folders below the root."""
        for path in sorted(self.root.rglob("*")):
            relative = path.relative_to(self.root).as_posix()
            if path.is_dir() and not path.is_symlink():
                self._add_directory(path, relative)
            elif path.is_file() and path.name not in CONFIG_FILENAMES:
                self._add_file(path, relative)
        return tuple(sorted(self.files)), tuple(sorted(self.directories))

    def _add_directory(self, path: Path, relative: str) -> None:
        self.directories.add(relative)
        if is_gdb(path.name):
            self.files.update(self._layers(path, relative))

    def _add_file(self, path: Path, relative: str) -> None:
        if any(is_gdb(part) for part in PurePosixPath(relative).parts[:-1]):
            return  # A geodatabase's own files are not listed. Its layers are.
        self.files.add(relative)
        suffix = path.suffix.casefold()
        if suffix == ".gpkg":
            self.files.update(self._layers(path, relative))
        elif suffix == ".zip":
            self._add_zip_members(path, relative)

    def _layers(self, dataset: Path, relative: str) -> list[str]:
        """Return a dataset's layers as virtual paths below it, or record the dataset as unreadable and return none."""
        try:
            source = self.provenance.read_location(dataset) if self.provenance else dataset
            return [f"{relative}/{layer}" for layer in vector_layers(source)]
        except Exception as error:
            record_unreadable(self.unreadable, relative, error)
            return []

    def _add_zip_members(self, archive_path: Path, relative_archive: str) -> None:
        """Inventory the safe files inside a ZIP archive without extracting it."""
        LOGGER.debug("Reading ZIP member list: %s", archive_path)
        geodatabases: set[str] = set()
        try:
            with ExitStack() as stack:
                source = self.provenance.read_location(archive_path) if self.provenance else archive_path
                stream = stack.enter_context(open_source(source, self.provenance.client if self.provenance else None))
                archive = stack.enter_context(zipfile.ZipFile(stream))
                for entry in archive.infolist():
                    self._add_zip_entry(entry, archive_path, relative_archive, geodatabases)
            for geodatabase in sorted(geodatabases):
                self.files.update(self._layers(self.root / geodatabase, geodatabase))
        except (OSError, zipfile.BadZipFile) as error:
            raise ValueError(f"Cannot inventory ZIP {relative_archive}: {error}") from error

    def _add_zip_entry(
        self, entry: zipfile.ZipInfo, archive_path: Path, relative_archive: str, geodatabases: set[str]
    ) -> None:
        """Add one archive entry as a virtual file or folder, noting the geodatabase folders it passes through."""
        member = entry.filename.replace("\\", "/").rstrip("/")
        if not member:
            return
        member_path = PurePosixPath(member)
        if member_path.is_absolute() or has_unsafe_segment(member_path.parts):
            raise ValueError(f"Unsafe ZIP member path {entry.filename!r} in {archive_path}")
        virtual_path = f"{relative_archive}/{member}"
        folder = PurePosixPath(relative_archive)
        for part in member_path.parts[:-1]:
            folder /= part
            if is_gdb(part):
                self.directories.add(folder.as_posix())
                geodatabases.add(folder.as_posix())
        if entry.is_dir():
            self.directories.add(virtual_path)
            if is_gdb(member_path.name):
                geodatabases.add(virtual_path)
        elif any(is_gdb(part) for part in member_path.parts[:-1]):
            return  # A geodatabase's own files are not listed. Its layers are.
        elif is_gdb(member_path.name):
            self.directories.add(virtual_path)
        else:
            self.files.add(virtual_path)
            self._add_parent_directories(virtual_path, relative_archive)

    def _add_parent_directories(self, virtual_path: str, relative_archive: str) -> None:
        """Add every folder between a member and its archive."""
        folder = PurePosixPath(virtual_path).parent
        while folder.as_posix() not in {relative_archive, "."}:
            self.directories.add(folder.as_posix())
            folder = folder.parent


def apply_exclusions(
    config: CollectionConfig,
    files: Sequence[str],
    directories: Sequence[str],
) -> tuple[Sequence[str], Sequence[str]]:
    """Remove paths matched by CSV EXCLUDE rules."""
    patterns = [rule.path for rule in config.exclusions]
    kept_directories = tuple(path for path in directories if path == "." or not _is_excluded(path, True, patterns))
    kept_files = tuple(path for path in files if not _is_excluded(path, False, patterns))
    return kept_files, kept_directories


def _is_excluded(path: str, is_directory: bool, patterns: Sequence[PathPattern]) -> bool:
    """Check complete paths and excluded directory ancestors."""
    components = path.rstrip("/").split("/")
    ancestors = ["/".join(components[:index]) for index in range(1, len(components) + 1)]
    for path_pattern in patterns:
        if path_pattern.matches(path, is_directory=is_directory):
            return True
        pattern = path_pattern.pattern
        directory_pattern = pattern.removesuffix("/**")
        if pattern.endswith("/") or pattern.endswith("/**"):
            directory_matcher = PathPattern(directory_pattern.rstrip("/") + "/")
            if any(directory_matcher.matches(ancestor, is_directory=True) for ancestor in ancestors):
                return True
    return False
