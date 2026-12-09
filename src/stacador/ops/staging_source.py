"""Stage S3 catalog inputs in a local workspace while retaining their source identities."""

import logging
from dataclasses import replace
from pathlib import Path, PurePosixPath

from botocore.client import BaseClient

from stacador.constants import CONFIG_FILENAMES
from stacador.ops.configs.catalog import CatalogConfig, Location
from stacador.utils.paths import has_unsafe_segment, is_gdb
from stacador.utils.s3 import download_file, list_keys

LOGGER = logging.getLogger("stacador.ops.staging_source")


def _requires_local_content(path: PurePosixPath) -> bool:
    """Return whether the local planner must read an object's contents."""
    if any(is_gdb(part) for part in path.parts[:-1]):
        return False
    return path.name in CONFIG_FILENAMES


class S3InputStager:
    """Copy S3 input roots into a workspace, remembering the `s3://` object behind each staged file."""

    def __init__(self, workspace: Path, client: BaseClient) -> None:
        """Stage under `workspace`, one numbered folder per root."""
        self.workspace = workspace
        self.client = client
        self.source_hrefs: dict[Path, str] = {}
        self._staged: dict[str, Location] = {}

    def stage(self, location: Location) -> Location:
        """Return the workspace copy of an S3 location, copying it on first use, or return a local location as is."""
        if not location.is_s3:
            return location
        if location.value in self._staged:
            return self._staged[location.value]
        LOGGER.info("Listing recursive: %s", location.entry or location.value)

        prefix = location.key.rstrip("/") + "/" if location.key else ""
        root_parts = PurePosixPath(location.key.rstrip("/")).parts
        local_root = self.workspace / "inputs" / f"{len(self._staged):04d}" / Path(*root_parts)
        copied_files = 0
        for object_key in list_keys(self.client, location.bucket, prefix):
            if object_key.startswith(prefix) and self._stage_object(location, prefix, local_root, object_key):
                copied_files += 1
        if copied_files == 0:
            raise FileNotFoundError(f"No objects found under s3://{location.bucket}/{prefix}")
        staged_location = Location(str(local_root), location.base_directory)
        self._staged[location.value] = staged_location
        return staged_location

    def _stage_object(self, location: Location, prefix: str, local_root: Path, object_key: str) -> bool:
        """Copy one object, or leave an empty placeholder when the planner never reads it, and return whether it was staged."""
        relative_key = object_key[len(prefix) :]
        relative_path = PurePosixPath(relative_key)
        if not relative_key or relative_key.endswith("/"):
            return False
        if relative_path.is_absolute() or has_unsafe_segment(relative_path.parts):
            raise ValueError(f"Unsafe S3 object path under {prefix}: {object_key}")
        local_path = local_root.joinpath(*relative_path.parts)
        if _requires_local_content(relative_path):
            download_file(self.client, location.bucket, object_key, local_path)
        else:
            local_path.parent.mkdir(parents=True, exist_ok=True)
            local_path.touch()
        self.source_hrefs[local_path.resolve()] = f"s3://{location.bucket}/{object_key}"
        for index, part in enumerate(relative_path.parts[:-1]):
            if is_gdb(part):
                gdb_relative = PurePosixPath(*relative_path.parts[: index + 1])
                gdb_path = local_root.joinpath(*gdb_relative.parts)
                self.source_hrefs[gdb_path.resolve()] = f"s3://{location.bucket}/{prefix}{gdb_relative.as_posix()}"
        return True


def stage_catalog(
    catalog: CatalogConfig,
    workspace: Path,
    client: BaseClient,
    *,
    stage_output: bool = True,
) -> tuple[CatalogConfig, dict[Path, str], Path | None]:
    """Download S3 roots into a temporary workspace, and give an S3 output a local folder unless stage_output is False."""
    stager = S3InputStager(workspace, client)

    solo_roots = tuple(stager.stage(location) for location in catalog.collection_solo_roots)
    collection_groups = tuple(
        replace(
            group,
            roots=tuple(replace(stager.stage(root), entry=root.entry) for root in group.roots),
        )
        for group in catalog.collection_groups
    )

    output_directory: Path | None = None
    output = catalog.output
    if output.is_s3 and stage_output:
        output_directory = workspace / "output"
        output_directory.mkdir(parents=True, exist_ok=True)
        output = Location(str(output_directory), catalog.base_directory)

    staged_catalog = replace(
        catalog,
        catalog_file=workspace / "catalog.yaml" if isinstance(catalog.catalog_file, str) else catalog.catalog_file,
        collection_solo_roots=solo_roots,
        collection_groups=collection_groups,
        output=output,
    )
    return staged_catalog, stager.source_hrefs, output_directory
