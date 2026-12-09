"""Check input asset and non-navigation link targets without following web URLs."""

import logging
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pystac
from botocore.exceptions import ClientError

from stacador.constants import GDB_PATH_SEPARATOR
from stacador.ops.provenance import SourceProvenance
from stacador.stac.collections import Collection
from stacador.stac.items import Item
from stacador.stac.links import NAVIGATION_RELS
from stacador.utils.paths import is_s3, resolve_href, split_archive
from stacador.utils.store import Store

LOGGER = logging.getLogger("stacador.build")
UNVERIFIED_HREF_PREVIEW_LIMIT = 3


class HrefChecker:
    """Check the targets of one package's assets and links, leaving web URLs and navigation links alone.

    A checker is for one `check` call, since it keeps what it finds.

    Attributes:
        broken: Records with `path` and `message` for targets that do not exist.
        unverified: Targets that could not be checked, such as a denied S3 request. They are not broken.
    """

    def __init__(self, root: Path, known_paths: Iterable[str], provenance: SourceProvenance) -> None:
        """Resolve relative hrefs against the package's collection.csv, and treat its own paths as present.

        Args:
            root: The package folder.
            known_paths: Files and folders of the package, relative to `root`, which exist without a lookup.
            provenance: Maps staged files to their S3 origin and supplies the S3 client.
        """
        self.provenance = provenance
        self.store = Store(provenance.client)
        source = provenance.read_location(root / "collection.csv")
        self.base = source if isinstance(source, str) else source.resolve().as_uri()
        self.known = {provenance.published_href((root / path).resolve().as_uri()) for path in known_paths}
        self.broken: list[dict[str, str]] = []
        self.unverified: list[str] = []
        self._archive_names: dict[str, set[str]] = {}

    def check(
        self, assets: Mapping[str, pystac.Asset], links: Sequence[pystac.Link], items: Sequence[Item]
    ) -> list[dict[str, str]]:
        """Return the missing local and S3 targets of the Collection's and Items' assets and links."""
        for href, owner in self._references(assets, links, items).items():
            if href in self.known:
                continue
            if urlsplit(href).scheme in {"file", "s3"}:
                self._check_one(href, owner)
        if self.unverified:
            LOGGER.warning(
                "Could not verify %d hrefs (not counted as broken): %s",
                len(self.unverified),
                ", ".join(self.unverified[:UNVERIFIED_HREF_PREVIEW_LIMIT]),
            )
        return self.broken

    def _references(
        self, assets: Mapping[str, pystac.Asset], links: Sequence[pystac.Link], items: Sequence[Item]
    ) -> dict[str, str]:
        """Map each distinct file or S3 href to the first asset or link that names it."""
        references: dict[str, str] = {}
        self._add_assets(references, assets, "Collection")
        self._add_links(references, links, "Collection")
        for item in items:
            owner = f"Item {item.id}"
            self._add_assets(references, item.assets, owner)
            self._add_links(references, item.links, owner)
        return references

    def _add_assets(self, references: dict[str, str], values: Mapping[str, pystac.Asset], owner: str) -> None:
        for key, asset in values.items():
            self._add(references, asset.href, f"{owner} asset {key}")

    def _add_links(self, references: dict[str, str], values: Sequence[pystac.Link], owner: str) -> None:
        for link in values:
            if link.rel not in NAVIGATION_RELS:
                self._add(references, link.href, f"{owner} link {link.rel}")

    def _add(self, references: dict[str, str], href: str, owner: str) -> None:
        parsed = urlsplit(href)
        if parsed.scheme and parsed.scheme not in {"file", "s3"}:
            return
        resolved = resolve_href(self.base, href) if not parsed.scheme else href
        references.setdefault(self.provenance.published_href(resolved), owner)

    @staticmethod
    def _missing_member(names: set[str], member: str) -> bool:
        """Return whether a ZIP archive's member names lack a file or folder."""
        if member in names or any(name.startswith(member.rstrip("/") + "/") for name in names):
            return False
        geodatabase_index = member.casefold().find(GDB_PATH_SEPARATOR)
        geodatabase_end = geodatabase_index + len(GDB_PATH_SEPARATOR)
        if geodatabase_index >= 0 and any(name.startswith(member[:geodatabase_end]) for name in names):
            raise ValueError("File geodatabase layer cannot be verified from ZIP member names")
        return True

    def _check_one(self, href: str, owner: str) -> None:
        """Check a file or S3 URL: the file, object, folder, or prefix itself, or a member of a ZIP archive."""
        try:
            message = self._problem(href)
        except FileNotFoundError:
            message = "ZIP archive not found"
        except ClientError as error:
            self.unverified.append(f"{href} ({error.response.get('Error', {}).get('Code') or 'S3 error'})")
            return
        except Exception as error:
            self.unverified.append(f"{href} ({type(error).__name__})")
            return
        if message:
            self.broken.append({"path": href, "message": f"{message} ({owner})"})

    def _problem(self, href: str) -> str | None:
        """Return why a target is broken, or None when it exists."""
        archive = split_archive(href)
        if archive is not None:
            if urlsplit(href).query:
                raise ValueError("Versioned ZIP member checks are unsupported")
            if archive[0] not in self._archive_names:
                self._archive_names[archive[0]] = self.store.archive_names(archive[0])
            return (
                "ZIP member not found"
                if self._missing_member(self._archive_names[archive[0]], unquote(archive[1]))
                else None
            )
        if self.store.exists(href):
            return None
        if not is_s3(href):
            return "Target not found"
        return "S3 prefix not found" if urlsplit(href).path.endswith("/") else "S3 target not found"


def check_hrefs(
    root: Path,
    files: Sequence[str],
    directories: Sequence[str],
    provenance: SourceProvenance,
    collection: Collection,
    items: Sequence[Item],
) -> list[dict[str, str]]:
    """Return missing local and S3 targets, leaving HTTP and navigation links unchecked."""
    return HrefChecker(root, (*files, *directories), provenance).check(collection.assets, collection.links, items)
