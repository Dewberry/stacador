"""Stage S3 catalog inputs for local planning and publish generated outputs."""

import csv
import io
import logging
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from botocore.client import BaseClient

from stacador.constants import COLLECTION_CSV_COLUMNS
from stacador.ops.configs.catalog import CatalogConfig, Location, resolve_s3_reference
from stacador.ops.provenance import rewrite_source_hrefs as rewrite_source_hrefs
from stacador.stac import layout
from stacador.stac.collections import Collection
from stacador.stac.navigation import newest_collection, update_parent_links
from stacador.stac.published import is_parquet_link
from stacador.stac.serialize import serialize_json
from stacador.utils.paths import bucket, resolve_href, s3_key
from stacador.utils.s3 import download_file, list_keys, read_bytes
from stacador.utils.schema import json_object
from stacador.utils.store import timestamp

LOGGER = logging.getLogger("stacador.build.s3_output")


@dataclass(frozen=True)
class ParentUpdate:
    """A conditional rewrite of a published parent Collection: the ETag it was read at, and its old and new bodies."""

    etag: str
    previous: bytes
    body: bytes


class S3Outputs:
    """An S3 output location and the local folder that mirrors it while a build runs."""

    def __init__(self, client: BaseClient, remote: Location, local: Path) -> None:
        """Keep the client, the `s3://` output, and the local folder the build writes into."""
        self.client = client
        self.remote = remote
        self.local = local

    def fetch(self, folders: Iterable[Path], root_file: str) -> None:
        """Fetch each output folder's Collection JSON, plus the versioned catalogs and the stable root, one flat listing per folder."""
        folders = sorted(set(folders))
        LOGGER.info("Listing %d output folders under %s", len(folders), self.remote.entry or self.remote.value)
        root = self.remote.key.rstrip("/")
        for folder in folders:
            parts = [part for part in (root, "" if folder == Path(".") else folder.as_posix()) if part]
            prefix = "/".join(parts) + "/" if parts else ""
            for key in list_keys(self.client, self.remote.bucket, prefix, flat=True):
                name = key[len(prefix) :]
                if (
                    name
                    and "/" not in name
                    and (
                        layout.collection_version(name)
                        or (folder == Path(".") and layout.catalog_version(name))
                        or (folder / name).as_posix() == root_file
                    )
                ):
                    download_file(self.client, self.remote.bucket, key, self.local / folder / name)

    def publish(self, collection_paths: Sequence[Path], generated: set[Path], root_file: str) -> None:
        """Upload the generated files, point the published parent Collections at the new versions, then replace the root.

        The parents are read before the upload and written after it, each only if it is unchanged since it was read.
        The stable root goes up as a temporary object and is copied over the old one last.
        """
        parent_updates = self.prepare_parent_updates(collection_paths, generated)
        root_relative = Path(root_file)
        for relative in sorted(generated - {root_relative}):
            self.client.upload_file(str(self.local / relative), self.remote.bucket, self._key(relative))
        self.apply_parent_updates(parent_updates)
        if root_relative in generated:
            final = self._key(root_relative)
            temporary = str(
                PurePosixPath(final).with_name(
                    f"{PurePosixPath(final).stem}.tmp-{timestamp(datetime.now(timezone.utc))}.json"
                )
            )
            self.client.upload_file(str(self.local / root_relative), self.remote.bucket, temporary)
            self.client.copy({"Bucket": self.remote.bucket, "Key": temporary}, self.remote.bucket, final)
            self.client.delete_object(Bucket=self.remote.bucket, Key=temporary)

    def _key(self, relative: Path) -> str:
        """Return the S3 key of a path below the output root."""
        prefix = self.remote.key.rstrip("/")
        return f"{prefix}/{relative.as_posix()}" if prefix else relative.as_posix()

    def prepare_parent_updates(self, collection_paths: Sequence[Path], generated: set[Path]) -> dict[str, ParentUpdate]:
        """Prepare conditional updates to existing immediate parent Collection links."""
        grouped: dict[Path, list[Path]] = {}
        for path in collection_paths:
            parent_directory = path.parent.parent
            grouped.setdefault(parent_directory, []).append(path)
        updates = {}
        # A parent written by this build is edited in the workspace, and a published one is queued for a conditional put.
        for parent_directory, children in grouped.items():
            parent_path = newest_collection((self.local / parent_directory).glob(layout.COLLECTION_GLOB))
            if parent_path is None:
                continue
            relative_parent = parent_path.relative_to(self.local)
            parent_key = "/".join(part for part in (self.remote.key.rstrip("/"), relative_parent.as_posix()) if part)
            parent, etag, previous_body = self._read_parent(parent_path, parent_key, relative_parent in generated)
            changed = update_parent_links(parent, children, parent_key, add_missing=etag is None)
            if changed:
                body = serialize_json(parent.to_dict())
                if etag is None:
                    parent_path.write_bytes(body)
                else:
                    updates[parent_key] = ParentUpdate(etag, previous_body, body)
        return updates

    def _read_parent(self, parent_path: Path, parent_key: str, generated: bool) -> tuple[Collection, str | None, bytes]:
        """Read a parent Collection from the workspace when this build wrote it, else from S3 with its ETag."""
        if generated:
            return Collection.from_dict(json_object(parent_path.read_bytes(), parent_path)), None, b""
        response = self.client.get_object(Bucket=self.remote.bucket, Key=parent_key)
        with response["Body"] as body:
            previous_body = body.read()
        etag = response.get("ETag")
        if not etag:
            raise ValueError(f"Parent collection {parent_key} has no ETag for a conditional update")
        return (
            Collection.from_dict(json_object(previous_body, f"s3://{self.remote.bucket}/{parent_key}")),
            etag,
            previous_body,
        )

    def apply_parent_updates(self, updates: dict[str, ParentUpdate]) -> None:
        """Publish parent links conditionally and restore earlier updates after an error."""
        bucket_name = self.remote.bucket
        applied: list[tuple[str, bytes, str]] = []
        try:
            for key, update in updates.items():
                label = "catalog" if PurePosixPath(key).name == "catalog.json" else "parent collection"
                LOGGER.info("Updating %s: s3://%s/%s", label, bucket_name, key)
                response = self.client.put_object(Bucket=bucket_name, Key=key, Body=update.body, IfMatch=update.etag)
                applied.append((key, update.previous, response["ETag"]))
        except BaseException:
            for key, previous_body, etag in reversed(applied):
                try:
                    self.client.put_object(Bucket=bucket_name, Key=key, Body=previous_body, IfMatch=etag)
                except Exception:
                    LOGGER.exception("Could not restore parent collection s3://%s/%s", bucket_name, key)
            raise


def _collection_csvs(client: BaseClient, root: Location) -> Iterator[tuple[str, bytes]]:
    """Yield each collection.csv a root holds: its own when it has one, else every one found by a recursive listing."""
    prefix = root.key.rstrip("/") + "/" if root.key else ""
    try:
        yield f"{prefix}collection.csv", read_bytes(client, root.bucket, f"{prefix}collection.csv")
        return
    except FileNotFoundError:
        LOGGER.info("Listing recursive: %s", root.entry or root.value)
    for key in list_keys(client, root.bucket, prefix):
        if key.endswith("/collection.csv"):
            yield key, read_bytes(client, root.bucket, key)


def unselected_prebuilt_dependencies(
    catalog: CatalogConfig, selected_catalog: CatalogConfig, client: BaseClient
) -> set[str]:
    """Find the files that PrebuiltCollections in unselected same-bucket roots read, so a build never overwrites them."""
    if not catalog.output.is_s3:
        return set()
    selected = {root.value.rstrip("/") for root in selected_catalog.collection_roots}
    sources: set[str] = set()
    for root in catalog.collection_roots:
        if not root.is_s3 or root.bucket != catalog.output.bucket or root.value.rstrip("/") in selected:
            continue
        for key, content in _collection_csvs(client, root):
            source_csv = Location(f"s3://{root.bucket}/{key}", catalog.base_directory)
            for source in _prebuilt_collection_hrefs(content, source_csv, catalog.output.bucket):
                sources.add(source)
                sources.update(_item_hrefs(client, catalog.output.bucket, source))
    return sources


def _prebuilt_collection_hrefs(content: bytes, source_csv: Location, output_bucket: str) -> Iterator[str]:
    """Yield the S3 hrefs of the PrebuiltCollection rows of a collection.csv that lie in the output bucket."""
    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
    if tuple(reader.fieldnames or ()) != COLLECTION_CSV_COLUMNS:
        raise ValueError(f"Cannot inspect prebuilt sources in invalid collection CSV: {source_csv.value}")
    for row in reader:
        if (row.get("ruleset") or "").strip().casefold() != "prebuiltcollection":
            continue
        source = resolve_s3_reference((row.get("path") or "").strip(), source_csv)
        if bucket(source) == output_bucket:
            yield source


def _item_hrefs(client: BaseClient, output_bucket: str, source: str) -> list[str]:
    """Return the hrefs of the Item documents and Parquet file a PrebuiltCollection links."""
    document = json_object(read_bytes(client, output_bucket, s3_key(source)), source)
    if not isinstance(document.get("links"), list):
        raise ValueError(f"Cannot inspect PrebuiltCollection links: {source}")
    return [
        resolve_href(source, link["href"])
        for link in document["links"]
        if isinstance(link, dict)
        and isinstance(link.get("href"), str)
        and (link.get("rel") == "item" or is_parquet_link(link))
    ]
