"""Read, list, write, and copy local files and S3 objects addressed by normalized s3:// or file:// URLs."""

import base64
import hashlib
import shutil
import threading
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from urllib.request import url2pathname

from botocore.client import BaseClient
from botocore.exceptions import ClientError

from stacador.constants import S3_MISSING_OBJECT_CODES, S3_MISSING_TARGET_CODES
from stacador.utils.paths import is_s3, s3_key
from stacador.utils.s3 import lazy_s3_client, list_records, open_s3_range

CHUNK = 8 * 1024 * 1024


class CopyCancelled(Exception):
    """A copy or checksum stopped between chunks because the caller asked it to."""


def timestamp(moment: datetime, *, milliseconds: bool = True) -> str:
    """Spell a moment as UTC ISO 8601 basic, optionally with milliseconds: 20261129T000000Z.123."""
    moment = moment.astimezone(timezone.utc)
    text = moment.strftime("%Y%m%dT%H%M%SZ")
    return f"{text}.{moment.microsecond // 1000:03d}" if milliseconds else text


def _b64(digest: bytes) -> str:
    return base64.b64encode(digest).decode("ascii").rstrip("=")


@dataclass(frozen=True)
class Stat:
    """Fingerprint of one stored object.

    Attributes:
        size: Object size in bytes.
        etag: S3 ETag without quotes, or `None` for local files.
        dt: Last-modified timestamp in basic UTC form.
    """

    size: int
    etag: str | None
    dt: str

    def fingerprint(self) -> list[Any]:
        """Return the values that change when the object changes."""
        return [self.size, self.etag or self.dt]


class _Local:
    """Files addressed by `file://` URLs."""

    @staticmethod
    def path(url: str) -> Path:
        return Path(url[len("file://") :])

    def _partial(self, url: str) -> tuple[Path, Path]:
        path = self.path(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path, path.with_name(path.name + ".partial")

    def stat(self, url: str) -> Stat | None:
        path = self.path(url)
        if not path.is_file():
            return None
        info = path.stat()
        return Stat(info.st_size, None, timestamp(datetime.fromtimestamp(info.st_mtime, timezone.utc)))

    def metadata(self, url: str) -> dict[str, str]:
        return {}

    @staticmethod
    def _href_path(url: str) -> Path:
        # Hrefs are percent-encoded, unlike the URLs this store lists.
        parsed = urlsplit(url)
        if parsed.netloc not in {"", "localhost"}:
            raise ValueError(f"File URL on another host: {url}")
        return Path(url2pathname(parsed.path))

    def exists(self, url: str) -> bool:
        return self._href_path(url).exists()

    def archive_names(self, url: str) -> set[str]:
        with zipfile.ZipFile(self._href_path(url)) as archive:
            return set(archive.namelist())

    def _stats(self, paths: Iterable[Path]) -> dict[str, Stat]:
        urls = ["file://" + path.as_posix() for path in paths if path.is_file()]
        return {url: self.stat(url) for url in urls}  # type: ignore[misc]

    def list(self, prefix_url: str) -> dict[str, Stat]:
        root = self.path(prefix_url)
        return self._stats(sorted(root.rglob("*")) if root.is_dir() else [])

    def list_dir(self, directory_url: str) -> dict[str, Stat]:
        root = self.path(directory_url)
        return self._stats(sorted(root.iterdir()) if root.is_dir() else [])

    def read(self, url: str) -> bytes:
        return self.path(url).read_bytes()

    def write(self, url: str, content: bytes, content_type: str | None = None) -> None:
        path, partial = self._partial(url)
        partial.write_bytes(content)
        partial.replace(path)

    def write_chunks(self, url: str, chunks: Iterable[bytes]) -> str:
        """Write the chunks atomically and return their base64 md5."""
        path, partial = self._partial(url)
        digest = hashlib.md5()
        with partial.open("wb") as handle:
            for chunk in chunks:
                digest.update(chunk)
                handle.write(chunk)
        partial.replace(path)
        return _b64(digest.digest())

    def delete(self, url: str) -> None:
        self.path(url).unlink(missing_ok=True)

    def chunks(self, url: str, stat: Stat) -> Iterator[bytes]:
        with self.path(url).open("rb") as handle:
            yield from iter(lambda: handle.read(CHUNK), b"")

    def move(self, source: str, target: str) -> None:
        path, _ = self._partial(target)
        shutil.move(self.path(source), path)


class _S3:
    """Objects addressed by `s3://` URLs."""

    def __init__(self, client: BaseClient) -> None:
        self.client = client

    @staticmethod
    def split(url: str) -> tuple[str, str]:
        parsed = urlsplit(url)
        return parsed.netloc, parsed.path.lstrip("/")

    @staticmethod
    def _stat(record: dict[str, Any]) -> Stat:
        return Stat(record["Size"], record["ETag"].strip('"'), timestamp(record["LastModified"]))

    def stat(self, url: str) -> Stat | None:
        bucket, key = self.split(url)
        try:
            head = self.client.head_object(Bucket=bucket, Key=key)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in S3_MISSING_OBJECT_CODES:
                return None
            raise
        return Stat(head["ContentLength"], head["ETag"].strip('"'), timestamp(head["LastModified"]))

    def metadata(self, url: str) -> dict[str, str]:
        bucket, key = self.split(url)
        return self.client.head_object(Bucket=bucket, Key=key).get("Metadata", {})

    def _has_prefix(self, bucket: str, prefix: str) -> bool:
        return bool(self.client.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1).get("Contents"))

    def exists(self, url: str) -> bool:
        parsed = urlsplit(url)
        bucket, key = parsed.netloc, s3_key(url)
        query = parse_qs(parsed.query)
        if set(query) - {"versionId"} or any(len(values) != 1 for values in query.values()):
            raise ValueError("Unsupported S3 query parameters")
        if key.endswith("/"):
            return self._has_prefix(bucket, key)
        options = {"VersionId": query["versionId"][0]} if query else {}
        try:
            self.client.head_object(Bucket=bucket, Key=key, **options)
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code")
            if code not in S3_MISSING_TARGET_CODES:
                raise
            return code != "NoSuchBucket" and not options and self._has_prefix(bucket, key + "/")
        return True

    def archive_names(self, url: str) -> set[str]:
        try:
            with open_s3_range(f"s3://{urlsplit(url).netloc}/{s3_key(url)}", self.client) as stream:
                with zipfile.ZipFile(stream) as archive:
                    return set(archive.namelist())
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in S3_MISSING_TARGET_CODES:
                raise FileNotFoundError(url) from error
            raise

    def md5sum(self, url: str, stat: Stat) -> str | None:
        """Return the `md5sum` metadata of the listed version of an object, if it has one."""
        bucket, key = self.split(url)
        options = {"IfMatch": f'"{stat.etag}"'} if stat.etag else {}
        head = self.client.head_object(Bucket=bucket, Key=key, **options)
        return head.get("Metadata", {}).get("md5sum") or None

    def list(self, prefix_url: str) -> dict[str, Stat]:
        bucket, prefix = self.split(prefix_url)
        return {
            f"s3://{bucket}/{record['Key']}": self._stat(record)
            for record in list_records(self.client, bucket, prefix)
            if not record["Key"].endswith("/")
        }

    def list_dir(self, directory_url: str) -> dict[str, Stat]:
        bucket, prefix = self.split(directory_url)
        return {
            f"s3://{bucket}/{record['Key']}": self._stat(record)
            for record in list_records(self.client, bucket, prefix, flat=True)
        }

    def read(self, url: str) -> bytes:
        bucket, key = self.split(url)
        return self.client.get_object(Bucket=bucket, Key=key)["Body"].read()

    def write(self, url: str, content: bytes, content_type: str | None = None) -> None:
        bucket, key = self.split(url)
        extra = {"ContentType": content_type} if content_type else {}
        self.client.put_object(Bucket=bucket, Key=key, Body=content, **extra)

    def delete(self, url: str) -> None:
        bucket, key = self.split(url)
        self.client.delete_object(Bucket=bucket, Key=key)

    def chunks(self, url: str, stat: Stat) -> Iterator[bytes]:
        bucket, key = self.split(url)
        options = {"IfMatch": f'"{stat.etag}"'} if stat.etag else {}
        body = self.client.get_object(Bucket=bucket, Key=key, **options)["Body"]
        try:
            yield from iter(lambda: body.read(CHUNK), b"")
        finally:
            body.close()

    def copy_object(self, source: str, target: str, stat: Stat, metadata: dict[str, str]) -> None:
        """Copy within S3 only if the source is unchanged since it was listed, replacing the metadata."""
        source_bucket, source_key = self.split(source)
        bucket, key = self.split(target)
        head = self.client.head_object(Bucket=source_bucket, Key=source_key, IfMatch=f'"{stat.etag}"')
        extra: dict[str, Any] = {"Metadata": metadata, "MetadataDirective": "REPLACE"}
        if head.get("ContentType"):
            extra["ContentType"] = head["ContentType"]
        if stat.etag:
            extra["CopySourceIfMatch"] = f'"{stat.etag}"'
        self.client.copy({"Bucket": source_bucket, "Key": source_key}, bucket, key, ExtraArgs=extra)

    def upload(self, path: Path, target: str, metadata: dict[str, str]) -> None:
        bucket, key = self.split(target)
        self.client.upload_file(str(path), bucket, key, ExtraArgs={"Metadata": metadata})

    def move(self, source: str, target: str) -> None:
        source_bucket, source_key = self.split(source)
        bucket, key = self.split(target)
        self.client.copy({"Bucket": source_bucket, "Key": source_key}, bucket, key)
        self.client.delete_object(Bucket=source_bucket, Key=source_key)


class Store:
    """One interface over `file://` local paths and `s3://` objects."""

    def __init__(self, client: BaseClient | None = None) -> None:
        """Initialize local and S3 access.

        Args:
            client: S3 client to use, or `None` to lazily create the default client only when S3 is accessed.
                Local-only operations do not require credentials in the default case.
        """
        self.client = client or lazy_s3_client()
        self._local = _Local()
        self._s3 = _S3(self.client)

    def _backend(self, url: str) -> _Local | _S3:
        return self._s3 if is_s3(url) else self._local

    def stat(self, url: str) -> Stat | None:
        """Return an object's fingerprint, or None when it does not exist."""
        return self._backend(url).stat(url)

    def metadata(self, url: str) -> dict[str, str]:
        """Return S3 user metadata, since local files have none."""
        return self._backend(url).metadata(url)

    def exists(self, url: str) -> bool:
        """Return whether a file or folder, or an S3 object or prefix, exists. A `versionId` query names one version.

        Raises:
            ValueError: A file URL names another host, or an S3 URL has other query parameters.
            ClientError: S3 refused the lookup for a reason other than a missing target.
        """
        return self._backend(url).exists(url)

    def archive_names(self, url: str) -> set[str]:
        """Return the member names of a ZIP archive, reading only its index.

        Raises:
            FileNotFoundError: The archive does not exist.
        """
        return self._backend(url).archive_names(url)

    def list(self, prefix_url: str) -> dict[str, Stat]:
        """Recursively list every file or object at or below a directory or S3 prefix.

        Returns:
            A mapping from normalized URLs to fingerprints. Missing local directories and empty S3 prefixes
            return an empty mapping.
        """
        return self._backend(prefix_url).list(prefix_url)

    def list_dir(self, directory_url: str) -> dict[str, Stat]:
        """List only files or objects immediately inside one directory or S3 prefix.

        Returns:
            A mapping from normalized URLs to fingerprints, or an empty mapping for a missing or empty location.
        """
        return self._backend(directory_url).list_dir(directory_url)

    def read(self, url: str) -> bytes:
        """Read a whole local file or S3 object.

        Raises:
            FileNotFoundError: A local file is missing.
            ClientError: S3 refused the object read.
        """
        return self._backend(url).read(url)

    def write(self, url: str, content: bytes, content_type: str | None = None) -> None:
        """Write a whole local file or S3 object.

        Local writes replace the target atomically through a sibling `.partial` file. S3 writes pass the optional
        `content_type` to the S3 `ContentType`. Local files ignore it because the filesystem has no content type.

        Args:
            url: Normalized `file://` or `s3://` target URL.
            content: Complete object bytes.
            content_type: S3 media type to store, or `None` to use the backend default. Ignored for local files.
        """
        self._backend(url).write(url, content, content_type)

    def delete(self, url: str) -> None:
        """Delete an object if it exists."""
        self._backend(url).delete(url)

    def _chunks(self, url: str, stat: Stat, cancel: threading.Event | None) -> Iterator[bytes]:
        for chunk in self._backend(url).chunks(url, stat):
            if cancel is not None and cancel.is_set():
                raise CopyCancelled(url)
            yield chunk

    def md5(self, url: str, stat: Stat, cancel: threading.Event | None = None) -> str:
        """Return the base64 md5 of an object's bytes, read only if unchanged since it was listed.

        Raises:
            CopyCancelled: `cancel` was set before all bytes were read.
        """
        digest = hashlib.md5()
        for chunk in self._chunks(url, stat, cancel):
            digest.update(chunk)
        return _b64(digest.digest())

    def source_md5(self, url: str, stat: Stat, cancel: threading.Event | None = None) -> str:
        """Return a source's md5 from its S3 `md5sum` metadata, reading the bytes only when it has none."""
        known = self._s3.md5sum(url, stat) if is_s3(url) else None
        return known or self.md5(url, stat, cancel)

    def target_md5(self, url: str) -> str | None:
        """Return a target's md5 from S3 metadata, or compute it when there is none."""
        stat = self.stat(url)
        if stat is None:
            return None
        return self.metadata(url).get("md5sum") or self.md5(url, stat)

    def copy(
        self, source: str, target: str, stat: Stat, cancel: threading.Event | None = None
    ) -> tuple[str, str | None]:
        """Copy bytes unchanged, returning the md5 and the target ETag.

        Raises:
            CopyCancelled: `cancel` was set while reading, before the target was written. A copy that
                is already writing to S3 finishes, so no partial object is left behind.
        """
        metadata = {"md5sum": "", "src_dt": stat.dt.split(".")[0]}
        if is_s3(target):
            metadata["md5sum"] = self.source_md5(source, stat, cancel)
            if is_s3(source):
                self._s3.copy_object(source, target, stat, metadata)
            else:
                self._s3.upload(self._local.path(source), target, metadata)
        else:
            metadata["md5sum"] = self._local.write_chunks(target, self._chunks(source, stat, cancel))
        written = self.stat(target)
        return metadata["md5sum"], written.etag if written else None

    def move(self, source: str, target: str) -> None:
        """Move one small metadata file within one backend or copy then delete across backends.

        Same-backend moves use the backend's move behavior. Cross-backend moves read the complete source, write the
        target, and delete the source only after the target write succeeds.

        Args:
            source: Source `file://` or `s3://` URL.
            target: Target `file://` or `s3://` URL.
        """
        if is_s3(source) and is_s3(target):
            self._s3.move(source, target)
        elif not is_s3(source) and not is_s3(target):
            self._local.move(source, target)
        else:
            self.write(target, self.read(source))
            self.delete(source)
