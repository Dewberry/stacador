"""Plan and execute unchanged data-file operations through Store.copy."""

import threading
from collections.abc import Mapping, Sequence

from stacador.ops.datafiles.operations import DataFileOperation, FilePlan, Outcome
from stacador.utils.store import Store


def plan(
    collection: str,
    mode: str,
    source_hrefs: Sequence[str],
    href_map: Mapping[str, str],
    files: Sequence[FilePlan],
) -> DataFileOperation:
    """Group physical files into one raw-copy operation without changing their targets."""
    return DataFileOperation.from_files(collection, mode, source_hrefs, href_map, files)


def execute(operation: DataFileOperation, store: Store, cancel: threading.Event) -> None:
    """Copy every physical source file in a raw-copy operation."""
    for entry, output in zip(operation.files, operation.outputs, strict=True):
        if entry.outcome != Outcome.COPY:
            continue
        entry.src_md5sum, entry.tgt_etag = store.copy(entry.src, entry.tgt or "", entry.stat, cancel)
        entry.tgt_md5sum = entry.src_md5sum
        operation.source_md5sum = entry.src_md5sum if len(operation.files) == 1 else operation.source_md5sum
        output.md5sum = entry.tgt_md5sum
        output.etag = entry.tgt_etag
