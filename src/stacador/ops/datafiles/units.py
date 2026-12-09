"""Recognize physical units that contain one logical data file."""

from stacador.constants import GDB_PATH_SEPARATOR
from stacador.utils.paths import split_archive


def copy_unit(url: str) -> str:
    """Return what holds a file: its ZIP archive, its `.gdb` folder (with a trailing slash), or the URL itself."""
    if (archive := split_archive(url)) is not None:
        return archive[0]
    index = url.casefold().find(GDB_PATH_SEPARATOR)
    return url[: index + len(GDB_PATH_SEPARATOR)] if index >= 0 else url
