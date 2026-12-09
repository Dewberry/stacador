"""Check promotion publication files, catalogs, and write order."""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from stacador.constants import JSON_MEDIA_TYPE, VERSION_EXTENSION
from stacador.ops.cli import main
from stacador.ops.promote import promote
from stacador.ops.promote.history import PromotionError, TierHistory
from stacador.ops.promote.plan import Plan
from stacador.ops.promote.publish import TierPublication
from stacador.ops.promote.publish.catalogs import stable_catalog_document, tier_catalog_document
from stacador.ops.promote.publish.context import PublicationContext
from stacador.ops.promote.publish.staged_files import StagedFiles
from stacador.semver import SemVer
from stacador.stac.catalogs import Catalog
from stacador.stac.validate import DocumentValidator
from stacador.utils.store import Stat, Store

TESTS = Path(__file__).parents[1]
CATALOG = {"type": "Catalog", "stac_version": "1.1.0", "description": "Study", "links": []}


def _context(tmp_path: Path, doc_map: dict[str, str] | None = None) -> PublicationContext:
    root = f"file://{tmp_path.as_posix()}/tier/"
    plan = Plan(SemVer.from_str("1.3"), ["c"], {}, [], {}, {}, {"c": root + "stac/c/collection-v1.3.json"})
    return PublicationContext(plan, doc_map or {}, Store(), root, root + "stac/catalog-v1.3.json", "run-1")


def _locations(root: str = "file:///tier/", tmp_prefix: str = "promote.") -> SimpleNamespace:
    return SimpleNamespace(
        target_root=root,
        target_stac=root + "stac/",
        stac_rel="stac/",
        tmp_dir=lambda run_id: f"{root}tmp/{tmp_prefix}{run_id}/",
        tier=SimpleNamespace(title="test"),
    )


def test_publish_moves_every_staged_file_into_place_and_leaves_no_temp_files(tmp_path: Path) -> None:
    """Write each file through the temporary folder, then move it to its final URL."""
    root = f"file://{tmp_path.as_posix()}/tier/"
    staged = StagedFiles(root, Store())
    staged.add(root + "stac/c/collection-v1.3.json", b"{}", "application/json")

    staged.publish(f"file://{tmp_path.as_posix()}/tmp/")

    assert (tmp_path / "tier" / "stac" / "c" / "collection-v1.3.json").read_bytes() == b"{}"
    assert not [path for path in (tmp_path / "tmp").rglob("*") if path.is_file()]


def test_catalog_document_links_only_promoted_children_and_the_run_log(tmp_path: Path) -> None:
    """Version the catalog, keep child links that were promoted, and add the promoted-from and log links."""
    source_url = f"file://{tmp_path.as_posix()}/src/catalog.json"
    promoted = f"file://{tmp_path.as_posix()}/src/c/collection-v0.9.json"
    context = _context(tmp_path, {promoted: _collection_target(tmp_path)})
    source = Catalog.from_dict(
        {
            "type": "Catalog",
            "stac_version": "1.1.0",
            "id": "root",
            "description": "Root",
            "links": [
                {"rel": "child", "href": "c/collection-v0.9.json", "type": "application/json"},
                {"rel": "child", "href": "other/collection-v0.1.json", "type": "application/json"},
            ],
        }
    )

    document = tier_catalog_document(
        context,
        source,
        source_url,
        tier_title="test",
        log_url=context.target_root + "metalog/promote.run-1.COMPLETE.json",
    ).to_dict()

    assert document["version"] == "1.3"
    assert (document["promotion:run_id"], document["promotion:tier"]) == ("run-1", "test")
    rels = [(link["rel"], link["href"]) for link in document["links"]]
    assert rels[:3] == [
        ("self", "catalog-v1.3.json"),
        ("root", "catalog-v1.3.json"),
        ("child", "c/collection-v1.3.json"),
    ]
    assert [rel for rel, _ in rels[3:]] == ["promoted-from", "promotion-log"]
    assert source.links[0].href == "c/collection-v0.9.json"


def test_stable_catalog_document_keeps_old_children_and_moves_latest(tmp_path: Path) -> None:
    """Build the stable pointer from source metadata and the existing children, without reading bucket contents."""
    source = {
        "type": "Catalog",
        "stac_version": "1.1.0",
        "id": "study",
        "title": "Study",
        "description": "Promoted input catalog",
        "ffrd": {"catalog_type": "development", "specification_version": "0.1.0"},
        "links": [{"rel": "child", "href": "buildings/collection-v0.2.json"}],
    }
    existing = {
        "type": "Catalog",
        "stac_version": "1.1.0",
        "id": "old-root",
        "description": "Old root",
        "links": [
            {"rel": "self", "href": "./catalog.json", "type": "application/json"},
            {"rel": "child", "href": "./catalog-v.1.2.json", "type": "application/json"},
            {"rel": "latest-version", "href": "./catalog-v.1.2.json", "type": "application/json"},
            {"rel": "child", "href": "./manually-kept.json", "type": "application/json"},
        ],
    }

    document = stable_catalog_document(
        _context(tmp_path),
        Catalog.from_dict(source),
        Catalog.from_dict(existing),
        tier_title="test",
        root_file="catalog.json",
        ffrd=True,
    ).to_dict()

    assert document == {
        **source,
        "id": "study_root",
        "ffrd": {"catalog_type": "test", "specification_version": "0.1.0"},
        "stac_extensions": [VERSION_EXTENSION],
        "links": [
            {"rel": "self", "href": "./catalog.json", "type": "application/json"},
            {"rel": "root", "href": "./catalog.json", "type": "application/json"},
            {"rel": "child", "href": "./catalog-v.1.2.json", "type": "application/json"},
            {"rel": "child", "href": "./manually-kept.json", "type": "application/json"},
            {"rel": "child", "href": "./catalog-v1.3.json", "type": "application/json"},
            {"rel": "latest-version", "href": "./catalog-v1.3.json", "type": "application/json"},
            {"rel": "predecessor-version", "href": "./catalog-v.1.2.json", "type": "application/json"},
        ],
    }
    assert existing["links"][2]["rel"] == "latest-version"


def test_stable_catalog_document_can_disable_ffrd_metadata(tmp_path: Path) -> None:
    """An explicit false mode does not regenerate FFRD metadata from the source document."""
    source = Catalog.from_dict(
        {
            "type": "Catalog",
            "stac_version": "1.1.0",
            "id": "study",
            "description": "Study",
            "ffrd": {"catalog_type": "development"},
            "links": [],
        }
    )

    document = stable_catalog_document(
        _context(tmp_path), source, None, tier_title="test", root_file="catalog.json", ffrd=False
    )

    assert "ffrd" not in document.to_dict()


def test_stable_catalog_links_are_relative_to_a_nested_root_file(tmp_path: Path) -> None:
    """Point a root below the catalog folder up at the versioned catalog, and keep a child that is already linked once."""
    base = {"type": "Catalog", "stac_version": "1.1.0", "description": "Study"}
    existing = Catalog.from_dict(
        {**base, "id": "old", "links": [{"rel": "child", "href": "../catalog-v1.3.json", "type": "application/json"}]}
    )

    document = stable_catalog_document(
        _context(tmp_path),
        Catalog.from_dict({**base, "id": "study", "links": []}),
        existing,
        tier_title="test",
        root_file="pointers/catalog.json",
    )

    assert [(link.rel, link.href) for link in document.links] == [
        ("self", "./catalog.json"),
        ("root", "./catalog.json"),
        ("child", "../catalog-v1.3.json"),
        ("latest-version", "../catalog-v1.3.json"),
    ]
    assert "ffrd" not in document.to_dict()


class _RecordingStore(Store):
    """A local store that notes each write and move."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[str, str]] = []

    def write(self, url: str, content: bytes, content_type: str | None = None) -> None:
        self.events.append(("write", url))
        super().write(url, content, content_type)

    def move(self, source: str, target: str) -> None:
        self.events.append(("move", f"{source} -> {target}"))
        super().move(source, target)


def test_publish_writes_the_versioned_catalog_then_stages_and_moves_the_stable_root() -> None:
    """Nothing makes the version visible until its catalog exists, and the stable root moves last."""
    events: list[tuple[str, str]] = []

    class FakeStore:
        def stat(self, url: str) -> Stat | None:
            return Stat(2, None, "20260101T000000Z")

        def read(self, url: str) -> bytes:
            return (
                b'{"type": "Catalog", "stac_version": "1.1.0", "id": "study_root", "description": "Study", "links": []}'
            )

        def list(self, prefix_url: str) -> dict[str, Stat]:
            return {}

        def write(self, url: str, content: bytes, content_type: str | None = None) -> None:
            events.append(("write", url))

        def move(self, source: str, target: str) -> None:
            events.append(("move", f"{source} -> {target}"))

    locations = _locations()
    published = SimpleNamespace(collections={}, document=Catalog.from_dict(dict(CATALOG, id="study")))
    plan = Plan(SemVer.from_str("1.3"), [], {}, [], {}, {}, {})
    publication = TierPublication(
        plan,
        published,  # type: ignore[arg-type]
        {},
        locations,  # type: ignore[arg-type]
        FakeStore(),  # type: ignore[arg-type]
        DocumentValidator.raising(),
        run_id="run-1",
        source_catalog_url="file:///dev/stac/catalog.json",
        log_url="file:///tier/metalog/promote.run-1.COMPLETE.json",
        root_file="catalog.json",
    )

    publication.stage()
    result = publication.publish()

    assert result.catalog_url == "file:///tier/stac/catalog-v1.3.json"
    assert events == [
        ("write", "file:///tier/stac/catalog-v1.3.json"),
        ("write", "file:///tier/tmp/promote.run-1/stac/catalog.json"),
        ("move", "file:///tier/tmp/promote.run-1/stac/catalog.json -> file:///tier/stac/catalog.json"),
    ]


def test_a_promotion_cleans_up_when_lock_acquisition_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace an owned LOCK with ERR even when lock acquisition itself fails."""
    catalog = _built_project(tmp_path)

    def fail_during_acquire(history: TierHistory) -> None:
        history.store.write(history.locks.url("LOCK"), b"{}", JSON_MEDIA_TYPE)
        history.lock_written = True
        raise RuntimeError("relist failed")

    monkeypatch.setattr(TierHistory, "acquire", fail_during_acquire)

    with pytest.raises(RuntimeError, match="relist failed"):
        promote(catalog, tier_title="prod", run_id="20260101T000000Z.000")

    assert list((tmp_path / "out/metalog").glob("*.LOCK.json")) == []
    records = list((tmp_path / "tier/metalog").glob("*.json"))
    assert [path.name for path in records if "ERR" in path.name] == ["promote.20260101T000000Z.000.ERR.json"]


def test_a_promotion_moves_the_stable_root_before_it_writes_the_complete_record(tmp_path: Path) -> None:
    """Write COMPLETE only after the versioned catalog and the stable root are in the tier."""
    catalog = _built_project(tmp_path)
    store = _RecordingStore()

    promote(catalog, tier_title="prod", store=store)

    steps = [f"{kind} {url}" for kind, url in store.events]
    versioned = next(
        i for i, step in enumerate(steps) if step.startswith("write") and step.endswith("catalog-v2.0.json")
    )
    stable = next(
        i for i, step in enumerate(steps) if step.startswith("move") and step.endswith("pointers/catalog.json")
    )
    complete = next(i for i, step in enumerate(steps) if step.endswith(".COMPLETE.json"))
    assert versioned < stable < complete


def _built_project(tmp_path: Path) -> Path:
    """Build a small catalog with one promotion tier and return its catalog.yaml."""
    shutil.copytree(TESTS / "data/in/project-root/locations", tmp_path / "in/locations")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(
        "out_catalog_root: out\nout_catalog_root_file: pointers/catalog.json\nout_catalog_semver_pattern: 0.x\n"
        "out_stac_version: 1.1.0\nout_catalog_descriptors: {id: study, title: Study, description: A study}\n"
        "collection_solo_roots: [in/locations/]\n"
        "promotion:\n  - title: prod\n    out_root: tier\n    semver_pattern: 2.x\n",
        encoding="utf-8",
    )
    assert main(["build", str(catalog), "--format", "json"]) == 0
    return catalog


def test_stage_stops_when_a_staged_document_links_to_nothing(tmp_path: Path) -> None:
    """Raise before anything is published when a staged link has no target."""
    root = f"file://{tmp_path.as_posix()}/tier/"
    locations = _locations(root, tmp_prefix="")
    published = SimpleNamespace(collections={}, document=Catalog.from_dict(dict(CATALOG, id="study")))
    publication = TierPublication(
        Plan(SemVer.from_str("1.3"), [], {}, [], {}, {}, {}),
        published,  # type: ignore[arg-type]
        {},
        locations,  # type: ignore[arg-type]
        Store(),
        DocumentValidator.raising(),
        run_id="run-1",
        source_catalog_url="file:///dev/stac/catalog.json",
        log_url=root + "metalog/promote.run-1.COMPLETE.json",
        root_file="catalog.json",
    )
    document = dict(CATALOG, id="c", links=[{"rel": "related", "href": "missing.json"}])
    publication.staged.add(root + "stac/c.json", json.dumps(document).encode(), JSON_MEDIA_TYPE)

    with pytest.raises(PromotionError, match="point at nothing"):
        publication.stage()


def test_a_dry_run_stages_the_metadata_and_publishes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the rewrite and the Href check on a dry run, but never move anything into the tier."""
    catalog = _built_project(tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(TierPublication, "stage", lambda self: calls.append("stage"))
    monkeypatch.setattr(TierPublication, "publish", lambda self: calls.append("publish"))

    result = promote(catalog, tier_title="prod", dry_run=True)

    assert (result.dry_run, calls) == (True, ["stage"])
    assert not (tmp_path / "tier").exists()


def _collection_target(tmp_path: Path) -> str:
    """Return where the promoted Collection lands."""
    return f"file://{tmp_path.as_posix()}/tier/stac/c/collection-v1.3.json"
