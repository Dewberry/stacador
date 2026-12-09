# CI Workflows (GHA)

## PR to `main`

1. Run Version Check (see below).
2. Run a build-and-test sequence.

## Push to `main`

1. Run Version Check (see below).
2. Run a build-and-test sequence.
3. Build the current docs without deploying them.
4. If the version has no tag, create the tag and release. A docs failure stops before this step.
5. Deploy the new docs.

## Version Check

1. Inspect the pyproject.toml's Python package version:
2. If there is already a Git tag with that version (e.g. tag "v0.1.0" when the pyproject package version inicates "0.1.0"), then continue.
3. Else, assert that the new version is a proper semantic version (major.minor.patch integers) and assert that it is strictly increasing, relative to existing tags.
4. If either of the assertions fail from the earlier step, fail that step, but continue with the build-and-test sequence before failing the overall run. Do not push a new tag or issue a new release if any step fails.

## Docs

A manually pushed `vX.Y.Z` tag also rebuilds the docs. The main-push workflow deploys directly because tags created by `GITHUB_TOKEN` do not reliably trigger another workflow.

Protect `v*` tags with a GitHub tag ruleset that restricts creation, updates, and deletion to the release automation. Enable immutable releases where available. Write access still permits maintainers to create releases, so restrict release permissions separately.

Configure Pages to use **GitHub Actions** as its source.
