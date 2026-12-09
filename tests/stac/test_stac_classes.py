"""Check exact STAC document round trips, including links and optional fields."""

import json
from pathlib import Path
from typing import Any

import pytest

from stacador.stac.catalogs import Catalog
from stacador.stac.collections import Collection
from stacador.stac.items import Item
from stacador.stac.links import Link
from stacador.stac.published import read_catalog

EXPECTED = Path(__file__).parents[1] / "data/out_expected/project-lifecycle"
CLASSES: dict[str, Any] = {"Feature": Item, "Collection": Collection, "Catalog": Catalog}


def test_every_published_document_round_trips() -> None:
    """Read and write every generated STAC document without changing it."""
    for path in sorted(EXPECTED.rglob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("type") in CLASSES:
            assert CLASSES[document["type"]].from_dict(document).to_dict() == document, path


def test_links_keep_the_href_as_written() -> None:
    """A relative `self` link stays relative, and a `root` link is not regenerated."""
    link = Link("self", "catalog.json", "application/json")
    assert link.to_dict() == {"rel": "self", "href": "catalog.json", "type": "application/json"}
    assert Link.from_dict({"rel": "child", "href": "./a/b.json"}).to_dict() == {"rel": "child", "href": "./a/b.json"}


def test_an_item_may_have_no_datetime_and_no_range() -> None:
    """The tool writes `datetime: null`, which pystac alone refuses."""
    item = Item(id="i", geometry=None, bbox=None, datetime=None, properties={})
    assert item.datetime is None
    assert item.to_dict()["properties"] == {"datetime": None}


def test_an_item_with_a_range_keeps_it() -> None:
    """A start and end datetime are written back."""
    document = {
        "type": "Feature",
        "stac_version": "1.1.0",
        "id": "i",
        "geometry": None,
        "properties": {
            "datetime": None,
            "start_datetime": "2020-01-01T00:00:00Z",
            "end_datetime": "2020-01-02T00:00:00Z",
        },
        "links": [],
        "assets": {},
    }
    assert Item.from_dict(document).to_dict() == document


def test_an_older_stac_version_is_kept_and_nothing_is_migrated() -> None:
    """A document that says 1.0.0 is written back as 1.0.0."""
    document = {"type": "Catalog", "stac_version": "1.0.0", "id": "c", "description": "d", "links": []}
    assert Catalog.from_dict(document).to_dict() == document


def test_a_collection_keeps_an_empty_assets_object() -> None:
    """Pystac drops `assets` when it is empty, and the files this tool writes keep it."""
    document = {
        "type": "Collection",
        "stac_version": "1.1.0",
        "id": "c",
        "description": "d",
        "license": "proprietary",
        "extent": {"spatial": {"bbox": [[0, 0, 1, 1]]}, "temporal": {"interval": [[None, None]]}},
        "links": [{"rel": "self", "href": "collection-v0.1.json"}],
        "assets": {},
        "version": "0.1",
    }
    assert Collection.from_dict(document).to_dict() == document


def test_reader_records_but_does_not_follow_parent_links() -> None:
    """Read downward from the catalog without requiring a stale parent Collection to exist."""
    root = "s3://bucket/stac/"
    catalog_url = root + "catalog-v0.1.json"
    collection_url = root + "child/collection-v0.1.json"
    documents = {
        catalog_url: b'{"type":"Catalog","stac_version":"1.1.0","id":"root","description":"root","links":'
        b'[{"rel":"child","href":"child/collection-v0.1.json","type":"application/json"}]}',
        collection_url: b'{"type":"Collection","stac_version":"1.1.0","id":"child",'
        b'"description":"child","license":"proprietary","extent":{"spatial":{"bbox":[[-180,-90,180,90]]},'
        b'"temporal":{"interval":[[null,null]]}},"links":[{"rel":"parent","href":"../missing.json",'
        b'"type":"application/json"}]}',
    }

    published = read_catalog(documents.__getitem__, catalog_url, root)

    assert list(published.collections) == ["child"]
    assert published.collections["child"].parent_url == root + "missing.json"


def test_reading_does_not_change_the_given_dict() -> None:
    """The caller's document is copied, not consumed."""
    document = {
        "type": "Catalog",
        "stac_version": "1.1.0",
        "id": "c",
        "description": "d",
        "links": [{"rel": "root", "href": "x"}],
    }
    before = json.dumps(document)
    Catalog.from_dict(document)
    assert json.dumps(document) == before


def test_a_document_without_stac_version_is_written_without_one() -> None:
    """Reading never fills in a version. The validator decides whether one may be stamped."""
    item = Item.from_dict({"type": "Feature", "id": "i", "geometry": None, "properties": {"datetime": None}})
    assert item.stac_version is None
    assert "stac_version" not in item.to_dict()


@pytest.mark.parametrize(
    "properties",
    [{}, {"datetime": None, "start_datetime": "2020-01-01T00:00:00Z"}, {"end_datetime": "2020-01-01T00:00:00Z"}],
)
def test_an_item_may_have_no_datetime_and_only_one_end_of_a_range(properties: dict[str, str | None]) -> None:
    """Read and write back whichever of the three fields were given, without asking for the others."""
    document = {"type": "Feature", "id": "i", "geometry": None, "properties": properties, "links": [], "assets": {}}
    written = Item.from_dict(document).to_dict()["properties"]
    assert {key: value for key, value in written.items() if value is not None and key != "datetime"} == {
        key: value for key, value in properties.items() if value is not None and key != "datetime"
    }
    assert written.get("datetime") is None
