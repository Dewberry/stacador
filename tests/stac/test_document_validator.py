"""Check validator dispatch and optional pystac schema validation."""

import json
from pathlib import Path

import pytest

from stacador.stac.validate import DocumentValidator, StacValid

EXPECTED = Path(__file__).parents[1] / "data/out_expected/project-lifecycle"
ITEM = {
    "type": "Feature",
    "stac_version": "1.1.0",
    "id": "i",
    "geometry": None,
    "properties": {"datetime": None},
    "links": [],
    "assets": {"a": {"href": "a.tif", "roles": "data"}},
}


def test_the_schema_check_is_off_by_default() -> None:
    """A document our validators accept but the schema rejects passes unless the schema check is requested."""
    assert DocumentValidator.raising().item(ITEM)
    with pytest.raises(ValueError, match="pystac schema check"):
        DocumentValidator(StacValid(valid_failfast=True, strict_schemas=True)).item(ITEM)


def test_our_own_checks_run_with_and_without_the_schema_check() -> None:
    """A document our validators reject is rejected either way."""
    for validator in (
        DocumentValidator.raising(),
        DocumentValidator(StacValid(valid_failfast=True, strict_schemas=True)),
    ):
        with pytest.raises(ValueError, match="description"):
            validator.catalog({"type": "Catalog", "stac_version": "1.1.0", "id": "c", "description": "", "links": []})


def test_document_dispatches_on_type() -> None:
    """`document` checks whatever kind of STAC document it is given and refuses anything else."""
    with pytest.raises(ValueError, match="Not a STAC"):
        DocumentValidator.raising().document({"type": "Other"})
    with pytest.raises(ValueError, match="Item"):
        DocumentValidator.raising().document({"type": "Feature"})


def test_every_published_document_passes_the_schema_check() -> None:
    """Validate every generated STAC document against the strict schema."""
    for path in sorted(EXPECTED.rglob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("type") in {"Catalog", "Collection", "Feature"}:
            DocumentValidator(StacValid(valid_failfast=True, strict_schemas=True)).document(document)
