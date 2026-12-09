"""Read and change files under out_catalog_root only while they still match the token clear saw when it listed them.

Files are named by their path relative to out_catalog_root, and "" is the root folder.
"""

from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from botocore.client import BaseClient

from stacador.ops.clear.targets import validate_s3_key
from stacador.ops.configs.catalog import Location
from stacador.utils.s3 import list_records

type Token = tuple[int, ...] | str
type Output = LocalOutput | S3Output


def _changed(location: object) -> ValueError:
    return ValueError(f"Collection output changed while preparing clear: {location}")


def _state(path: Path) -> tuple[int, ...] | None:
    try:
        state = path.lstat()
    except FileNotFoundError:
        return None
    return (state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns, state.st_ctime_ns)


class LocalOutput:
    """A local out_catalog_root that never reads, writes, or deletes through a symlink."""

    def __init__(self, root: Path) -> None:
        """Resolve the root once, so every later path can be checked against it."""
        self.root = root.resolve()

    def url(self, name: str) -> str:
        """Return the local path."""
        return str(self.root.joinpath(*PurePosixPath(name).parts))

    def _folder(self, name: str) -> Path:
        path = self.root.joinpath(*PurePosixPath(name).parts)
        if path.resolve() != path:
            raise ValueError(f"Collection output cannot be or pass through a symlink: {path}")
        if path != self.root and self.root not in path.parents:
            raise ValueError(f"Collection output escapes the catalog root: {path}")
        return path

    def _file(self, name: str) -> Path:
        path = self._folder(PurePosixPath(name).parent.as_posix()) / PurePosixPath(name).name
        if path.is_symlink():
            raise ValueError(f"Collection output cannot be a symlink: {path}")
        return path

    def list(self, folder: str, *, recursive: bool = True) -> dict[str, Token]:
        """List regular files, refusing symlinks (and, when recursive, symlinked folders) instead of following them."""
        directory = self._folder(folder)
        if not directory.is_dir():
            return {}
        found: dict[str, Token] = {}
        for path in directory.rglob("*") if recursive else directory.iterdir():
            if path.is_symlink():
                if recursive or not path.is_dir():
                    raise ValueError(f"Collection output cannot contain a symlink: {path}")
                continue
            if path.is_file() and (state := _state(path)) is not None:
                found[path.relative_to(self.root).as_posix()] = state
        return found

    def read(self, name: str, token: Token) -> bytes:
        """Read the file if its lstat still matches."""
        path = self._file(name)
        if _state(path) != token:
            raise _changed(path)
        return path.read_bytes()

    def put(self, name: str, body: bytes, token: Token | None) -> Token:
        """Replace the file atomically if its lstat still matches (or it is still missing)."""
        path = self._file(name)
        if _state(path) != token:
            raise _changed(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="stacador-clear-", dir=path.parent) as temp:
            staged = Path(temp) / path.name
            staged.write_bytes(body)
            staged.replace(path)
        state = _state(path)
        assert state is not None
        return state

    def delete(self, name: str, token: Token) -> None:
        """Delete the file if its lstat still matches."""
        path = self._file(name)
        if _state(path) != token:
            raise _changed(path)
        path.unlink()


class S3Output:
    """An S3 out_catalog_root where every read, write, and delete is conditional on the object's ETag."""

    def __init__(self, client: BaseClient, output: Location) -> None:
        """Keep the bucket and validated key prefix of out_catalog_root."""
        self.client = client
        self.bucket = output.bucket
        self.prefix = output.key.rstrip("/")
        validate_s3_key(self.prefix)

    def _key(self, name: str) -> str:
        key = "/".join(part for part in (self.prefix, name) if part)
        validate_s3_key(key)
        return key

    def url(self, name: str) -> str:
        """Return the s3:// URI."""
        return f"s3://{self.bucket}/{self._key(name)}"

    def list(self, folder: str, *, recursive: bool = True) -> dict[str, Token]:
        """List objects with their ETags."""
        key = self._key(folder)
        prefix = key + "/" if key else ""
        start = len(self.prefix) + 1 if self.prefix else 0
        found: dict[str, Token] = {}
        for record in list_records(self.client, self.bucket, prefix, flat=not recursive):
            etag = record.get("ETag")
            if not isinstance(etag, str):
                raise ValueError(f"S3 output has no ETag for a conditional change: s3://{self.bucket}/{record['Key']}")
            found[record["Key"][start:]] = etag
        return found

    def read(self, name: str, token: Token) -> bytes:
        """Read the object if its ETag still matches."""
        response = self.client.get_object(Bucket=self.bucket, Key=self._key(name), IfMatch=token)
        with response["Body"] as body:
            return body.read()

    def put(self, name: str, body: bytes, token: Token | None) -> Token:
        """Write the object if its ETag still matches (or it is still missing)."""
        options = {"IfMatch": token} if token is not None else {"IfNoneMatch": "*"}
        return self.client.put_object(Bucket=self.bucket, Key=self._key(name), Body=body, **options)["ETag"]

    def delete(self, name: str, token: Token) -> None:
        """Delete the object if its ETag still matches."""
        self.client.delete_object(Bucket=self.bucket, Key=self._key(name), IfMatch=token)
