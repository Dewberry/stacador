"""The facts about one promotion run that the rewriter, the href checker, and the catalog builders read."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from stacador.ops.promote.plan import Plan
from stacador.stac.validate import Problem
from stacador.utils.store import Store


@dataclass(frozen=True)
class PublicationContext:
    """What one run publishes into one tier.

    Attributes:
        plan: What the run decided to promote and copy.
        doc_map: Each source Collection URL mapped to its promoted URL.
        store: Storage access.
        target_root: The tier's root URL.
        target_catalog: The versioned catalog this run publishes.
        run_id: The run's identifier, which stamps every promoted Collection.
        validation_warnings: The warnings found in each source Collection's documents, by Collection key, to
            report in its Warnings Item.
    """

    plan: Plan
    doc_map: Mapping[str, str]
    store: Store
    target_root: str
    target_catalog: str
    run_id: str
    validation_warnings: Mapping[str, Sequence[Problem]] = field(default_factory=dict)
