# Contributing

Also see the `PULL_REQUEST_TEMPLATE.md`

## Branch Names

`<type>/[<optional-ticket-id>-]<description>`

Choices for `<type>`: `feat/`, `fix/`, `docs/`, `test/`, `refactor/`, `chore/`

No `release/` branch. See the section for CI and Releases.

## Format

Ruff line length 120. Pyright basic. Google style docstrings.

## Tests

Open `tests/stacador_tests.qgs` in QGIS to review the test input datasets.

```shell
uv run pytest
# Update golden files
uv run pytest --update-expected
```

### Project Lifecycle Test

The primary test is the **Project Lifecycle Test** at `tests/user/test_project_lifecycle.py`. It simulates a realistic experience of a user applying `stacador` on a project, calling a sequence of iterations of `cdor build`, `cdor clear`, and `cdor promote` against local storage and an in-memory cloud bucket equivalent.

The **Project Lifecycle Test** writes `tests/data/out_actual/` for inspection and compares the final state with expected outputs (golden files) from `tests/data/out_expected/project-lifecycle/`. `tests/conftest.py` contains logic that normalizes volatile aspects for a consistent golden file setup.

When output changes intentionally, run the full suite with `--update-expected` and review the Git diff. Expected files are staged during the run and written only when every test succeeds. The terminal summary reports added, removed, and changed files by output root.

### Other Tests

Other lower-level tests exist within various `tests/` directories.

## Commit Hooks

```shell
uv sync --group dev --extra hecstac
uv run pre-commit install
# (optional) Run pre-commit checks manually before trying a commit
uv run pre-commit run --all-files
```

## Documentation

Zensical is used for generating docs.

To export fresh SVGs after editing `docs/diagrams/stacador.drawio`:

```shell
./scripts/export-diagrams.sh
```

To build and serve docs site locally:

```shell
# Versioned docs (may not see uncommitted edits)
uv run python scripts/build_versioned_docs.py && python3 -m http.server --directory site 8002
# Current docs blind to version (will see uncommitted edits)
uv run zensical serve -a localhost:8002
```

When the repository has no release tags, the current working tree is shown using the current branch name.

## CI and Releases

Tag-and-release occurs automatically based on `pyproject.toml`'s version string after tests and the docs build pass.  See [.github/workflows/README.md](ci-workflows.md).

The tag must have semantic form `vX.Y.Z`. Do not create semantic tags or releases manually.
