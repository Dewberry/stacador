"""Build, clear, and promote STAC metadata for flood simulation input data.

`build_catalog`, `clear_catalog`, and `promote_catalog` are the supported workflow entry points. They are the same
functions as `stacador.ops.build.build`, `stacador.ops.clear.clear`, and `stacador.ops.promote.promote`, with distinct
names because `build`, `clear`, and `promote` are also subpackage names. Each takes a catalog.yaml path or a
`CatalogConfig` and exposes options described in its function docstring. The remaining exported classes support loading
configuration, inspecting results, supplying storage, and catching documented errors. The names in `stacador.__all__`
form the supported compatibility boundary. Other generated API pages are implementation reference, not public promises.

The library does not configure logging. It logs to the `stacador` logger, which has a `NullHandler`, so an application
chooses where the records go. `configure_logging` is the console format the `cdor` command uses.
"""

import logging

from stacador.ops.build import BuildWarningError, CatalogPlan, PlannedCollection
from stacador.ops.build import build as build_catalog
from stacador.ops.clear import clear as clear_catalog
from stacador.ops.configs.catalog import (
    CatalogConfig,
    CatalogSkeleton,
    CollectionGroup,
    GitHubCatalogSkeletonSource,
    Location,
    PromotionTier,
)
from stacador.ops.configs.collection import CollectionConfig
from stacador.ops.promote import PromotionError, PromotionResult
from stacador.ops.promote import promote as promote_catalog
from stacador.process_mgmt.summary import CollectionResult, OperationSummary
from stacador.stac.validate import StacValid, ValidationError
from stacador.utils.log import configure_logging
from stacador.utils.store import Stat, Store

logging.getLogger(__name__).addHandler(logging.NullHandler())

__all__ = [
    "BuildWarningError",
    "CatalogConfig",
    "CatalogPlan",
    "CatalogSkeleton",
    "CollectionConfig",
    "CollectionGroup",
    "CollectionResult",
    "GitHubCatalogSkeletonSource",
    "Location",
    "OperationSummary",
    "PlannedCollection",
    "PromotionError",
    "PromotionResult",
    "PromotionTier",
    "Stat",
    "StacValid",
    "Store",
    "ValidationError",
    "build_catalog",
    "clear_catalog",
    "configure_logging",
    "promote_catalog",
]
