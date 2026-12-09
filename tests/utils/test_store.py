"""Check consistent Store behavior for local files and S3 objects."""

from pathlib import Path
from typing import cast

import pytest
from botocore.client import BaseClient
from conftest import MemoryS3

from stacador.utils.store import Store


@pytest.fixture
def s3() -> MemoryS3:
    """Hold two objects under in/."""
    return MemoryS3({("bucket", "in/a.txt"): b"alpha", ("bucket", "in/b.txt"): b"beta"})


@pytest.fixture
def store(s3: MemoryS3) -> Store:
    """Read the fake S3 through a Store."""
    return Store(cast(BaseClient, s3))


def _both(tmp_path: Path, s3: MemoryS3) -> list[str]:
    for name, content in (("a.txt", b"alpha"), ("b.txt", b"beta")):
        (tmp_path / "in").mkdir(exist_ok=True)
        (tmp_path / "in" / name).write_bytes(content)
    return [f"file://{tmp_path.as_posix()}/in/", "s3://bucket/in/"]


def test_list_read_and_stat_agree_on_both_schemes(tmp_path: Path, s3: MemoryS3, store: Store) -> None:
    """List the same names, read the same bytes, and report a missing object as None."""
    for root in _both(tmp_path, s3):
        assert sorted(url.rsplit("/", 1)[-1] for url in store.list(root)) == ["a.txt", "b.txt"]
        assert sorted(url.rsplit("/", 1)[-1] for url in store.list_dir(root)) == ["a.txt", "b.txt"]
        assert store.read(root + "a.txt") == b"alpha"
        stat = store.stat(root + "a.txt")
        assert stat is not None and stat.size == 5
        assert store.stat(root + "missing.txt") is None


def test_write_and_delete_agree_on_both_schemes(tmp_path: Path, s3: MemoryS3, store: Store) -> None:
    """Write a new object, read it back, and delete it."""
    for root in _both(tmp_path, s3):
        store.write(root + "new/c.json", b"{}", "application/json")
        assert store.read(root + "new/c.json") == b"{}"
        store.delete(root + "new/c.json")
        assert store.stat(root + "new/c.json") is None


def test_md5_of_the_same_bytes_is_the_same_on_both_schemes(tmp_path: Path, s3: MemoryS3, store: Store) -> None:
    """Fingerprint bytes alike so promotion can compare a local source with an S3 target."""
    local, remote = _both(tmp_path, s3)
    stat_local, stat_remote = store.stat(local + "a.txt"), store.stat(remote + "a.txt")
    assert stat_local is not None and stat_remote is not None
    assert store.md5(local + "a.txt", stat_local) == store.md5(remote + "a.txt", stat_remote)


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("s3://bucket/in/a.txt", "s3://bucket/out/a.txt"),
        ("s3://bucket/in/a.txt", "local"),
        ("local", "s3://bucket/out/a.txt"),
    ],
)
def test_copy_works_between_any_two_locations(
    tmp_path: Path, s3: MemoryS3, store: Store, source: str, target: str
) -> None:
    """Copy bytes unchanged and return the md5 that `target_md5` finds afterwards."""
    local, _ = _both(tmp_path, s3)
    source = local + "a.txt" if source == "local" else source
    target = local + "out/a.txt" if target == "local" else target
    stat = store.stat(source)
    assert stat is not None

    md5, _etag = store.copy(source, target, stat)

    assert store.read(target) == b"alpha"
    assert store.target_md5(target) == md5


@pytest.mark.parametrize("target_scheme", ["file", "s3"])
@pytest.mark.parametrize("source_scheme", ["file", "s3"])
def test_move_works_between_any_two_locations(
    tmp_path: Path, s3: MemoryS3, store: Store, source_scheme: str, target_scheme: str
) -> None:
    """Move a file so that only the target remains."""
    local, remote = _both(tmp_path, s3)
    source = (local if source_scheme == "file" else remote) + "a.txt"
    target = (local if target_scheme == "file" else remote) + "moved/a.txt"

    store.move(source, target)

    assert store.read(target) == b"alpha"
    assert store.stat(source) is None


def test_copy_between_buckets_reads_no_bytes_when_the_source_has_an_md5sum(s3: MemoryS3, store: Store) -> None:
    """Take the md5 from the source's metadata and let S3 copy the bytes server-side."""
    s3.metadata[("bucket", "in/a.txt")] = {"md5sum": "known-md5"}
    stat = store.stat("s3://bucket/in/a.txt")
    assert stat is not None

    def refuse_download(**_: object) -> None:
        raise AssertionError("downloaded the source")

    s3.get_object = refuse_download  # type: ignore[method-assign]

    md5, _etag = store.copy("s3://bucket/in/a.txt", "s3://bucket/out/a.txt", stat)

    assert md5 == "known-md5"
    assert store.metadata("s3://bucket/out/a.txt")["md5sum"] == "known-md5"
    assert s3.objects[("bucket", "out/a.txt")] == b"alpha"


def test_source_md5_hashes_the_bytes_when_the_source_has_no_md5sum(store: Store) -> None:
    """Fall back to reading the object, and agree with a plain md5."""
    stat = store.stat("s3://bucket/in/a.txt")
    assert stat is not None

    assert store.source_md5("s3://bucket/in/a.txt", stat) == store.md5("s3://bucket/in/a.txt", stat)
