"""Exercise build, clear, and promote through the public Python API."""

import json
from pathlib import Path

import pytest
import yaml

from stacador import (
    BuildWarningError,
    CatalogConfig,
    Store,
    ValidationError,
    build_catalog,
    clear_catalog,
    promote_catalog,
)
from stacador.constants import PROMOTION_WORKERS_MAX, PROMOTION_WORKERS_MIN


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, document: dict) -> None:
    path.write_text(json.dumps(document), encoding="utf-8")


def test_build_takes_a_config_built_in_code_and_a_store(catalog_file: Path) -> None:
    """A `CatalogConfig` replaces the path, and a dry run writes nothing."""
    document = yaml.safe_load(catalog_file.read_text(encoding="utf-8"))
    config = CatalogConfig.from_mapping(document, catalog_file)

    plan = build_catalog(config, dry_run=True, store=Store())

    assert plan.catalog is config
    assert not (catalog_file.parents[2] / "out_actual" / "build").exists()


def test_the_stac_valid_section_can_reject_warnings(catalog_file: Path) -> None:
    """`fail_on_untracked_asset` rejects the build, and the error carries the plan."""
    document = yaml.safe_load(catalog_file.read_text(encoding="utf-8"))
    document["stac_valid"] = {"fail_on_untracked_asset": True}

    with pytest.raises(BuildWarningError) as failure:
        build_catalog(CatalogConfig.from_mapping(document, catalog_file), dry_run=True)

    assert failure.value.plan.collections


def test_clear_returns_one_result_per_collection(catalog_file: Path) -> None:
    """Preview, then clear one Collection, and see it in both results."""
    build_catalog(catalog_file, output_format="json")

    preview = clear_catalog(catalog_file, collection="locations/", dry_run=True)
    cleared = clear_catalog(catalog_file, collection="locations/")

    assert [result.collection_id for result in preview] == ["locations"] == [result.collection_id for result in cleared]
    assert cleared[0].counts["Count Files Deleted"] > 0


def test_promote_returns_a_typed_result(catalog_file: Path) -> None:
    """A dry run changes nothing, a real run reports its counts, and a repeat has nothing to do."""
    build_catalog(catalog_file, output_format="json")

    plan = promote_catalog(catalog_file, tier_title="test", dry_run=True)
    result = promote_catalog(catalog_file, tier_title="test")
    again = promote_catalog(catalog_file, tier_title="test")

    assert plan.dry_run and plan.changed and plan.promoted
    assert result.counts["version"] == "1.0" and result.tier == "test"
    assert not again.changed and again.promoted == ()


def test_promote_preserves_an_older_version_in_existing_published_items(catalog_file: Path) -> None:
    """Promotion accepts older published Items because they already passed a stacador build."""
    build_catalog(catalog_file, output_format="json")
    root = catalog_file.parents[2] / "out_actual"
    item_path = next((root / "build").glob("locations/items/*blocks-high-pop-density*.json"))
    item = _read_json(item_path)
    item["stac_version"] = "1.0.0"
    _write_json(item_path, item)

    promote_catalog(catalog_file, tier_title="test")

    promoted = next(
        document
        for path in (root / "promote").rglob("*.json")
        if (document := _read_json(path)).get("id") == item["id"]
    )
    assert promoted["stac_version"] == "1.0.0"


@pytest.mark.parametrize("workers", [PROMOTION_WORKERS_MIN - 1, PROMOTION_WORKERS_MAX + 1, True])
def test_promote_rejects_invalid_worker_counts(catalog_file: Path, workers: int) -> None:
    """The Python API enforces the same worker bounds as the CLI."""
    with pytest.raises(ValueError, match="workers must be from"):
        promote_catalog(catalog_file, tier_title="test", workers=workers, dry_run=True)


def test_a_fatal_problem_in_an_ingested_document_raises_validation_error(tmp_path: Path) -> None:
    """The error is exported, so a caller can catch it and read every problem."""
    root = tmp_path / "packages" / "models"
    root.mkdir(parents=True)
    (root / "collection-config.yaml").write_text("description: Models\n", encoding="utf-8")
    (root / "collection.csv").write_text(
        "path,description,role,ruleset\nbad.json,Item,data,PrebuiltItem\n", encoding="utf-8"
    )
    (root / "bad.json").write_text(
        '{"type": "Feature", "stac_version": "1.1.0", "links": [], "assets": {}}', encoding="utf-8"
    )
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(
        "collection_solo_roots: [packages/models]\nout_catalog_root: output\nout_catalog_root_file: catalog.json\n"
        "out_catalog_semver_pattern: 0.x\nout_stac_version: 1.1.0\nout_catalog_descriptors:\n  id: c\n  title: C\n  description: C\n",
        encoding="utf-8",
    )

    with pytest.raises(ValidationError) as failure:
        build_catalog(catalog, dry_run=True)

    assert {problem.message for problem in failure.value.problems} >= {"STAC Item id must be a nonempty string"}


def test_promote_stops_on_a_fatal_problem_before_copying_any_data(catalog_file: Path) -> None:
    """A published Item with a bad bbox is reported by a dry run, and a real run writes no data."""
    build_catalog(catalog_file, output_format="json")
    built = catalog_file.parents[2] / "out_actual" / "build"
    item_path = next(built.glob("locations/items/*blocks-high-pop-density*.json"))
    document = _read_json(item_path)
    document["bbox"] = [1, 2]
    _write_json(item_path, document)

    with pytest.raises(ValidationError, match="four or six numbers"):
        promote_catalog(catalog_file, tier_title="test", dry_run=True)
    with pytest.raises(ValidationError, match="four or six numbers"):
        promote_catalog(catalog_file, tier_title="test")

    assert not list((catalog_file.parents[2] / "out_actual" / "promote").rglob("*.csv"))
    assert not list((catalog_file.parents[2] / "out_actual" / "promote").rglob("catalog*.json"))


def test_clear_writes_the_configured_stac_version(catalog_file: Path) -> None:
    """The empty Collection, its parent link edits, and the new catalogs all declare the configured version."""
    build_catalog(catalog_file, output_format="json")
    clear_catalog(catalog_file, collection="locations/")

    built = catalog_file.parents[2] / "out_actual" / "build"
    versions = {
        _read_json(path)["stac_version"]
        for path in built.rglob("*.json")
        if "metalog" not in path.relative_to(built).parts
    }

    assert versions == {"1.1.0"}


@pytest.mark.parametrize("warntoitem", [True, False])
def test_promote_reports_source_warnings_in_the_promoted_warnings_item(catalog_file: Path, warntoitem: bool) -> None:
    """A tolerated gap in a source Collection becomes a validation-warnings report, unless `valid_warntoitem` is off."""
    if not warntoitem:
        catalog_file.write_text(
            catalog_file.read_text(encoding="utf-8") + "\nstac_valid:\n  valid_warntoitem: false\n", encoding="utf-8"
        )
    build_catalog(catalog_file, output_format="json")
    root = catalog_file.parents[2] / "out_actual"
    collection_path = next((root / "build" / "locations").glob("collection-v*.json"))
    document = _read_json(collection_path)
    del document["title"]
    _write_json(collection_path, document)

    promote_catalog(catalog_file, tier_title="test")

    warnings_path = next((root / "promote").rglob("locations_warnings_*-v1.0.json"))
    warnings_item = _read_json(warnings_path)
    assert ("validation-warnings" in warnings_item["properties"]["warning-counts"]) is warntoitem
    assert ("validation-warnings.csv" in warnings_item["assets"]) is warntoitem


def test_promote_creates_a_warnings_item_when_the_source_had_none(catalog_file: Path) -> None:
    """A Collection with no warnings of its own still gets one for what promotion found."""
    build_catalog(catalog_file, output_format="json")
    root = catalog_file.parents[2] / "out_actual"
    assert not list((root / "build" / "surfaces").rglob("*warnings*.json"))
    collection_path = next((root / "build" / "surfaces").glob("collection-v*.json"))
    document = _read_json(collection_path)
    del document["title"]
    _write_json(collection_path, document)

    promote_catalog(catalog_file, tier_title="test")

    created = _read_json(next((root / "promote").rglob("surfaces_warnings_*-v1.0.json")))
    assert created["properties"]["warning-counts"] == {"validation-warnings": 1}
    assert "collection" in {link["rel"] for link in created["links"]}
