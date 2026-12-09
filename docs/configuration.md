# Configuration

> [!NOTE]
> Parallel thread count for [`promote`](promotion.md) is controlled via CLI arg `--workers` and defaults to 8.

> [!NOTE]
> The validator intentionally permits temporal properties to be missing or `null`, including `datetime`. This is intentionally outside the STAC specification. Even when using `strict_schemas`, missing temporal properties are allowed by stacador.

Copy and edit the runnable files under [tests/data/in/project-root](../tests/data/in/project-root). Build them with the commands in [Quickstart](quickstart.md).

For additional examples, browse [tests/data/in/project-root](../tests/data/in/project-root)

## AWS Profile

When S3 access should use a named profile, set `CDOR_AWS_PROFILE` before running `cdor`:

```shell
export CDOR_AWS_PROFILE=my-profile
cdor build s3://bucket/path/catalog.yaml
```

`stacador` passes the profile to boto3 and to GDAL for S3-backed raster and vector reads. When the variable is unset or empty, standard AWS credential discovery is used.

## Catalog-level Config: `catalog.yaml`

Source: [tests/data/in/project-root/catalog.yaml](../tests/data/in/project-root/catalog.yaml)

```yaml
# Input, output, validation, and promotion settings for one catalog.
# Relative paths start at this file's folder. In an S3 config, a leading `/` starts at the bucket root.

# `out_catalog_root` location choices: [local path, s3://bucket/prefix].
out_catalog_root: ../../out_actual/build
# `out_catalog_root_file` must be a relative non-versioned .json path inside out_catalog_root.
out_catalog_root_file: catalog.json
# `out_catalog_semver_pattern` choices: [<integer>.x]. build starts at 0.1 for 0.x and 1.0 for 1.x.
out_catalog_semver_pattern: 0.x
# `out_stac_version` choices: [1.1.0].
out_stac_version: 1.1.0

# `ffrd` is an optional boolean that defaults to false.
# Set it to true to generate FFRD catalog and Collection metadata.
ffrd: true

# Catalog metadata requires either out_catalog_descriptors or skeleton, not both.
out_catalog_descriptors:
  id: catalog
  title: Flood Simulation Input Data
  description: STAC catalog

# `stac_valid` choices: [true, false] for every setting. Omit the section to use these defaults.
# strict_schemas validates bundled STAC JSON schemas. strict_hrefs rejects missing asset/link targets.
# valid_failfast stops on the first fatal problem. valid_warntoitem writes ingested warnings to a Warnings Item.
# fail_on_unreadable_gis and fail_on_untracked_asset turn those warnings into build failures.
stac_valid:
  strict_schemas: false
  strict_hrefs: false
  valid_failfast: false
  valid_warntoitem: true
  fail_on_unreadable_gis: false
  fail_on_untracked_asset: false

# `lock_root` is optional. It overrides the shared lock folder default of <out_catalog_root>/metalog/.
# lock_root: ../../out_actual/locks

# Ordered promotion tiers. Each tier reads the source before it. `mode` choices: [copy].
promotion:
  - title: test
    out_root: ../../out_actual/promote
    semver_pattern: 1.x
    mode: copy
  - title: prod
    out_root: ../../out_actual/promote-prod
    semver_pattern: 2.x
    mode: copy

# `skeleton` choices: [local, s3, github]. Configure exactly one source and remove out_catalog_descriptors above.
# skeleton:
#   local: ../metadata/examples
# skeleton:
#   s3: /metadata/examples
# skeleton:
#   github:
#     repository: https://github.com/fema-ffrd/ffrd-data-model.git
#     branch: feature/metadata
#     subdirectory: metadata/examples
#     commit: 463a931aa1d82ecb5e47e9a8921cb2236aa702d6  # optional. Overrides branch

# GitHub skeleton archives are downloaded once per stacador process and read locally. No Git executable is required.

# At least one solo root or group is required. Solo roots each become one Collection.
collection_solo_roots:
  - buildings/
  - locations/
  - storms/
  - surfaces/

# Groups combine two or more roots. Each group requires exactly one name or output_prefix.
# `name`: explicit Collection ID. `output_prefix`: derives the ID from the path below out_catalog_root.
collection_groups:
  - name: transportation
    roots:
      - transportation/roads
      - transportation/railroads
  # - output_prefix: /catalog/basin-data/structure-inventory
  #   roots:
  #     - basin-data/structure-inventory/nsi/v2
  #     - basin-data/structure-inventory/milliman/v2
```

## Collection-level Config: `collection.csv`, `collection-config.yaml`

`collection.csv` columns must be `path,description,role,ruleset`.

`path` uses case-sensitive POSIX globs.

`role` choices are freeform, with common values being `data`, `metadata`, or `reference`. Multiple roles may be provided, separated by semicolon, e.g. `data;raw`.

`ruleset` choices are `Item`, `ItemsFromRecords`, `PrebuiltItem`, `PrebuiltCollection`, `HECSTACRASItem`, `ItemAsset`, `ItemLink`, `CollectionAsset`, `CollectionLink`, `Exclude`, `ChildCollection`. `ItemAsset` and `ItemLink` rows attach to the preceding item-producing row.

### Example Collection: "Locations"

This pair of `collection.csv` and `collection-config.yaml` shows `Item`, `ItemAsset`, source geometry, filtering, bounding boxes, and geometry simplification.

`collection.csv` source: [tests/data/in/project-root/locations/collection.csv](../tests/data/in/project-root/locations/collection.csv)

```csv
path,description,role,ruleset
v1/project-area.geojson,Project area,reference,Item
v1/project-area.geojson,Project area GeoJSON,reference,ItemAsset
v1/blocks-high-pop-density.geojson,High population density census blocks,data,Item
v1/blocks-high-pop-density.geojson,High population density census blocks GeoJSON,data,ItemAsset
```

`collection-config.yaml` source: [tests/data/in/project-root/locations/collection-config.yaml](../tests/data/in/project-root/locations/collection-config.yaml)

```yaml
# Collection metadata
# Use `description` for the Collection summary. A matching skeleton description can supply it.
# Use `out_prefix` to place output at a custom path below `out_catalog_root`.
# Use `asset_key_rules` to remove unwanted path fragments from generated asset keys.
# Use `collection_overrides` to set `decision_status` globally or for one Collection ID.

# Item geometry
# Use `item_geometry` to attach outside geometry or reshape geometry from ItemsFromRecords.
# Match `source` and `item_path` with case-sensitive, collection-relative POSIX globs.
# Use brace tokens in `item_path` to connect geometry files to generated Item paths.
# Source modes preserve shapes (`features`), merge their extent (`bbox`), or box each feature (`bbox_each_feature`).
# Record modes preserve shapes (`features`), box them (`bbox`), make points (`centroid`), or drop geometry (`ignore`).
# Use `layer` to select a vector layer and `where` to filter features with SQL.
# Use `x_col`, `y_col`, and `crs` together to create points from CSV rows.
# Use `simplification` when geometry must meet vertex or byte limits.
# Use `repair_invalid` for bad source geometry and `no_warn_no_matching_item` to silence unmatched-item warnings.

description: "Locations: Project area and areas of high population density"
item_geometry:
  # Keep the project area's detailed shape within the size limits.
  - source: v1/project-area.geojson
    item_path: v1/project-area.geojson
    mode: features
    simplification:
      max_vertices: 2000
      max_bytes: 100000
      tolerance_m: 30
      max_tolerance_m: 1000
      preserve_topology: true

  # Box each census block that meets the population threshold.
  - source: v1/blocks-high-pop-density.geojson
    item_path: v1/blocks-high-pop-density.geojson
    mode: bbox_each_feature
    where: POP100 >= 500
```

### Example Collection: "Buildings"

This pair of `collection.csv` and `collection-config.yaml` shows `ItemsFromRecords`, `ItemAsset`, `CollectionLink`, record centroids, CSV coordinate geometry, and description fields taken from source records.

`collection.csv` source: [tests/data/in/project-root/buildings/collection.csv](../tests/data/in/project-root/buildings/collection.csv)

```csv
path,description,role,ruleset
v1/buildings-emergency.geojson,Emergency structure {BUILD_ID}: {PRIM_OCC},data,ItemsFromRecords
v1/buildings-emergency-points.csv,Emergency structure points,data,Item
v1/buildings-emergency-points.csv,Emergency structure points CSV,data,ItemAsset
v1/structure-inventory-methodology.pdf,Structure inventory methodology,metadata,CollectionLink
```

`collection-config.yaml` source: [tests/data/in/project-root/buildings/collection-config.yaml](../tests/data/in/project-root/buildings/collection-config.yaml)

```yaml
# Collection metadata
# Use `description` for the Collection summary. A matching skeleton description can supply it.
# Use `out_prefix` to place output at a custom path below `out_catalog_root`.
# Use `asset_key_rules` to remove unwanted path fragments from generated asset keys.
# Use `collection_overrides` to set `decision_status` globally or for one Collection ID.

# Item geometry
# Use `item_geometry` to attach outside geometry or reshape geometry from ItemsFromRecords.
# Match `source` and `item_path` with case-sensitive, collection-relative POSIX globs.
# Use brace tokens in `item_path` to connect geometry files to generated Item paths.
# Source modes preserve shapes (`features`), merge their extent (`bbox`), or box each feature (`bbox_each_feature`).
# Record modes preserve shapes (`features`), box them (`bbox`), make points (`centroid`), or drop geometry (`ignore`).
# Use `layer` to select a vector layer and `where` to filter features with SQL.
# Use `x_col`, `y_col`, and `crs` together to create points from CSV rows.
# Use `simplification` when geometry must meet vertex or byte limits.
# Use `repair_invalid` for bad source geometry and `no_warn_no_matching_item` to silence unmatched-item warnings.

description: "Buildings: emergency response facilities"
item_geometry:
  # Reduce each emergency-building record to one point.
  - item_path: v1/buildings-emergency.geojson/*
    mode: centroid

  # Turn each CSV row into a point using its coordinate columns.
  - source: v1/buildings-emergency-points.csv
    item_path: '{source}'
    x_col: longitude
    y_col: latitude
    crs: EPSG:4326
```
