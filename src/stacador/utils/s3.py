"""Provide profile-based input and output helpers for Amazon S3 locations."""

import io
import logging
import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote, urlsplit

import boto3
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError

from stacador.constants import S3_MISSING_OBJECT_CODES
from stacador.utils.paths import is_s3

LOGGER = logging.getLogger(__name__)
S3_RANGE_BUFFER_SIZE = 64 * 1024

# Parallel promotion copies run up to 10 transfer threads each, so the default pool of 10 would discard connections.
POOL_CONNECTIONS = 100


class _S3RangeReader(io.RawIOBase):
    """Provide seekable, conditional S3 range reads without a local file."""

    def __init__(self, client: BaseClient, bucket: str, key: str) -> None:
        super().__init__()
        self.client = client
        self.bucket = bucket
        self.key = key
        metadata = client.head_object(Bucket=bucket, Key=key)
        self.size = metadata["ContentLength"]
        self.etag = metadata["ETag"]
        self.position = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        position = (
            offset if whence == io.SEEK_SET else self.position + offset if whence == io.SEEK_CUR else self.size + offset
        )
        if whence not in (io.SEEK_SET, io.SEEK_CUR, io.SEEK_END) or position < 0:
            raise ValueError("Invalid S3 object seek")
        self.position = position
        return position

    def readinto(self, buffer: memoryview) -> int:
        length = min(len(buffer), max(0, self.size - self.position))
        if not length:
            return 0
        response = self.client.get_object(
            Bucket=self.bucket,
            Key=self.key,
            Range=f"bytes={self.position}-{self.position + length - 1}",
            IfMatch=self.etag,
        )
        with response["Body"] as body:
            content = body.read()
        buffer[: len(content)] = content
        self.position += len(content)
        return len(content)


def open_s3_range(href: str, client: BaseClient | None, *, encoded_key: bool = False) -> io.BufferedReader:
    """Open an S3 object for buffered seekable reads."""
    parsed = urlsplit(href)
    if parsed.scheme != "s3" or not parsed.netloc or not parsed.path.strip("/"):
        raise ValueError(f"Invalid S3 object URI: {href!r}")
    if client is None:
        raise ValueError(f"Reading {href} needs an S3 client")
    key = parsed.path.lstrip("/")
    return io.BufferedReader(
        _S3RangeReader(client, parsed.netloc, unquote(key) if encoded_key else key),
        buffer_size=S3_RANGE_BUFFER_SIZE,
    )


def open_source(source: str | Path, client: BaseClient | None) -> io.BufferedReader:
    """Open an s3:// URI for ranged reads, or a local path."""
    if is_s3(source):
        return open_s3_range(source, client)
    return Path(source).open("rb")


class _LazyClient:
    """Stand in for an S3 client, creating the real one on first use."""

    def __init__(self) -> None:
        self._client: BaseClient | None = None
        self._lock = threading.Lock()

    def __getattr__(self, name: str) -> object:
        with self._lock:
            if self._client is None:
                self._client = create_s3_client()
        return getattr(self._client, name)


def lazy_s3_client() -> BaseClient:
    """Return the one S3 client a run shares. AWS settings are read only if S3 is actually used."""
    return cast(BaseClient, _LazyClient())


def aws_profile() -> str | None:
    """Return the AWS profile named in CDOR_AWS_PROFILE, or None when it is unset or empty."""
    return os.environ.get("CDOR_AWS_PROFILE") or None


def create_s3_client(profile_name: str | None = None) -> BaseClient:
    """Create an S3 client using the named or configured AWS profile."""
    session = boto3.Session(profile_name=profile_name or aws_profile())
    return session.client("s3", config=Config(max_pool_connections=POOL_CONNECTIONS))


def read_bytes(client: BaseClient, bucket: str, key: str) -> bytes:
    """Read an S3 object body as bytes, raising FileNotFoundError when the object or bucket DNE."""
    LOGGER.debug("Reading S3 object s3://%s/%s", bucket, key)
    try:
        response = client.get_object(Bucket=bucket, Key=key)
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code")
        if code == "NoSuchBucket":
            raise FileNotFoundError(f"Bucket DNE: s3://{bucket}") from error
        if code in S3_MISSING_OBJECT_CODES:
            raise FileNotFoundError(f"Object DNE: s3://{bucket}/{key}") from error
        raise
    return response["Body"].read()


def write_bytes(client: BaseClient, bucket: str, key: str, content: bytes) -> None:
    """Write bytes to one S3 object."""
    client.put_object(Bucket=bucket, Key=key, Body=content)


def download_file(client: BaseClient, bucket: str, key: str, destination: Path) -> None:
    """Stream one S3 object to a local destination file."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    LOGGER.debug("Downloading S3 object s3://%s/%s to %s", bucket, key, destination)
    client.download_file(bucket, key, str(destination))


def list_records(client: BaseClient, bucket: str, prefix: str, *, flat: bool = False) -> Iterator[dict[str, Any]]:
    """Yield object records below an S3 prefix in paginator order, or only those directly in it when flat."""
    options = {"Delimiter": "/"} if flat else {}
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix, **options):
        yield from page.get("Contents", [])


def list_keys(client: BaseClient, bucket: str, prefix: str, *, flat: bool = False) -> Iterator[str]:
    """Yield object keys below an S3 prefix in paginator order, or only those directly in it when flat."""
    for object_record in list_records(client, bucket, prefix, flat=flat):
        key = object_record.get("Key")
        if isinstance(key, str):
            yield key
