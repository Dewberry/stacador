"""Resolve staged source paths to their original published locations."""

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit
from urllib.request import url2pathname

import pystac
from botocore.client import BaseClient

from stacador.utils.s3 import lazy_s3_client

if TYPE_CHECKING:
    from stacador.ops.build.plan import CatalogPlan


class SourceProvenance:
    """Keep remote source identity consistent for reads and published hrefs, and hold the run's S3 client."""

    def __init__(self, remote_sources: Mapping[Path, str], client: BaseClient | None = None) -> None:
        """Retain staged paths and their original URIs."""
        self.remote_sources = remote_sources
        self.client = client or lazy_s3_client()

    def read_location(self, path: Path) -> str | Path:
        """Use the original URI for remote reads and the path for local reads."""
        resolved = path.resolve()
        source = self.remote_sources.get(resolved)
        if source is not None:
            return source
        for parent in resolved.parents:
            archive = self.remote_sources.get(parent)
            if archive is not None and parent.suffix.casefold() == ".zip":
                return f"{archive}/{resolved.relative_to(parent).as_posix()}"
        return path

    def published_href(self, href: str) -> str:
        """Map a staged local file URI, including a ZIP member, back to S3."""
        parsed = urlsplit(href)
        if parsed.scheme != "file":
            return href
        local_path = Path(url2pathname(parsed.path)).resolve()
        source_uri = self.remote_sources.get(local_path)
        if source_uri is not None:
            return source_uri
        for archive_path, archive_uri in sorted(
            self.remote_sources.items(), key=lambda entry: len(str(entry[0])), reverse=True
        ):
            if archive_path.suffix.casefold() != ".zip":
                continue
            try:
                member_path = local_path.relative_to(archive_path).as_posix()
            except ValueError:
                continue
            return f"{archive_uri}/{quote(member_path, safe='/')}"
        # A missing file has no staged copy, so map it through the folder of the nearest staged file.
        for staged_path, staged_uri in sorted(
            self.remote_sources.items(), key=lambda entry: len(str(entry[0].parent)), reverse=True
        ):
            if local_path.is_relative_to(staged_path.parent):
                return f"{staged_uri.rsplit('/', 1)[0]}/{local_path.relative_to(staged_path.parent).as_posix()}"
        return href

    def rewrite_catalog(self, plan: "CatalogPlan") -> None:
        """Replace staged references throughout a planned catalog."""
        collections = list(plan.collections)
        while collections:
            collection = collections.pop()
            collections.extend(collection.children)
            for item in (*collection.metadata_items, *collection.items):
                self._rewrite_records(item.assets.values(), item.links)
            self._rewrite_records(collection.assets.values(), collection.links)

    def _rewrite_records(self, assets: Iterable[pystac.Asset], links: Iterable[pystac.Link]) -> None:
        for asset in assets:
            asset.href = self.published_href(asset.href)
        for link in links:
            link.target = self.published_href(link.href)


def rewrite_source_hrefs(plan: "CatalogPlan", source_hrefs: Mapping[Path, str]) -> None:
    """Replace staged references with their original published locations."""
    SourceProvenance(source_hrefs).rewrite_catalog(plan)
