"""Attach companion files for explicitly declared assets."""

from collections.abc import Sequence

import pystac

from stacador.ops.build.inventory import CollectionFiles
from stacador.ops.build.items import asset_key_rules
from stacador.ops.build.paths import asset_key, local_asset_href
from stacador.ops.configs.collection import CollectionConfig
from stacador.ops.datafiles.sidecars import sidecar_candidates, stem_without_extension
from stacador.ops.provenance import SourceProvenance
from stacador.stac.collections import Collection
from stacador.stac.items import Item, create_asset


def attach_sidecars(
    config: CollectionConfig,
    collection_files: CollectionFiles,
    items: Sequence[Item],
    collection: Collection,
    provenance: SourceProvenance,
) -> None:
    """Attach discovered sidecars after explicit asset rules have been applied, claiming the files they use."""
    collection_assets = collection.assets
    root = collection_files.root
    rules = [*config.collection_assets, *(rule for block in config.item_blocks for rule in block.assets)]
    declared = {path for rule in rules for path in collection_files.match(rule.path, files_only=True)}
    paths_by_href = collection_files.href_index(declared, provenance)
    casefolded = {path.casefold(): path for path in collection_files.files}
    key_rules = asset_key_rules(config)
    holders: list[tuple[dict[str, pystac.Asset], str | None]] = [(item.assets, item.source_path) for item in items]
    holders.append((collection_assets, None))
    for assets, item_path in holders:
        for asset in list(assets.values()):
            path = paths_by_href.get(asset.href)
            if path is None:
                continue
            stem = stem_without_extension(path)
            for candidate in sidecar_candidates(path):
                sidecar = casefolded.get(candidate.casefold())
                if sidecar is None or sidecar in collection_files.owned or sidecar in declared:
                    continue
                description = f"{asset.description or asset.title or path} ({sidecar[len(stem) :]})"
                assets[asset_key(assets, sidecar, item_path=item_path, rules=key_rules)] = create_asset(
                    href=local_asset_href(root, sidecar),
                    path=sidecar,
                    title=description,
                    role="metadata",
                    description=description,
                )
                collection_files.claim([sidecar])
