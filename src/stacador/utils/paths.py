"""Resolve, relativize, and spell hrefs for s3:// and file:// locations."""

import posixpath
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import TypeGuard
from urllib.parse import quote, unquote, urljoin, urlparse, urlsplit, urlunsplit

from stacador.constants import UNSAFE_PATH_SEGMENTS, ZIP_MEMBER_SEPARATOR

PLACEHOLDER = re.compile(r"<[A-Za-z0-9_-]+>")

SAFE = "/-._~"


def has_unsafe_segment(segments: Iterable[str]) -> bool:
    """Return whether any path segment is empty, `.`, or `..`, which a name or archive member must not contain."""
    return any(segment in UNSAFE_PATH_SEGMENTS for segment in segments)


def has_control_character(value: str) -> bool:
    """Return whether text contains an ASCII control character or DEL."""
    return any(character < " " or character == "\x7f" for character in value)


def _join(base_path: str, path: str) -> str:
    """Resolve a relative path against a document path, keeping a trailing slash."""
    joined = path if path.startswith("/") else posixpath.join(posixpath.dirname(base_path), path)
    return posixpath.normpath(joined) + ("/" if path.endswith("/") else "")


def normalize(url: str) -> str:
    """Return an unquoted s3:// or file:// URL."""
    parsed = urlsplit(url)
    if parsed.scheme == "s3":
        return f"s3://{parsed.netloc}/{unquote(parsed.path.lstrip('/'))}"
    if parsed.scheme == "file":
        return "file://" + unquote(parsed.path)
    raise ValueError(f"Unsupported location: {url!r}")


def is_s3(location: object) -> TypeGuard[str]:
    """Return whether a path or URL is an `s3://` URL, as opposed to a local path."""
    return isinstance(location, str) and location.startswith("s3://")


def bucket(url: str) -> str | None:
    """Return an s3:// URL's bucket, or None for any other URL."""
    parsed = urlsplit(url)
    return parsed.netloc if parsed.scheme == "s3" else None


def s3_key(url: str) -> str:
    """Return an s3:// URL's unquoted object key."""
    return unquote(urlsplit(url).path.lstrip("/"))


def is_store_href(href: str) -> bool:
    """Return whether an href is relative or names an s3:// or file:// location."""
    return urlsplit(href).scheme in {"", "s3", "file"}


def is_gdb(name: str) -> bool:
    """Return whether a name is a File Geodatabase folder, ignoring case."""
    return name.casefold().endswith(".gdb")


def split_archive(path: str) -> tuple[str, str] | None:
    """Split a path at its `.zip/` into the archive and the member inside it, or None when it is not in an archive."""
    index = path.casefold().find(ZIP_MEMBER_SEPARATOR)
    if index < 0:
        return None
    archive_end = index + len(ZIP_MEMBER_SEPARATOR) - 1
    return path[:archive_end], path[archive_end + 1 :]


def resolve(base: str, href: str) -> str:
    """Resolve an href against a normalized document URL to a normalized URL, ignoring query and fragment.

    Absolute hrefs with other schemes, such as https, are returned unchanged.
    """
    parsed = urlsplit(href)
    if parsed.scheme in {"s3", "file"}:
        return normalize(href)
    if parsed.scheme:
        return href
    origin = urlsplit(base)
    path = _join(origin.path, unquote(parsed.path))
    return f"s3://{origin.netloc}/{path.lstrip('/')}" if origin.scheme == "s3" else "file://" + path


def resolve_href(base: str, href: str) -> str:
    """Resolve an href for writing into a document: S3 keys stay quoted, and query and fragment are kept."""
    parsed = urlsplit(href)
    if parsed.scheme:
        return href
    if parsed.netloc:
        raise ValueError(f"Unsupported prebuilt reference: {href!r}")
    origin = urlsplit(base)
    if origin.scheme != "s3":
        return urljoin(base, href)
    key = posixpath.normpath(_join(unquote(origin.path), unquote(parsed.path)))
    if not key.startswith("/") or key == "/":
        raise ValueError(f"Invalid prebuilt reference: {href!r}")
    return urlunsplit(("s3", origin.netloc, quote(key, safe=SAFE), parsed.query, parsed.fragment))


def relative(document_url: str, target_url: str) -> str:
    """Return a quoted relative href between normalized URLs, or an absolute href across stores."""
    document, target = urlsplit(document_url), urlsplit(target_url)
    if (document.scheme, document.netloc) != (target.scheme, target.netloc):
        return external(target_url)
    origin = "/" + document.path.lstrip("/")
    destination = "/" + target.path.lstrip("/")
    return quote(posixpath.relpath(destination, posixpath.dirname(origin)), safe=SAFE)


def external(url: str) -> str:
    """Spell a normalized URL as an absolute href the way the build writes them."""
    return url if is_s3(url) else Path(url[len("file://") :]).as_uri()


@dataclass(frozen=True)
class Location:
    """A local filesystem path or an S3 URI resolved from a catalog file.

    Local `value` strings may still be relative until `local_path` is read. S3 values are normalized `s3://` URLs.
    Use the storage-specific properties only after checking `is_s3`.

    Attributes:
        value: The path or `s3://` URI, after any S3 bucket-root resolution.
        base_directory: The folder that relative local paths start at, normally the catalog.yaml folder.
        entry: The original catalog text used for exact `--collection` matching, if retained.

    Raises:
        ValueError: The value is blank, still contains a placeholder, names an unsupported scheme, or is an invalid
            S3 URL.
    """

    value: str
    base_directory: Path
    # The text as written in catalog.yaml, which --collection must match exactly.
    entry: str | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        """Validate the location syntax and supported storage scheme."""
        if not isinstance(self.value, str) or not self.value.strip():
            raise ValueError("Data locations must be nonempty strings")
        if placeholder := PLACEHOLDER.search(self.value):
            raise ValueError(
                f"Replace {placeholder.group()} with a real value in catalog.yaml before running: {self.value!r}"
            )
        parsed = urlparse(self.value)
        windows_path = bool(PureWindowsPath(self.value).drive)
        if parsed.scheme == "s3":
            if not parsed.netloc or parsed.query or parsed.fragment:
                raise ValueError(f"S3 locations require a bucket and no query or fragment: {self.value!r}")
            if "\\" in self.value:
                raise ValueError(f"S3 locations must use POSIX separators: {self.value!r}")
        elif parsed.scheme and not windows_path:
            raise ValueError(f"Unsupported data location scheme {parsed.scheme!r}")

    @property
    def is_s3(self) -> bool:
        """Return whether this location points to S3."""
        return urlparse(self.value).scheme == "s3"

    @property
    def bucket(self) -> str:
        """Return the S3 bucket.

        Raises:
            ValueError: The location is a local path.
        """
        if not self.is_s3:
            raise ValueError("Local paths do not have an S3 bucket")
        return urlparse(self.value).netloc

    @property
    def key(self) -> str:
        """Return the S3 key prefix without a leading slash.

        Raises:
            ValueError: The location is a local path.
        """
        if not self.is_s3:
            raise ValueError("Local paths do not have an S3 key")
        return urlparse(self.value).path.lstrip("/")

    @property
    def local_path(self) -> Path:
        """Return the absolute resolved local path.

        Raises:
            ValueError: The location is an S3 URL.
        """
        if self.is_s3:
            raise ValueError("S3 locations do not have a local filesystem path")
        path = Path(self.value).expanduser()
        return (path if path.is_absolute() else self.base_directory / path).resolve()

    @property
    def directory_url(self) -> str:
        """Return this location as a normalized `s3://` or `file://` directory URL ending in `/`."""
        url = self.value if self.is_s3 else self.local_path.as_uri()
        return normalize(url).rstrip("/") + "/"
