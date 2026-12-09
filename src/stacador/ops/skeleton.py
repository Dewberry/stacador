"""Find a configured Collection's document in the catalog skeleton (local, S3, or GitHub)."""

import io
import json
import logging
import posixpath
import stat
import zipfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any, Protocol, Self
from urllib.error import URLError
from urllib.parse import quote as quote_url
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import yaml
from botocore.client import BaseClient

from stacador.constants import GITHUB_URL, HTTP_TIMEOUT_SECONDS, HTTP_USER_AGENT
from stacador.ops.configs.catalog import CatalogConfig, GitHubCatalogSkeletonSource, Location
from stacador.utils.naming import is_version_folder, relative_output_prefix
from stacador.utils.paths import is_s3
from stacador.utils.store import Store

LOGGER = logging.getLogger(__name__)
ZIP_EXTERNAL_MODE_SHIFT = 16
ZIP_EXTERNAL_MODE_MASK = 0xFFFF
_GITHUB_CHECKOUTS: dict[tuple[str, str, str], Path] = {}
_GITHUB_TEMP_DIRS: list[TemporaryDirectory[str]] = []
_GITHUB_CHECKOUT_LOCK = Lock()


class SkeletonSource(Protocol):
    """Where a catalog skeleton is kept. An adapter reads one JSON document from a folder of it."""

    def read(self, folder: str, kind: str) -> bytes | None:
        """Return the one `<kind>*.json` directly in a skeleton folder, or None when there is none.

        Raises:
            ValueError: The folder holds more than one match, or cannot be listed.
        """


class StoreSkeletonSource:
    """A skeleton in a local folder or under an S3 prefix."""

    def __init__(self, location: Location, store: Store) -> None:
        """Keep the skeleton's root and the store that reads it."""
        self.location = location
        self.store = store

    def _directory(self, folder: str) -> str:
        """Return the URL of one skeleton folder."""
        if not self.location.is_s3:
            return "file://" + (self.location.local_path / Path(*PurePosixPath(folder).parts)).as_posix()
        parts = [part for part in (self.location.key.rstrip("/"), folder.rstrip("/")) if part]
        return f"s3://{self.location.bucket}/" + "/".join(parts) + ("/" if parts else "")

    def read(self, folder: str, kind: str) -> bytes | None:
        """Read the one `<kind>*.json` directly in a skeleton folder."""
        directory = self._directory(folder)
        matches = sorted(
            url
            for url in self.store.list_dir(directory)
            if posixpath.basename(url).startswith(kind) and url.endswith(".json")
        )
        if not matches:
            return None
        if len(matches) > 1:
            raise ValueError(f"Expected one {kind} JSON in skeleton directory {directory}")
        LOGGER.debug("Reading %s skeleton: %s", kind, matches[0])
        return self.store.read(matches[0])


class GitHubSkeletonSource:
    """A downloaded GitHub source subtree, cached locally for the current process."""

    def __init__(self, source: GitHubCatalogSkeletonSource) -> None:
        """Keep the repository, reference, and subfolder."""
        self.source = source

    def read(self, folder: str, kind: str) -> bytes | None:
        """Read the one `<kind>*.json` directly in a skeleton folder of the downloaded source."""
        root = self._checkout()
        directory = root / Path(*PurePosixPath(folder).parts)
        if not directory.is_dir():
            return None
        matches = sorted(
            path for path in directory.iterdir() if path.name.startswith(kind) and path.name.endswith(".json")
        )
        if not matches:
            return None
        if len(matches) > 1:
            raise ValueError(f"Expected one {kind} JSON in GitHub skeleton directory {directory}")
        LOGGER.debug("Reading GitHub %s skeleton: %s", kind, matches[0])
        return matches[0].read_bytes()

    def _owner_and_name(self) -> tuple[str, str]:
        """Return the repository's owner and name, from `owner/name` or its GitHub URL."""
        repository = self.source.repository.rstrip("/")
        if repository.startswith(GITHUB_URL):
            repository = repository.removeprefix(GITHUB_URL)
        repository = repository.removesuffix(".git")
        parts = repository.split("/")
        if len(parts) != 2 or any(not part for part in parts):
            raise ValueError("GitHub skeleton repository must identify an owner and repository")
        return parts[0], parts[1]

    def _checkout(self) -> Path:
        """Download and safely extract this source subtree once for later Collection reads."""
        ref = self.source.commit or self.source.branch
        key = (self.source.repository, ref, self.source.subdirectory)
        with _GITHUB_CHECKOUT_LOCK:
            if root := _GITHUB_CHECKOUTS.get(key):
                return root
            owner, name = self._owner_and_name()
            url = f"https://codeload.github.com/{owner}/{name}/zip/{quote_url(ref, safe='')}"
            temp = TemporaryDirectory(prefix="stacador-skeleton-")
            try:
                request = Request(url, headers={"User-Agent": HTTP_USER_AGENT})
                with urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                    archive = zipfile.ZipFile(io.BytesIO(response.read()))
                self._extract_subtree(archive, Path(temp.name))
            except (OSError, URLError, zipfile.BadZipFile) as error:
                temp.cleanup()
                raise ValueError(f"Could not download GitHub skeleton {owner}/{name} at {ref}: {error}") from error
            root = Path(temp.name, self.source.subdirectory)
            if not root.is_dir():
                temp.cleanup()
                raise ValueError(f"GitHub skeleton subdirectory not found at {ref}: {self.source.subdirectory}")
            _GITHUB_TEMP_DIRS.append(temp)
            _GITHUB_CHECKOUTS[key] = root
            LOGGER.debug("Downloaded GitHub skeleton %s at %s: %s", self.source.repository, ref, root)
            return root

    def _extract_subtree(self, archive: zipfile.ZipFile, destination: Path) -> None:
        """Extract only the configured subtree while rejecting unsafe or linked archive entries."""
        subdirectory = PurePosixPath(self.source.subdirectory)
        for entry in archive.infolist():
            archive_path = PurePosixPath(entry.filename)
            if len(archive_path.parts) < 2:
                continue
            relative = PurePosixPath(*archive_path.parts[1:])
            if not relative.is_relative_to(subdirectory) or any(part in {"", ".", ".."} for part in relative.parts):
                continue
            mode = (entry.external_attr >> ZIP_EXTERNAL_MODE_SHIFT) & ZIP_EXTERNAL_MODE_MASK
            if stat.S_ISLNK(mode):
                raise ValueError(f"GitHub skeleton archive contains a symbolic link: {entry.filename}")
            target = destination / Path(*relative.parts)
            if entry.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(entry))


def skeleton_source(source: Location | GitHubCatalogSkeletonSource, client: BaseClient) -> SkeletonSource:
    """Return the adapter that reads the configured kind of skeleton."""
    if isinstance(source, GitHubCatalogSkeletonSource):
        return GitHubSkeletonSource(source)
    return StoreSkeletonSource(source, Store(client))


class Skeleton:
    """A catalog skeleton: predefined Collection and Catalog documents that supply IDs, descriptions, and paths."""

    def __init__(self, source: SkeletonSource) -> None:
        """Read documents through the adapter for where the skeleton is kept."""
        self.source = source

    @classmethod
    def from_catalog(cls, catalog: CatalogConfig, client: BaseClient) -> Self | None:
        """Return the catalog's skeleton, or None when catalog.yaml names none."""
        if catalog.skeleton is None:
            return None
        return cls(skeleton_source(catalog.skeleton.source, client))

    def collection(self, folders: Sequence[str], config_source: str | Path) -> tuple[dict[str, Any], str]:
        """Return the first skeleton Collection document found for any candidate folder, and its skeleton path.

        Args:
            folders: Candidate folders, most specific first. Each is tried below `stac-example/` and then as is.
            config_source: Where the package's collection.csv was read from, for the error message.

        Raises:
            ValueError: No folder holds a Collection, or the document found is not a valid Collection with a
                description.
        """
        for folder in folders:
            for skeleton_path in _candidate_paths(folder):
                content = self.source.read(skeleton_path, "collection")
                if content is None:
                    continue
                try:
                    document = json.loads(content)
                except json.JSONDecodeError as error:
                    raise ValueError(f"Invalid collection skeleton JSON at {skeleton_path}: {error}") from error
                if not isinstance(document, dict) or document.get("type") != "Collection":
                    raise ValueError(f"Collection skeleton document is not a Collection: {skeleton_path}")
                description = document.get("description")
                if not isinstance(description, str) or not description.strip():
                    raise ValueError(f"Collection skeleton has no description: {skeleton_path}")
                return document, skeleton_path.removeprefix("stac-example/")
        raise ValueError(
            f"No collection skeleton description found for {str(config_source).removesuffix('collection.csv')}"
        )

    def catalog(self) -> dict[str, Any]:
        """Return the skeleton's root catalog: the one catalog*.json in stac-example/, else at the skeleton root."""
        for directory in ("stac-example", ""):
            content = self.source.read(directory, "catalog")
            if content is not None:
                document = json.loads(content)
                if not isinstance(document, dict) or document.get("type") != "Catalog":
                    raise ValueError(f"Skeleton catalog in {directory or 'the skeleton root'} is not a Catalog")
                return document
        raise ValueError("Expected one catalog*.json in the skeleton's stac-example/ or root, found none")


class _CandidateFolders:
    """The skeleton folders a package might be described in, most specific first and without repeats."""

    def __init__(self) -> None:
        """Start with no folders."""
        self.folders: list[str] = []

    def add(self, value: str) -> None:
        """Add a folder, without a trailing version folder such as `v2`."""
        path = PurePosixPath(value)
        parts = path.parts[:-1] if path.parts and is_version_folder(path.parts[-1]) else path.parts
        candidate = PurePosixPath(*parts).as_posix()
        if candidate not in {"", "."} and candidate not in self.folders:
            self.folders.append(candidate)


def _candidate_folders(
    catalog: CatalogConfig,
    collection_root: Path,
    group_name: str | None,
    config_source: str | Path,
    published_output: Location,
) -> list[str]:
    """List the skeleton folders to try for a package, from its group, out_prefix, S3 path, and input root."""
    candidates = _CandidateFolders()
    if group_name is not None:
        candidates.add(group_name)
    config_path = collection_root / "collection-config.yaml"
    if config_path.is_file():
        settings = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if isinstance(settings, dict) and isinstance(settings.get("out_prefix"), str):
            candidates.add(relative_output_prefix(settings["out_prefix"], published_output))
    if is_s3(config_source):
        candidates.add(urlsplit(config_source).path.lstrip("/").removesuffix("/collection.csv"))
    try:
        candidates.add(collection_root.relative_to(catalog.base_directory).as_posix())
    except ValueError:
        pass
    for location in catalog.collection_roots:
        _add_root_candidates(candidates, collection_root, location)
    return candidates.folders


def _add_root_candidates(candidates: _CandidateFolders, collection_root: Path, location: Location) -> None:
    """Add the folder names a configured root gives a package: its path below the root, else the root's own path."""
    try:
        relative_root = collection_root.relative_to(location.local_path)
    except ValueError:
        return
    if relative_root.as_posix() != ".":
        candidates.add(relative_root.as_posix())
        return
    logical_path = PurePosixPath(location.value.replace("\\", "/"))
    if logical_path.is_absolute():
        logical_parts = logical_path.parts[1:]
        for start in range(len(logical_parts)):
            candidates.add(PurePosixPath(*logical_parts[start:]).as_posix())
    else:
        candidates.add(logical_path.as_posix())


def find_skeleton(
    catalog: CatalogConfig,
    collection_root: Path,
    group_name: str | None,
    config_source: str | Path,
    published_output: Location,
    client: BaseClient,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return the skeleton Collection document and its skeleton path, or (None, None) without a skeleton.

    `config_source` is where the package's collection.csv was read from: an s3:// URI or a local path.
    """
    skeleton = Skeleton.from_catalog(catalog, client)
    if skeleton is None:
        return None, None
    folders = _candidate_folders(catalog, collection_root, group_name, config_source, published_output)
    return skeleton.collection(folders, config_source)


def find_skeleton_catalog(catalog: CatalogConfig, client: BaseClient) -> dict[str, Any]:
    """Return the skeleton's root catalog: the one catalog*.json in stac-example/, else at the skeleton root."""
    skeleton = Skeleton.from_catalog(catalog, client)
    if skeleton is None:
        raise ValueError("No skeleton is configured")
    return skeleton.catalog()


def _candidate_paths(collection_path: str) -> tuple[str, ...]:
    """Try both a metadata examples root and its conventional stac-example child."""
    if collection_path.startswith("stac-example/"):
        return (collection_path,)
    return (f"stac-example/{collection_path}", collection_path)
