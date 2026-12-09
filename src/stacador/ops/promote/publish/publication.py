"""Publish one promotion run's metadata into a tier: rewrite, validate, check hrefs, then move files and catalogs in."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from stacador.constants import JSON_MEDIA_TYPE, PARQUET_TYPE, PROMOTION_ERROR_PREVIEW_LIMIT, STAC_DOCUMENT_TYPES
from stacador.ops.promote.history import PromotionError
from stacador.ops.promote.locations import TierLocations
from stacador.ops.promote.plan import Plan
from stacador.ops.promote.publish.catalogs import stable_catalog_document, tier_catalog_document
from stacador.ops.promote.publish.context import PublicationContext
from stacador.ops.promote.publish.hrefs import StagedHrefChecker
from stacador.ops.promote.publish.rewrite import CollectionRewriter
from stacador.ops.promote.publish.staged_files import StagedFiles
from stacador.stac import layout
from stacador.stac.catalogs import Catalog
from stacador.stac.published import PublishedCatalog, parquet_items
from stacador.stac.serialize import serialize_json
from stacador.stac.validate import DocumentValidator, Problem
from stacador.utils.schema import json_object
from stacador.utils.store import Store


@dataclass(frozen=True)
class Published:
    """What a published run left in the tier.

    Attributes:
        catalog_url: The versioned catalog the run wrote.
        files_written: How many staged metadata files were moved into place.
    """

    catalog_url: str
    files_written: int


class TierPublication:
    """The metadata half of a promotion run: `stage()` prepares and checks it, `publish()` makes it visible."""

    def __init__(
        self,
        plan: Plan,
        published: PublishedCatalog,
        roots: Mapping[str, Sequence[str]],
        locations: TierLocations,
        store: Store,
        validator: DocumentValidator,
        *,
        run_id: str,
        source_catalog_url: str,
        log_url: str,
        root_file: str,
        ffrd: bool = False,
        source_warnings: Mapping[str, Sequence[Problem]] | None = None,
    ) -> None:
        """Work out the versioned catalog URL and start with nothing staged.

        Args:
            plan: What the run decided to promote and copy.
            published: The source catalog and its Collections.
            roots: Each source Collection key mapped to the roots it was built from.
            locations: Where the tier and its metalog live.
            store: Storage access.
            validator: What checks the documents before they are published.
            run_id: The run's identifier, which stamps every promoted Collection.
            source_catalog_url: The catalog being promoted.
            log_url: The run's COMPLETE record, which the versioned catalog links to.
            root_file: The file name of the tier's stable root catalog.
            ffrd: Whether to generate FFRD root metadata.
            source_warnings: The validation warnings of each source Collection, to report in its Warnings Item.
        """
        self.published = published
        self.roots = roots
        self.locations = locations
        self.store = store
        self.validator = validator
        self.run_id = run_id
        self.source_catalog_url = source_catalog_url
        self.log_url = log_url
        self.root_file = root_file
        self.ffrd = ffrd
        doc_map = {
            url: plan.targets[key]
            for key in published.collections
            if plan.targets.get(key)
            for url in published.aliases(key)
        }
        self.context = PublicationContext(
            plan,
            doc_map,
            store,
            locations.target_root,
            locations.target_stac + layout.catalog_file(plan.version),
            run_id,
            source_warnings or {},
        )
        self.staged = StagedFiles(locations.target_root, store)

    def stage(self) -> None:
        """Rewrite every promoted Collection and check the result, so a fatal problem stops the run before it publishes.

        Raises:
            PromotionError: A promoted href would point at nothing.
        """
        for key in self.context.plan.promoted:
            CollectionRewriter(self.published.collections[key], self.roots[key], self.context, self.staged).rewrite()
        self._validate_staged()
        self.validator.finish()
        broken = StagedHrefChecker(self.context, self.staged).check()
        if broken:
            preview = broken[:PROMOTION_ERROR_PREVIEW_LIMIT]
            raise PromotionError(f"{len(broken)} promoted hrefs point at nothing: {preview}")

    def publish(self) -> Published:
        """Move staged files into place, write the versioned catalog, then replace the stable root."""
        context, locations = self.context, self.locations
        tier_title = locations.tier.title
        tmp_dir = locations.tmp_dir(self.run_id)
        self.staged.publish(tmp_dir)
        document = tier_catalog_document(
            context, self.published.document, self.source_catalog_url, tier_title=tier_title, log_url=self.log_url
        )
        self.validator.catalog(document.to_dict())
        self.validator.finish()
        self.store.write(context.target_catalog, serialize_json(document.to_dict()), JSON_MEDIA_TYPE)
        stable_catalog = locations.target_stac + self.root_file
        existing = (
            Catalog.from_dict(json_object(self.store.read(stable_catalog), stable_catalog))
            if self.store.stat(stable_catalog)
            else None
        )
        stable_document = stable_catalog_document(
            context,
            self.published.document,
            existing,
            tier_title=tier_title,
            root_file=self.root_file,
            ffrd=self.ffrd,
        )
        self.validator.catalog(stable_document.to_dict())
        self.validator.finish()
        staged_catalog = tmp_dir + locations.stac_rel + self.root_file
        self.store.write(staged_catalog, serialize_json(stable_document.to_dict()), JSON_MEDIA_TYPE)
        self.store.move(staged_catalog, stable_catalog)
        return Published(context.target_catalog, len(self.staged.files))

    def _validate_staged(self) -> None:
        """Check every staged Collection and Item document."""
        with self.validator.ignoring_warnings():
            for content, content_type in self.staged.files.values():
                if content_type in STAC_DOCUMENT_TYPES:
                    self.validator.document(json.loads(content))
                elif content_type == PARQUET_TYPE:
                    for item in parquet_items(content):
                        self.validator.item(item)
