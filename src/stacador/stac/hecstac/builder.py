"""Build local STAC Items from HEC-RAS projects when HEC-STAC is installed."""

import faulthandler
import gc
import logging
import sys
from collections.abc import Mapping
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path, PurePosixPath
from threading import RLock
from types import ModuleType
from typing import Any, Iterator, Sequence, cast
from urllib.parse import urlsplit
from urllib.request import url2pathname

from shapely.geometry import box, shape

from stacador.constants import DEFAULT_ASSET_ROLE, SOURCE_PATH, STAC_VERSION
from stacador.stac.items import Item, item_identifier, parse_roles, slug_key
from stacador.stac.templates import Template
from stacador.utils.geometry import geometry_bounds
from stacador.utils.gis import media_type

LOGGER = logging.getLogger(__name__)
_RAS_COMPATIBILITY_LOCK = RLock()
HANG_DUMP_SECONDS = 900


@contextmanager
def _gc_paused() -> Iterator[None]:
    """Keep the cyclic garbage collector off the fsspec I/O thread while h5py holds its lock on this one.

    Otherwise that thread can free an h5py object, wait for the lock, and deadlock with the thread waiting on its read.
    """
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()
        gc.collect()


@contextmanager
def _empty_mesh_compatibility() -> Iterator[None]:
    """Treat empty 2D flow-area groups as absent while HEC-STAC parses a project."""
    try:
        group_type = import_module("h5py").Group
        geometry_type = import_module("rashdf").RasGeomHdf
    except ImportError:
        yield
        return

    with _RAS_COMPATIBILITY_LOCK:
        original = geometry_type.mesh_area_names

        def mesh_area_names(geometry: object) -> list[str]:
            geometry_value = cast(Any, geometry)
            flow_areas = geometry_value.get(geometry_value.FLOW_AREA_2D_PATH)
            if isinstance(flow_areas, group_type) and len(flow_areas) == 0:
                return []
            return original(geometry_value)

        geometry_type.mesh_area_names = mesh_area_names
        try:
            yield
        finally:
            geometry_type.mesh_area_names = original


def require_hecstac() -> ModuleType:
    """Import HEC-STAC's RAS item module, or raise a one-line install hint."""
    try:
        return import_module("hecstac.ras.item")
    except ImportError as error:
        raise NotImplementedError(
            "HECSTACRASItem requires the optional HEC-RAS integration. "
            "Install with `uv sync --project deps/stacador --extra hecstac`"
        ) from error


class _HecRasItemBuilder:
    """Build one Item from a HEC-RAS project in stages: parse, retain unclassified files, footprint, text, and fields."""

    def __init__(
        self,
        collection_id: str,
        collection_root: Path,
        directory: str,
        project_path: str,
        description: str,
        role: str | None,
        source_paths: Sequence[str],
        remote_sources: Mapping[Path, str],
    ) -> None:
        """Work out the project's file, the original hrefs of every source file, and the Item ID."""
        self.collection_id = collection_id
        self.directory = directory
        self.project_path = project_path
        self.description = description
        self.role = role
        self.source_paths = source_paths
        self.project_file = collection_root / project_path
        self.source_files = [collection_root / path for path in source_paths]
        self.project_href = remote_sources.get(self.project_file.resolve(), str(self.project_file))
        self.source_hrefs = [remote_sources.get(path.resolve(), str(path)) for path in self.source_files]
        self.item_id = item_identifier(collection_id, directory)

    def build(self) -> Item:
        """Return the finished Item, with the files HEC-STAC did not classify kept as raw assets."""
        self.model_type: Any = getattr(require_hecstac(), "RASModelItem")
        with _gc_paused(), _empty_mesh_compatibility():
            item = self._parse()
            asset_warnings = self._retain_unclassified(item)
        properties = item.get("properties")
        if not isinstance(properties, dict):
            raise ValueError(f"HEC-STAC returned an invalid Item for {self.project_file}")
        self._set_footprint(item)
        self._set_text(properties)
        self._set_fields(item, properties)
        built = Item.from_dict(item)
        built.source_path = self.directory
        built.hecstac_warnings = asset_warnings
        return built

    def _parse(self) -> dict[str, Any]:
        """Run HEC-STAC on the project, dumping every thread's stack if it hangs, and free its file cache."""
        LOGGER.debug("Building HEC-RAS Item from project: %s", self.project_file)
        # A project that takes this long is probably hung, so print every thread's stack to stderr.
        faulthandler.dump_traceback_later(HANG_DUMP_SECONDS, repeat=True)
        try:
            model = self.model_type.from_prj(
                ras_project_file=self.project_href, stac_id=self.item_id, assets=self.source_hrefs
            )
            return model.to_dict()
        finally:
            _release_hecstac_files()
            faulthandler.cancel_dump_traceback_later()

    def _retain_unclassified(self, item: dict[str, Any]) -> list[dict[str, str]]:
        """Add every source file HEC-STAC did not return as a raw asset, and return a warning for each."""
        assets = item.setdefault("assets", {})
        retained_hrefs, retained_paths = _returned_files(assets)

        warnings = []
        for source_path, source_file, source_href in zip(
            self.source_paths, self.source_files, self.source_hrefs, strict=True
        ):
            if source_href in retained_hrefs or str(source_file.resolve()) in retained_paths:
                continue
            warnings.append(
                {
                    "path": source_path,
                    "message": "HEC-STAC did not return this file as an asset. Retained the original file as a raw asset",
                }
            )
            assets[_asset_name(assets, source_path)] = {
                "href": source_href if urlsplit(source_href).scheme else source_file.resolve().as_uri(),
                "type": media_type(source_path),
                "title": PurePosixPath(source_path).name,
                "roles": [DEFAULT_ASSET_ROLE],
            }
        return warnings

    def _set_footprint(self, item: dict[str, Any]) -> None:
        """Keep the WGS84 bbox from the geometry, or drop both when HEC-STAC gave none or its placeholder box."""
        geometry = item.get("geometry")
        try:
            bounds = geometry_bounds(geometry) if geometry is not None else None
            is_fallback_footprint = geometry is not None and shape(geometry).equals(box(0, 0, 1, 1))
        except ValueError:
            bounds = None
            is_fallback_footprint = False
        if bounds is None or is_fallback_footprint:
            LOGGER.warning("HEC-STAC returned no usable WGS84 footprint for %s", self.project_file)
            item["geometry"] = None
            item.pop("bbox", None)
        else:
            item["bbox"] = bounds

    def _set_text(self, properties: dict[str, Any]) -> None:
        """Set the title and description from the rule or, for `auto`, from the project, always naming the project."""
        display_path = "/".join(PurePosixPath(self.project_path).parts[-2:])
        if self.description.strip().casefold() == "auto":
            title = _first_text(properties, "title", "project_title", "HEC-RAS:project_title", "model_name")
            item_description = _first_text(properties, "description", "HEC-RAS:description") or title
        else:
            title = Template(self.description).expand(self.directory)
            item_description = title
        names = {PurePosixPath(self.directory).name, PurePosixPath(self.project_path).name}
        for key, value in (("title", title), ("description", item_description)):
            if not value or value in names:
                properties[key] = display_path
            else:
                properties[key] = value if display_path in value else f"{value} ({display_path})"

    def _set_fields(self, item: dict[str, Any], properties: dict[str, Any]) -> None:
        """Set the source and role properties and drop the links HEC-STAC owns."""
        properties.setdefault("datetime", None)
        properties[SOURCE_PATH] = self.directory
        properties["source:role"] = self.role or DEFAULT_ASSET_ROLE
        properties["source:roles"] = parse_roles(self.role)
        properties.setdefault("geometry_simplified", False)
        properties.setdefault("geometry_bboxed", False)
        item.update(
            {
                "type": "Feature",
                "stac_version": item.get("stac_version", STAC_VERSION),
                "id": self.item_id,
                "collection": self.collection_id,
                "links": [
                    link
                    for link in item.get("links", [])
                    if isinstance(link, dict) and link.get("rel") not in {"self", "collection"}
                ],
            }
        )


def _returned_files(assets: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Return the hrefs of the assets HEC-STAC gave, and the resolved local paths among them."""
    hrefs: set[str] = set()
    paths: set[str] = set()
    for asset in assets.values():
        href = asset.get("href") if isinstance(asset, dict) else None
        if not isinstance(href, str):
            continue
        parsed = urlsplit(href)
        if parsed.scheme == "file":
            paths.add(str(Path(url2pathname(parsed.path)).resolve()))
        elif not parsed.scheme:
            paths.add(str(Path(href).resolve()))
        hrefs.add(href)
    return hrefs, paths


def create_hec_ras_item(
    collection_id: str,
    collection_root: Path,
    directory: str,
    project_path: str,
    description: str,
    role: str | None,
    source_paths: Sequence[str],
    remote_sources: Mapping[Path, str],
) -> Item:
    """Construct an Item from one HEC-RAS project and retain every source file."""
    return _HecRasItemBuilder(
        collection_id, collection_root, directory, project_path, description, role, source_paths, remote_sources
    ).build()


def _release_hecstac_files() -> None:
    """Close and evict HEC-STAC's process-wide file cache, which otherwise grows for every project."""
    parser = sys.modules.get("hecstac.ras.parser")
    if parser is None:
        return
    cache = parser.CachedFile._cache
    for instance in cache.values():
        hdf_object = getattr(instance, "hdf_object", None)
        if hdf_object is not None:
            try:
                hdf_object.close()
            except Exception as error:  # noqa: BLE001
                LOGGER.debug("Could not close HEC-STAC HDF file %s: %s", getattr(instance, "fpath", "?"), error)
    cache.clear()


def _first_text(properties: dict[str, Any], *names: str) -> str:
    """Return the first nonempty string from the requested metadata fields."""
    return next(
        (value.strip() for name in names if isinstance((value := properties.get(name)), str) and value.strip()),
        "",
    )


def _asset_name(assets: dict[str, Any], source_path: str) -> str:
    """Create a unique STAC asset key for an unclassified project file."""
    return slug_key(PurePosixPath(source_path).name, assets)
