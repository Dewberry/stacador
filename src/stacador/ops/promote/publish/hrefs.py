"""Check that every href in the staged promotion metadata points at something that will exist."""

import json

from stacador.constants import PARQUET_TYPE, PROMOTED_FROM_REL, PROMOTION_LOG_REL, STAC_DOCUMENT_TYPES
from stacador.ops.datafiles.units import copy_unit
from stacador.ops.promote.publish.context import PublicationContext
from stacador.ops.promote.publish.staged_files import StagedFiles
from stacador.stac.published import parquet_items
from stacador.utils.paths import external, is_store_href, resolve


class StagedHrefChecker:
    """Find hrefs in the staged metadata that point at nothing staged, copied, or already present at the target."""

    def __init__(self, context: PublicationContext, staged: StagedFiles) -> None:
        """Work out which target URLs will exist and which are already reported as missing."""
        plan = context.plan
        self.staged = staged
        self.store = context.store
        self.target_root = context.target_root
        self.present = set(staged.files) | plan.output_hrefs
        self.present.update(plan.targets.values())
        self.present.add(context.target_catalog)
        # Already reported in broken-hrefs.csv, since they were missing before promotion started.
        self.known_missing = {
            target for urls in plan.missing.values() for url in urls if (target := plan.asset_target(url)) is not None
        }
        self.broken: list[str] = []
        self._exists: dict[str, bool] = {}

    def check(self) -> list[str]:
        """Return each broken href with the document that holds it."""
        for url, (content, content_type) in self.staged.files.items():
            if content_type in STAC_DOCUMENT_TYPES:
                document = json.loads(content)
                for link in document.get("links", []):
                    if link.get("rel") not in {PROMOTED_FROM_REL, PROMOTION_LOG_REL}:
                        self._check(url, link["href"])
                for asset in document.get("assets", {}).values():
                    self._check(url, asset["href"])
            elif content_type == PARQUET_TYPE:
                for item in parquet_items(content):
                    for link in item["links"]:
                        self._check(url, link["href"])
                    for asset in item["assets"].values():
                        self._check(url, asset["href"])
        return self.broken

    def _check(self, document_url: str, href: str) -> None:
        if not is_store_href(href):
            return
        url = resolve(document_url, href)
        if not url.startswith(self.target_root) or url in self.known_missing:
            return
        candidate = copy_unit(url)
        if candidate in self.present or any(
            path.startswith(candidate) for path in self.present if candidate.endswith("/")
        ):
            return
        if candidate not in self._exists:
            self._exists[candidate] = self.store.stat(candidate) is not None or bool(
                self.store.list(candidate.rstrip("/") + "/")
            )
        if not self._exists[candidate]:
            self.broken.append(f"{external(url)} (from {external(document_url)})")
