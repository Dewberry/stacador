"""Reset selected Collections to empty version 0.1 outputs, changing only files that still match what clear listed."""

import logging
import posixpath
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from stacador.constants import BUILD_CATALOG_TYPE
from stacador.ops.clear.existing import belongs_to_collection, is_generated_item, linked_items
from stacador.ops.clear.outputs import LocalOutput, Output, S3Output, Token
from stacador.ops.clear.targets import INITIAL_FILE, ClearTarget, check_overlap, find_targets
from stacador.ops.configs.catalog import CatalogConfig
from stacador.ops.configs.selection import narrow, select
from stacador.process_mgmt.metalog import OperationRun
from stacador.process_mgmt.summary import CollectionResult, OperationSummary
from stacador.semver import SemVer
from stacador.stac import layout
from stacador.stac.catalogs import Catalog
from stacador.stac.collections import Collection
from stacador.stac.links import relinked
from stacador.stac.navigation import (
    newest_collection,
    point_catalog_children,
    preserve_navigation,
    refresh_child_links,
    set_predecessors,
    stable_catalog_document,
    update_parent_links,
)
from stacador.stac.serialize import serialize_json
from stacador.stac.validate import DocumentValidator
from stacador.utils.schema import json_object
from stacador.utils.store import Store

LOGGER = logging.getLogger("stacador.clear.run")


@dataclass
class _Plan:
    target: ClearTarget
    folder: str
    owned: dict[str, Token]
    replacement: str
    previous: bytes | None
    document: Collection
    nested: dict[Path, tuple[SemVer, str]]


@dataclass
class _Update:
    """An unselected parent, or a catalog file clear writes: replaced in place, or created when `token` is None."""

    name: str
    token: Token | None
    previous: bytes | None
    body: bytes


def _folder(directory: Path) -> str:
    return "" if directory == Path(".") else directory.as_posix()


def clear(
    catalog: str | Path | CatalogConfig,
    *,
    all_collections: bool = False,
    collection: str | None = None,
    dry_run: bool = False,
    confirm: Callable[[], None] | None = None,
    store: Store | None = None,
    summary: OperationSummary | None = None,
) -> tuple[CollectionResult, ...]:
    """Delete the generated outputs of selected Collections and write an empty version `0.1` in their place.

    Input data, the skeleton, unselected children, unrecognized files, and `PrebuiltCollection`
    Collections are left alone. Parent and catalog links are repointed at the new `0.1`.

    This function does not prompt. Pass `confirm` to ask first, as the CLI does unless `--yes` is given.

    Args:
        catalog: Local path or `s3://` URI of catalog.yaml, or a `CatalogConfig` built in code.
        all_collections: Clear every configured Collection. Exactly one of this and `collection` is required.
        collection: A `collection_solo_roots` entry or `collection_groups` name, copied exactly from catalog.yaml.
        dry_run: Log what would be deleted and change nothing.
        confirm: Called once after the preview and before any deletion. Raise from it to cancel.
        store: Storage access, local and S3. Defaults to a new `Store`.
        summary: When given, receives one result per Collection cleared or, during a dry run, selected to clear.

    Returns:
        One `CollectionResult` per Collection that was (or in a dry run would be) cleared. Empty when the
        selection holds no configured Collections.

    Raises:
        ValueError: Neither or both of `all_collections` and `collection` were given, or the selection is
            invalid, or the target overlaps another root, or the outputs changed after the preview.
    """
    store = store or Store()
    client = store.client
    config = catalog if isinstance(catalog, CatalogConfig) else CatalogConfig.from_file(catalog, client)
    if all_collections == (collection is not None):
        raise ValueError("Select exactly one of --all or --collection")
    selected = narrow(config, select(config, collection) if collection is not None else None)
    validator = DocumentValidator(config.stac_valid, config.out_stac_version)
    with TemporaryDirectory(prefix="stacador-clear-") as temp:
        targets = find_targets(selected, Path(temp), client, validator)
    validator.finish()
    if not targets:
        LOGGER.info("No configured Collections to clear")
        return ()
    for target in targets:
        check_overlap(config, target.relative_directory)
    output = S3Output(client, config.output) if config.output.is_s3 else LocalOutput(config.output.local_path)
    arguments = {"all": all_collections, "collection": collection, "dry_run": dry_run}
    with OperationRun(store, "clear", config.metalog_url, config.lock_root_url, arguments, dry_run=dry_run) as record:
        record.acquire()
        clearer = _Clearer(config, targets, output, validator, record)
        clearer.run(dry_run, confirm)
        record.summary = {"collections cleared": [plan.target.collection_id for plan in clearer.plans]}
    results = tuple(
        CollectionResult(
            plan.target.collection_id, {"Count Files Deleted": len(plan.owned.keys() - {plan.replacement})}
        )
        for plan in clearer.plans
    )
    if summary is not None:
        summary.collections.extend(results)
    return results


class _Clearer:
    """Plan the empty Collections, parent and catalog edits, and deletions for the targets, then apply them safely."""

    def __init__(
        self,
        catalog: CatalogConfig,
        targets: list[ClearTarget],
        output: Output,
        validator: DocumentValidator,
        record: OperationRun | None = None,
    ) -> None:
        """Keep the selection, the output to clear, and what checks the documents written."""
        self.record = record
        self.validator = validator
        self.catalog = catalog
        self.targets = targets
        self.output = output
        self.selected = {target.relative_directory for target in targets}
        self.plans: list[_Plan] = []
        self.updates: list[_Update] = []

    def run(self, dry_run: bool, confirm: Callable[[], None] | None) -> None:
        """Plan everything, preview it, then write the new files and delete the old ones."""
        self.plans = [self._plan(target) for target in self.targets]
        self._keep_unselected_children()
        self._plan_parent_updates()
        self._plan_catalog_update()
        for plan in self.plans:
            self.validator.collection(plan.document.to_dict())
        self.validator.finish()
        self._log_preview(preview=dry_run or confirm is not None)
        if self.record is not None:
            self.record.plan({"collections": [plan.target.collection_id for plan in self.plans]})
        if dry_run:
            return
        if confirm is not None:
            confirm()
            self._check_unchanged()
        self._write()
        if self.record is not None:
            self.record.check(force=True)
        self._delete_owned()

    def _plan(self, target: ClearTarget) -> _Plan:
        """List the files a target owns and build its empty document with the navigation links kept."""
        output = self.output
        folder = _folder(target.relative_directory)
        listed = output.list(folder)
        owned, nested = self._owned_files(target, folder, listed)

        # Items linked from any of the Collection's versions are owned too.
        collections = {
            name: output.read(name, token)
            for name, token in owned.items()
            if name.rpartition("/")[0] == folder and layout.collection_version(name)
        }
        for name, content in collections.items():
            for item in linked_items(content, output.url(name)):
                item_name = "/".join(part for part in (folder, "items", item) if part)
                if item_name in listed:
                    owned[item_name] = listed[item_name]

        # The empty document keeps the navigation links of the newest published version.
        document = target.document.copy()
        current = newest_collection(collections)
        if current is not None:
            preserve_navigation(document, collections[current], output.url(current))
        replacement = "/".join(part for part in (folder, INITIAL_FILE) if part)
        return _Plan(target, folder, owned, replacement, collections.get(replacement), document, nested)

    def _owned_files(
        self, target: ClearTarget, folder: str, listed: dict[str, Token]
    ) -> tuple[dict[str, Token], dict[Path, tuple[SemVer, str]]]:
        """Pick the Collection documents and generated Item files from a listing, and the newest nested Collection files."""
        owned: dict[str, Token] = {}
        nested: dict[Path, tuple[SemVer, str]] = {}
        for name, token in listed.items():
            relative = PurePosixPath(name[len(folder) + 1 :] if folder else name)
            version = layout.collection_version(relative.name)
            if len(relative.parts) == 1:
                if version or layout.is_collection_edits(relative.name):
                    owned[name] = token
            elif version:
                child = target.relative_directory.joinpath(*relative.parent.parts)
                newest = (version, relative.name)
                nested[child] = max(newest, nested.get(child, newest))
            elif (
                len(relative.parts) == 2
                and relative.parts[0] == "items"
                and self._is_owned_item(relative, name, token, target)
            ):
                owned[name] = token
        return owned, nested

    def _is_owned_item(self, relative: PurePosixPath, name: str, token: Token, target: ClearTarget) -> bool:
        """Recognize a generated Item file by name, or an Item JSON whose content says it belongs to the Collection."""
        return is_generated_item(relative.name, target.collection_id) or (
            layout.is_item_file(relative.name)
            and relative.suffix.casefold() == ".json"
            and belongs_to_collection(self.output.read(name, token), target.collection_id)
        )

    def _keep_unselected_children(self) -> None:
        """Leave nested Collections that are not selected alone, and point child links at their newest version."""
        nested: dict[Path, tuple[SemVer, str]] = {}
        for plan in self.plans:
            for child, newest in plan.nested.items():
                nested[child] = max(newest, nested.get(child, newest))
        for directory in sorted(nested.keys() - self.selected):
            LOGGER.info("Preserving unselected Collection: %s", self.output.url(directory.as_posix()))
        for plan in self.plans:
            refresh_child_links(
                plan.document,
                plan.target.relative_directory,
                self.selected,
                lambda child: nested[child][1] if child in nested else None,
            )

    def _plan_parent_updates(self) -> None:
        """Point each selected Collection's parent at version 0.1, in place when the parent is not selected too."""
        by_directory = {plan.target.relative_directory: plan for plan in self.plans}
        children: dict[Path, list[Path]] = {}
        for directory in self.selected - {Path(".")}:
            children.setdefault(directory.parent, []).append(directory / INITIAL_FILE)
        for parent, links in children.items():
            if parent in by_directory:
                update_parent_links(
                    by_directory[parent].document, sorted(links), self.output.url(_folder(parent)), add_missing=True
                )
                continue
            listed = self.output.list(_folder(parent), recursive=False)
            name = newest_collection(list(listed))
            if name is None:
                continue
            previous = self.output.read(name, listed[name])
            raw = json_object(previous, self.output.url(name))
            self.validator.stamp_stac_version(raw, self.output.url(name))
            document = Collection.from_dict(raw)
            if update_parent_links(document, sorted(links), self.output.url(name)):
                self.updates.append(_Update(name, listed[name], previous, serialize_json(document.to_dict())))

    def _plan_catalog_update(self) -> None:
        """Write the next versioned catalog with the cleared Collections at version 0.1, and advance the stable root."""
        catalog = self.catalog
        root_files = self.output.list("", recursive=False)
        versions = {
            name: version
            for name in root_files
            if (version := layout.catalog_version(name)) is not None and catalog.out_catalog_series.contains(version)
        }
        if not versions:
            return
        newest = max(versions, key=lambda name: versions[name])
        raw = json_object(self.output.read(newest, root_files[newest]), self.output.url(newest))
        self.validator.stamp_stac_version(raw, self.output.url(newest))
        document = Catalog.from_dict(raw)
        files = {PurePosixPath(path.as_posix()): INITIAL_FILE for path in self.selected}
        if not point_catalog_children(document, files, catalog.output):
            return
        version_file = layout.catalog_file(catalog.out_catalog_series.next(versions.values()))
        document.links = [relinked(link, version_file) if link.rel == "self" else link for link in document.links]
        set_predecessors(document, [posixpath.basename(newest)])
        root_file = catalog.out_catalog_root_file
        root_token, previous_root = self._read_root_catalog(root_file)
        root = stable_catalog_document(
            document,
            Catalog.from_dict(json_object(previous_root, self.output.url(root_file))) if previous_root else None,
            root_file=root_file,
            version_file=version_file,
            catalog_type=BUILD_CATALOG_TYPE,
            ffrd=catalog.ffrd,
        )
        self.updates.append(_Update(version_file, None, None, serialize_json(document.to_dict())))
        self.updates.append(_Update(root_file, root_token, previous_root, serialize_json(root.to_dict())))

    def _read_root_catalog(self, root_file: str) -> tuple[Token | None, bytes | None]:
        """Read the stable root catalog with its token, or None for both when there is none yet."""
        token = self.output.list(posixpath.dirname(root_file), recursive=False).get(root_file)
        return token, self.output.read(root_file, token) if token is not None else None

    def _log_preview(self, *, preview: bool) -> None:
        """Log what will be cleared, and list every file when this is only a preview."""
        for plan in self.plans:
            LOGGER.info(
                "%s %s: %d generated files",
                "Would clear" if preview else "Clearing",
                self.output.url(plan.folder),
                len(plan.owned),
            )
            if preview:
                for name in sorted(plan.owned):
                    LOGGER.info("Would replace or delete %s", self.output.url(name))
                LOGGER.info("Would initialize %s", self.output.url(plan.replacement))
        for update in self.updates:
            LOGGER.info("%s nav links: %s", "Would update" if preview else "Updating", self.output.url(update.name))

    def _check_unchanged(self) -> None:
        """Stop before any write if something changed while the user read the preview."""
        for plan in self.plans:
            current = self.output.list(plan.folder)
            for name in plan.owned.keys() | {plan.replacement}:
                if current.get(name) != plan.owned.get(name):
                    raise ValueError(f"Collection output changed while preparing clear: {self.output.url(name)}")
        for update in self.updates:
            if self.output.list(update.name.rpartition("/")[0], recursive=False).get(update.name) != update.token:
                raise ValueError(f"Parent collection changed while preparing clear: {self.output.url(update.name)}")

    def _write(self) -> None:
        """Write the empty documents, then parents and the catalog, restoring earlier writes if a later one fails."""
        applied: list[tuple[str, bytes | None, Token]] = []
        try:
            for plan in self.plans:
                if self.record is not None:
                    self.record.check()
                body = serialize_json(plan.document.to_dict())
                token = self.output.put(plan.replacement, body, plan.owned.get(plan.replacement))
                applied.append((plan.replacement, plan.previous, token))
            for update in self.updates:
                applied.append((update.name, update.previous, self.output.put(update.name, update.body, update.token)))
        except BaseException:
            for name, previous, token in reversed(applied):
                try:
                    if previous is None:
                        self.output.delete(name, token)
                    else:
                        self.output.put(name, previous, token)
                except Exception:
                    LOGGER.exception("Could not restore %s", self.output.url(name))
            raise

    def _delete_owned(self) -> None:
        """Delete the old files, versioned Collection documents last so readers never see one whose Items are gone."""
        for plan in self.plans:
            if self.record is not None:
                self.record.check()
            for name, token in sorted(
                plan.owned.items(), key=lambda entry: (bool(layout.collection_version(entry[0])), entry[0])
            ):
                if name != plan.replacement:
                    self.output.delete(name, token)
            LOGGER.info("Initialized empty Collection: %s", self.output.url(plan.replacement))
