# Examples

These scripts show how to use the Python package (API) without the CLI.

Names exported from `stacador.__all__` are the supported Python API. Other generated module pages are implementation reference and are not a compatibility promise.

These scripts write to the locations specified in `tests/data/in/project-root/catalog.yaml`.

## Build a catalog

```shell
uv run python examples/build_catalog.py
```

Library equivalent of `cdor build`. Runs a `build`, repeats it with `dry_run=True` and stricter `stac_valid` settings, catches `BuildWarningError`, and logs the results.

## Clear the collections of a catalog

```shell
uv run python examples/clear_catalog.py
```

Library equivalent of `cdor clear`. Previews the `clear` operation, clears one Collection, and logs the results.

## Promote a catalog

```shell
uv run python examples/promote_catalog.py
```

Library equivalent of `cdor promote`. Plans and runs a `promote`, then runs it again to confirm that no new version is created. It logs the results throughout.
