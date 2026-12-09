"""List companion files that belong to a physical raster or vector data file."""

from pathlib import PurePosixPath

_TIFF_STEM = (".tfw",)
_TIFF_FULL = (".ovr", ".xml", ".vat.dbf", ".aux.xml")
_SHAPEFILE_STEM = (
    ".aih",
    ".ain",
    ".atx",
    ".cpg",
    ".dbf",
    ".fbn",
    ".fbx",
    ".ixs",
    ".mxs",
    ".prj",
    ".qix",
    ".sbn",
    ".sbx",
    ".shx",
    ".iso.xml",
    ".ea.iso.xml",
)
_SHAPEFILE_FULL = (".xml", ".iso.xml", ".ea.iso.xml")
_DBF_STEM = (".cpg",)
_DBF_FULL = (".xml",)
_SIDECARS = {
    ".tif": (_TIFF_STEM, _TIFF_FULL),
    ".tiff": (_TIFF_STEM, _TIFF_FULL),
    ".shp": (_SHAPEFILE_STEM, _SHAPEFILE_FULL),
    ".dbf": (_DBF_STEM, _DBF_FULL),
}


def stem_without_extension(path: str) -> str:
    """Return the path without its extension."""
    extension = PurePosixPath(path).suffix
    return path[: -len(extension)] if extension else path


def sidecar_candidates(path: str) -> list[str]:
    """Return the companion files a raster, shapefile, or dBASE table may have, as paths."""
    stem_suffixes, full_suffixes = _SIDECARS.get(PurePosixPath(path).suffix.casefold(), ((), ()))
    stem = stem_without_extension(path)
    return [*(stem + suffix for suffix in stem_suffixes), *(path + suffix for suffix in full_suffixes)]
