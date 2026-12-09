# Quickstart

Requires Linux and Python 3.13+

## 1. Install

Open `tests/stacador_tests.qgs` in QGIS to review the test input datasets.

### 1.1 Standard Install

```shell
# Vanilla, tag v0.1.0
uv tool install --upgrade "git+https://github.com/Dewberry/stacador.git@v0.1.0"
# With hecstac
uv tool install --upgrade "stacador[hecstac] @ git+https://github.com/Dewberry/stacador.git@v0.1.0"
# See help menu and run tests
cdor --help
cdor test
```

### 1.2 Developer Install

For developers after cloning the repo:

```shell
# Vanilla
uv sync --group dev
uv tool install --upgrade .
# With hecstac
uv sync --group dev --extra hecstac
uv tool install --upgrade .[hecstac]
# Set up commit hooks and run tests
uv run pre-commit install
uv run pytest
```

## 2. Configure a Catalog

See [configuration.md](configuration.md) for details.

Start with [catalog.yaml](../tests/data/in/project-root/catalog.yaml) and the folder tree under `tests/data/in/project-root`.

At every data root you wish to become a collection, place a [collection.csv](../tests/data/in/project-root/buildings/collection.csv) at the root and place an entry in `catalog.yaml` pointing to that root, typically under the `collection_solo_roots` section of the config.

[collection-config.yaml](../tests/data/in/project-root/buildings/collection-config.yaml) is optional and may be placed next to `collection.csv` at the data root. It declares the description of the collection and where the collection's items' geometry should be extracted and processed.

## 3. `build` and Validate

```shell
# Dryrun (validate inputs, try the geometry extraction, but don't write any outputs):
cdor build tests/data/in/project-root/catalog.yaml --dryrun
# Some STAC browsers won't display parquet items by default, hence --format json here for this demo.
cdor build tests/data/in/project-root/catalog.yaml --format json
```

## 4. Browse Output Catalog in Browser (Optional)

Start the CORS server:

```shell
uv run python scripts/serve_catalog.py --directory tests/data/out_actual/build --port 8001
```

Open a [STAC Browser](https://fema-ffrd.github.io/stac-browser/) and enter `http://localhost:8001/catalog.json`.
