"""Check STAC Catalogs, Collections, and Items: our own required structure always, the STAC schemas on request.

How strict the checks are comes from the `stac_valid` section of catalog.yaml (`StacValid`). A problem is either fatal
or a warning. Fatal problems stop the run. Warnings are logged, and build and promote also add the ones found in source
documents to the Collection's Warnings Item.
"""

import copy
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from stacador.constants import LEGACY_STAC_VERSION, STAC_VERSION
from stacador.semver import SemVerError
from stacador.stac.links import stac_version_key
from stacador.stac.structure import Add, check_catalog, check_collection, check_item, problems
from stacador.utils.geometry import bounds_2d

LOGGER = logging.getLogger("stacador.validate")

# Items are written with `datetime: null` and no range, and some with a GeometryCollection. The STAC schema allows neither.
_PLACEHOLDER_DATETIME = "1970-01-01T00:00:00Z"
_KINDS = {
    "Catalog": ("Catalog", check_catalog),
    "Collection": ("Collection", check_collection),
    "Feature": ("Item", check_item),
}
_core_only_installed = False


@dataclass(frozen=True)
class StacValid:
    """The `stac_valid` section of catalog.yaml.

    Attributes:
        strict_schemas: Also check every document against the STAC schemas that pystac bundles. A violation is fatal.
        strict_hrefs: A broken asset or link href is fatal. Otherwise it is a warning in the Broken hrefs report.
        valid_failfast: Stop at the first fatal problem. Otherwise note it, keep planning, and stop after reporting
            every problem and before anything is written.
        valid_warntoitem: Add the warnings found in ingested documents to the Warnings Item. Otherwise only log them.
        fail_on_unreadable_gis: Reject the build when a GIS file cannot be read.
        fail_on_untracked_asset: Reject the build when a file matches no collection.csv rule.
    """

    strict_schemas: bool = False
    strict_hrefs: bool = False
    valid_failfast: bool = False
    valid_warntoitem: bool = True
    fail_on_unreadable_gis: bool = False
    fail_on_untracked_asset: bool = False


@dataclass(frozen=True)
class Problem:
    """One thing wrong with one document."""

    where: str
    message: str
    fatal: bool
    collection_id: str | None = None

    def line(self) -> str:
        """Return the problem as one line naming its document."""
        return f"{self.where}: {self.message}"


class ValidationError(ValueError):
    """Raised when documents have fatal problems.

    No catalog or data publication occurs after validation fails. A non-dry promotion may already have written its
    lock, error, and log records while reporting the failure.

    Attributes:
        problems: Every fatal problem found, in the order found.
    """

    def __init__(self, problems: Sequence[Problem]) -> None:
        """Name every problem in the message."""
        self.problems = tuple(problems)
        lines = "".join(f"\n  - {problem.line()}" for problem in self.problems)
        super().__init__(f"STAC validation found {len(self.problems)} fatal problem(s):{lines}")


class DocumentValidator:
    """Checks documents and keeps what it found.

    Our own checks always run. The STAC schema check runs when `strict_schemas` is set.

    Each check returns whether the document has no fatal problem, so a caller can skip a bad document and go on. With
    `valid_failfast` the first fatal problem raises `ValidationError` instead. Otherwise call `finish()` before
    writing anything: it raises one `ValidationError` naming every fatal problem.

    The schema check uses pystac and the core schemas it bundles, so it needs no network. Extensions are not
    checked. Items are checked as if they had a datetime, and a GeometryCollection geometry is checked as its bbox.
    """

    def __init__(self, settings: StacValid | None = None, out_stac_version: str = STAC_VERSION) -> None:
        """Initialize structural and optional schema validation.

        Args:
            settings: Validation settings. `None` creates a validator with `StacValid` defaults.
            out_stac_version: STAC version to validate and stamp on accepted documents.
        """
        self.settings = settings or StacValid()
        self.out_stac_version = out_stac_version
        self.pystac = self.settings.strict_schemas
        self.fatal: list[Problem] = []
        self.warnings: list[Problem] = []
        self._seen: set[tuple[str, str]] = set()
        self._tag: str | None = None
        self._warn = True

    @classmethod
    def raising(cls) -> "DocumentValidator":
        """Return a validator that raises at the first fatal problem, for callers that do not call `finish()`."""
        return cls(StacValid(valid_failfast=True))

    def catalog(
        self, document: Mapping[str, object], where: str | None = None, collection_id: str | None = None
    ) -> bool:
        """Check a Catalog document.

        Args:
            document: Parsed Catalog mapping.
            where: Source label used in reported problems.
            collection_id: Optional Collection tag copied into reported problems.

        Returns:
            Whether the document has no fatal problem.

        Raises:
            ValidationError: A fatal problem was found and `valid_failfast` is enabled.
        """
        return self._check("Catalog", document, where, collection_id, check_catalog)

    def collection(
        self, document: Mapping[str, object], where: str | None = None, collection_id: str | None = None
    ) -> bool:
        """Check a Collection document.

        Args:
            document: Parsed Collection mapping.
            where: Source label used in reported problems.
            collection_id: Optional Collection tag copied into reported problems.

        Returns:
            Whether the document has no fatal problem.

        Raises:
            ValidationError: A fatal problem was found and `valid_failfast` is enabled.
        """
        return self._check("Collection", document, where, collection_id, check_collection)

    def item(self, document: Mapping[str, object], where: str | None = None, collection_id: str | None = None) -> bool:
        """Check an Item document.

        Args:
            document: Parsed Item mapping.
            where: Source label used in reported problems.
            collection_id: Optional Collection tag copied into reported problems.

        Returns:
            Whether the document has no fatal problem.

        Raises:
            ValidationError: A fatal problem was found and `valid_failfast` is enabled.
        """
        return self._check("Item", document, where, collection_id, check_item)

    def document(self, document: Mapping[str, object], where: str | None = None) -> bool:
        """Check a Catalog, Collection, or Item according to its `type`.

        Args:
            document: Parsed STAC mapping.
            where: Source label used in reported problems.

        Returns:
            Whether the document has a supported type and no fatal problem.

        Raises:
            ValidationError: A fatal problem was found and `valid_failfast` is enabled.
        """
        kind = document.get("type")
        if isinstance(kind, str) and kind in _KINDS:
            name, check = _KINDS[kind]
            return self._check(name, document, where, None, check)
        return self._report(
            where or "document", [(f"Not a STAC Catalog, Collection, or Item: type is {kind!r}", True)], None
        )

    def for_collection(self, tag: str) -> "DocumentValidator":
        """Return a validator that shares this one's findings and files each under `tag` (see `warnings_for`)."""
        scoped = copy.copy(self)
        scoped._tag = tag  # noqa: SLF001
        return scoped

    @contextmanager
    def ignoring_warnings(self) -> Iterator[None]:
        """Within the block, neither log nor keep warnings, for documents whose warnings were already reported."""
        previous, self._warn = self._warn, False
        try:
            yield
        finally:
            self._warn = previous

    def finish(self) -> None:
        """Raise `ValidationError` naming every fatal problem found so far, if there are any."""
        if self.fatal:
            raise ValidationError(self.fatal)

    def warnings_for(self, collection_id: str) -> list[Problem]:
        """Return the warnings found in documents ingested for one Collection."""
        return [problem for problem in self.warnings if problem.collection_id == collection_id]

    def stamp_stac_version(
        self,
        document: dict[str, Any],
        where: str,
        *,
        allow_legacy_1_0: bool = False,
        allow_older: bool = False,
    ) -> None:
        """Check the `stac_version` of a document read in, and set `out_stac_version` where it declares none.

        A version below `out_stac_version` is a fatal problem unless the caller explicitly accepts an older published
        document. Imported PrebuiltCollection documents and their Items may accept exactly STAC 1.0.0. A missing
        version is set only when the document passes the `out_stac_version` schema check, else it is a fatal problem.

        Args:
            document: Parsed STAC document to check and, when versionless, stamp.
            where: Source label used in reported problems.
            allow_legacy_1_0: Permit exactly `1.0.0` for imported PrebuiltCollection content.
            allow_older: Permit any declared version below `out_stac_version` for existing published content.

        Raises:
            SemVerError: The declared version is not a plain `X.Y.Z` string.
        """
        found = document.get("stac_version")
        if found not in (None, ""):
            if not isinstance(found, str):
                raise SemVerError(f"{where}: stac_version must be a plain X.Y.Z version: {found!r}")
            if stac_version_key(found) >= stac_version_key(self.out_stac_version):
                return
            if allow_older or (allow_legacy_1_0 and found == LEGACY_STAC_VERSION):
                return
            message = f"stac_version {found} is below the minimum {self.out_stac_version}"
        elif str(document.get("type")) in _KINDS and self._schema(document, _KINDS[str(document["type"])][0]) is None:
            document["stac_version"] = self.out_stac_version
            return
        else:
            message = f"declares no stac_version and fails the {self.out_stac_version} check"
        self._report(where, [(message, True)], self._tag)

    def _check(
        self,
        kind: str,
        document: Mapping[str, object],
        where: str | None,
        collection_id: str | None,
        check: Callable[[Mapping[str, object], Add], None],
    ) -> bool:
        found = problems(check, document)
        if self.pystac and not any(fatal for _, fatal in found):
            if message := self._schema(document, kind):
                found.append((message, True))
        return self._report(where or f"{kind} {document.get('id')!r}", found, collection_id or self._tag)

    def _report(self, where: str, found: list[tuple[str, bool]], collection_id: str | None) -> bool:
        for message, fatal in found:
            if (where, message) in self._seen:
                continue
            self._seen.add((where, message))
            problem = Problem(where, message, fatal, collection_id)
            if not fatal:
                if not self._warn:
                    continue
                self.warnings.append(problem)
                LOGGER.warning("%s", problem.line())
                continue
            self.fatal.append(problem)
            LOGGER.error("%s", problem.line())
            if self.settings.valid_failfast:
                raise ValidationError([problem])
        return not any(fatal for _, fatal in found)

    def _schema(self, document: Mapping[str, object], kind: str) -> str | None:
        import pystac.validation  # noqa: PLC0415
        from pystac.errors import STACValidationError  # noqa: PLC0415

        _use_bundled_schemas_only()
        checked = _as_if_compliant(document) if kind == "Item" else dict(document)
        checked["stac_version"] = self.out_stac_version
        checked.setdefault("links", [])
        if kind != "Catalog":
            checked.setdefault("assets", {})
        try:
            pystac.validation.validate_dict(checked)
        except STACValidationError as error:
            return f"STAC {kind} {document.get('id')!r} fails the pystac schema check: {error}"
        return None


def _as_if_compliant(item: Mapping[str, object]) -> dict[str, Any]:
    """Return a copy of an Item the schema will accept, without changing what the tool allows.

    The tool lets `datetime`, `start_datetime`, and `end_datetime` each be null, missing, or present alone. The schema
    wants a datetime, or a datetime of null with both ends of a range, so the copy gets placeholders for what is missing.
    A GeometryCollection geometry, which the schema rejects, becomes a polygon of its bbox.
    """
    checked = copy.deepcopy(dict(item))
    properties = checked.get("properties")
    if isinstance(properties, dict):
        for key in ("start_datetime", "end_datetime"):
            if properties.get(key) is None:
                properties.pop(key, None)
        if properties.get("datetime") is None:
            properties["datetime"] = _PLACEHOLDER_DATETIME
        start, end = properties.get("start_datetime"), properties.get("end_datetime")
        if start or end:
            properties["start_datetime"] = start or end
            properties["end_datetime"] = end or start
    geometry = checked.get("geometry")
    if isinstance(geometry, dict) and geometry.get("type") == "GeometryCollection":
        bbox = checked.get("bbox")
        try:
            bounds = bounds_2d(bbox) if isinstance(bbox, list) else None
        except (TypeError, ValueError):
            bounds = None
        west, south, east, north = bounds or (0, 0, 0, 0)
        checked["geometry"] = {
            "type": "Polygon",
            "coordinates": [[[west, south], [east, south], [east, north], [west, north], [west, south]]],
        }
    return checked


def _use_bundled_schemas_only() -> None:
    """Make pystac validate against the schemas it ships, never fetch one, and skip extension schemas."""
    global _core_only_installed  # noqa: PLW0603
    if _core_only_installed:
        return
    from pystac.validation import JsonSchemaSTACValidator, set_validator  # noqa: PLC0415

    class CoreOnly(JsonSchemaSTACValidator):
        def validate_extension(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
            return None

    set_validator(CoreOnly(allow_list=[]))
    _core_only_installed = True
