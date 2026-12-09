# CLI Reference

> [!NOTE]
> Parallel thread count for [`promote`](promotion.md) is controlled via CLI arg `--workers` and defaults to 8.

The positional arg `catalog_path` used by `build`, `clear`, and `promote` should point to a `catalog.yaml` file, either local or `s3://`.

This document may not describe every CLI arg. See full `--help` for each command.

```shell
cdor --help
cdor build --help
cdor clear --help
cdor promote --help
cdor test
```

## `build`

`build` writes configured Collections and their parent Catalog.

```shell
cdor build tests/data/in/project-root/catalog.yaml --dryrun                # validate only
cdor build tests/data/in/project-root/catalog.yaml                         # Build configured Collections and increment changed versions
cdor build tests/data/in/project-root/catalog.yaml --overwrite-current-no-increment  # Build new catalog and each collection specified by the yaml (do not increment any versions)
cdor build tests/data/in/project-root/catalog.yaml --collection surfaces/  # Build the collection called out (and update the parent catalog accordingly)
cdor build tests/data/in/project-root/catalog.yaml --format json           # Write Items as JSON instead of Parquet
```

## `clear`

- For each Collection, `clear` removes generated Collection versions and Items, then writes an empty `0.1` Collection.
- Inputs, skeletons (template catalogs), unselected children, untracked files, and `PrebuiltCollection` Collections remain untouched. `PrebuiltItem` source documents also remain untouched.

```shell
cdor clear s3://example-bucket/stac/catalog.yaml --all --dryrun
cdor clear s3://example-bucket/stac/catalog.yaml --collection /basin-data/dams/v2/ --yes
```

A destructive clear requires exactly one of `--all` or `--collection`. It prompts for confirmation unless `--dryrun` or `--yes` is used.

## `promote`

See also: [promote docs](promotion.md).

```shell
cdor promote tests/data/in/project-root/catalog.yaml --tier test --dryrun
cdor promote tests/data/in/project-root/catalog.yaml --tier test
cdor promote tests/data/in/project-root/catalog.yaml --tier test --collection surfaces/ --workers 8
cdor promote tests/data/in/project-root/catalog.yaml --tier test --allow-data-overwrite
```

`--workers N` controls how many data files are copied or processed concurrently. The valid range is `1-64`, and the default is `8`.

`--allow-data-overwrite` permits replacement of target data whose bytes differ from the source. Leave it off unless that replacement is intentional.

## `test`

```shell
# Test the installed package
cdor test
# Forward pytest options and a selected test
cdor test -- --log-cli-level INFO tests/core/test_semver.py
# Test during development
uv run pytest
uv run pytest --log-cli-level INFO
```
