"""STAC Collections as stacador reads and writes them."""

from typing import Any

import pystac

from stacador.stac.links import Link, put_stac_version, read_links, stac_version_of


class Collection(pystac.Collection):
    """A STAC Collection whose links stay exactly as written and whose empty `assets` is kept."""

    stac_version: str | None

    @classmethod
    def from_dict(
        cls,
        d: dict[str, Any],
        href: str | None = None,  # noqa: ARG003
        root: pystac.Catalog | None = None,  # noqa: ARG003
        migrate: bool = False,  # noqa: ARG003
        preserve_dict: bool = True,  # noqa: ARG003
    ) -> "Collection":
        """Read a Collection dict. Nothing is migrated, and no link is resolved or regenerated."""
        body, links = read_links(d)
        body["links"] = []
        collection = super().from_dict(body, None, None, False, preserve_dict=False)
        collection.links = list(links)
        collection.stac_version = stac_version_of(d)
        return collection

    def copy(self) -> "Collection":
        """Return an independent copy."""
        return Collection.from_dict(self.to_dict())

    def to_dict(self, include_self_link: bool = True, transform_hrefs: bool = True) -> dict[str, Any]:  # noqa: ARG002
        """Return the document with its links as written, and `assets` even when it is empty."""
        document = super().to_dict(include_self_link=True, transform_hrefs=False)
        put_stac_version(document, self.stac_version)
        document.setdefault("assets", {})
        return document

    def add_written_link(self, rel: str, href: str, media_type: str | None = None, **extra: Any) -> None:  # noqa: ANN401
        """Add a link by its href text."""
        self.links.append(Link(rel, href, media_type, extra_fields=extra or None))
