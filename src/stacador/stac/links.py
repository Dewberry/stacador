"""Links and the shared parts of the STAC classes, so a document is written back exactly as it was read."""

import copy
from typing import Any

import pystac

from stacador.constants import STAC_VERSION
from stacador.semver import SemVer, SemVerError

# The links that name where a document is and what is above it. Each place adds the few more it treats as navigation.
UP_RELS = frozenset({"self", "root", "parent"})
NAVIGATION_RELS = UP_RELS | {"child", "collection", "item", "next", "prev"}


class Link(pystac.Link):
    """A link whose href stays as written. pystac makes a `self` link absolute against the current folder."""

    def __init__(
        self,
        rel: str,
        target: str | pystac.STACObject,
        media_type: str | None = None,
        title: str | None = None,
        extra_fields: dict[str, Any] | None = None,
    ) -> None:
        """Keep a string target untouched."""
        super().__init__(rel, target, media_type, title, extra_fields)
        if isinstance(target, str):
            self._target_href = target

    def get_href(self, transform_href: bool = True) -> str | None:  # noqa: ARG002
        """Return the href as written, never relative to a root catalog."""
        return self._target_href if self._target_object is None else super().get_href(transform_href=False)


def relinked(link: pystac.Link, href: str) -> Link:
    """Return a copy of a link pointing at another href."""
    return Link(str(link.rel), href, link.media_type, link.title, dict(link.extra_fields))


def read_links(document: dict[str, Any]) -> tuple[dict[str, Any], list[Link]]:
    """Split a STAC document dict into a copy without its links, and its links as written."""
    body = copy.deepcopy(document)
    # pystac refuses an Item without one. The classes take the declared version from `stac_version_of`.
    body.setdefault("stac_version", STAC_VERSION)
    links = [Link.from_dict(link) for link in body.pop("links", None) or []]
    return body, links


def stac_version_of(document: dict[str, Any]) -> str | None:
    """Return the `stac_version` a document declares, which the classes keep and write back, or None."""
    value = document.get("stac_version")
    return value if isinstance(value, str) and value else None


def stac_version_key(version: str) -> SemVer:
    """Parse a STAC version, which must be a bare `X.Y.Z`.

    Raises:
        SemVerError: It is anything else, such as `1.0.0-rc.1`, `v1.1.0`, or `1.1`.
    """
    parsed = SemVer.from_str(version) if version[:1].isdigit() else None
    if parsed is None or parsed.patch is None:
        raise SemVerError(f"stac_version must be a plain X.Y.Z version: {version!r}")
    return parsed


def put_stac_version(document: dict[str, Any], version: str | None) -> None:
    """Write the declared version back, or leave the key out when none was declared."""
    if version is None:
        document.pop("stac_version", None)
    else:
        document["stac_version"] = version
