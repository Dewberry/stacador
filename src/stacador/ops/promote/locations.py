"""Where one promotion tier reads from and writes to, and the URL arithmetic that follows from it."""

import os
from dataclasses import dataclass
from typing import Self
from urllib.parse import urlsplit

from stacador.constants import LATEST_VERSION_REL
from stacador.ops.configs.catalog import CatalogConfig, Location, PromotionTier
from stacador.semver import SemVerSeries
from stacador.stac import layout
from stacador.stac.published import PublishedCollection
from stacador.utils.paths import external, normalize, resolve
from stacador.utils.schema import json_object
from stacador.utils.store import Store


def location_url(location: Location) -> str:
    """Return a directory URL with a trailing slash."""
    url = location.value if location.is_s3 else location.local_path.as_uri()
    return normalize(url).rstrip("/") + "/"


def _base_root(catalog: CatalogConfig) -> str:
    """Return the root mirrored into every tier."""
    locations = [catalog.output, *catalog.collection_roots]
    if catalog.output.is_s3:
        root = f"s3://{catalog.output.bucket}/"
    else:
        root = (
            "file://" + os.path.commonpath([location.local_path.as_posix() for location in locations]).rstrip("/") + "/"
        )
    outside = [location.value for location in locations if not location_url(location).startswith(root)]
    if outside:
        raise ValueError(f"Promotion mirrors everything under {root}. These locations are outside it: {outside}")
    return root


@dataclass(frozen=True)
class TierLocations:
    """The folders a promotion run reads from and writes to, all as directory URLs ending in `/`.

    The first tier reads the build output and each later tier reads the tier before it. Every tier mirrors the
    paths below `base_root`, so a Collection keeps the same relative path in every tier.

    Attributes:
        tier: The tier being promoted into.
        previous: The tier it reads from, or None for the first tier.
        base_root: The root mirrored into every tier, such as `s3://bucket/` or a common local folder.
        source_root: Where this run reads. The base root for the first tier, else the previous tier's `out_root`.
        target_root: Where this run writes, the tier's `out_root`.
        stac_rel: The output catalog's folder relative to `base_root`.
    """

    tier: PromotionTier
    previous: PromotionTier | None
    base_root: str
    source_root: str
    target_root: str
    stac_rel: str

    @classmethod
    def for_tier(cls, catalog: CatalogConfig, tier_title: str) -> Self:
        """Work out and check the locations of one tier.

        Args:
            catalog: The loaded catalog.
            tier_title: The `title` of a tier under `promotion`.

        Raises:
            ValueError: The tier is unknown, a location is outside the mirrored root, the tier's `out_root`
                overlaps a build input or output, or it contains its own source.
        """
        tiers = list(catalog.promotion_tiers)
        index = next((position for position, tier in enumerate(tiers) if tier.title == tier_title), None)
        if index is None:
            raise ValueError(f"Tier {tier_title!r} is not in catalog.yaml promotion: {[tier.title for tier in tiers]}")
        tier = tiers[index]
        previous = tiers[index - 1] if index > 0 else None
        base_root = _base_root(catalog)
        source_root = base_root if previous is None else location_url(previous.out_root)
        target_root = location_url(tier.out_root)
        for location in [catalog.output, *catalog.collection_roots]:
            url = location_url(location)
            if target_root.startswith(url) or url.startswith(target_root):
                raise ValueError(f"Tier {tier.title} out_root overlaps {location.value}")
        if source_root.startswith(target_root):
            raise ValueError(f"Tier {tier.title} out_root contains its source {source_root}")
        stac_rel = location_url(catalog.output)[len(base_root) :]
        return cls(tier, previous, base_root, source_root, target_root, stac_rel)

    @property
    def source_stac(self) -> str:
        """The folder of the source catalog."""
        return self.source_root + self.stac_rel

    @property
    def target_stac(self) -> str:
        """The folder this run publishes its catalog and Collections into."""
        return self.target_root + self.stac_rel

    @property
    def metalog(self) -> str:
        """The folder of this tier's run records."""
        return self.target_root + "metalog/"

    def tmp_dir(self, run_id: str) -> str:
        """Return the folder one run stages its files in before publishing them."""
        return f"{self.target_root}tmp/promote.{run_id}/"

    def relative(self, location: Location) -> str:
        """Return a location's path below the mirrored root."""
        return location_url(location)[len(self.base_root) :]

    def relative_roots(self, doc: PublishedCollection) -> list[str]:
        """Return a Collection's recorded input roots as paths below the mirrored root."""
        roots = []
        for root in doc.recorded_roots:
            if urlsplit(root).scheme:
                url = normalize(root)
                if not url.startswith(self.base_root):
                    continue
                root = url[len(self.base_root) :]
            roots.append(root.strip("/") + "/")
        return roots

    def source_catalog_url(self, store: Store, root_file: str, series: SemVerSeries) -> str:
        """Return the catalog this run promotes.

        The first tier follows the `latest-version` link of the build output's stable root. Each later tier
        takes the newest versioned catalog of the tier before it.

        Raises:
            ValueError: The stable root is missing or has no single `latest-version` link, that link does not
                name a catalog of the `series`, or the previous tier has no versioned catalog.
        """
        if self.previous is None:
            root_url = self.source_stac + root_file
            if store.stat(root_url) is None:
                raise ValueError(f"No stable root catalog at {external(root_url)}. Build first.")
            links = [
                link
                for link in json_object(store.read(root_url), root_url).get("links", [])
                if isinstance(link, dict)
                and link.get("rel") == LATEST_VERSION_REL
                and isinstance(link.get("href"), str)
            ]
            if len(links) != 1:
                raise ValueError(f"{external(root_url)} must have exactly one latest-version link, found {len(links)}")
            url = resolve(root_url, links[0]["href"])
            version = layout.catalog_version(url)
            if not series.contains(version):
                raise ValueError(f"latest-version {external(url)} in {external(root_url)} is not a {series} catalog")
            return url
        versions = [
            (version, url) for url in store.list_dir(self.source_stac) if (version := layout.catalog_version(url))
        ]
        if not versions:
            raise ValueError(f"Tier {self.previous.title} has no catalog-v*.json in {external(self.source_stac)}")
        return max(versions)[1]
