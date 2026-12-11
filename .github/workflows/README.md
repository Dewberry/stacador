# CI Workflows (GHA)

## PR to `main`

1. Run Version Check (see below).
2. Run a build-and-test sequence.
3. Build the current docs without deploying them.

## Push to `main`

1. Run Version Check (see below).
2. Run a build-and-test sequence.
3. Build the current docs without deploying them.
4. If the version has no tag, create the tag and release. A docs failure stops before this step.
5. The new tag triggers the `on-tag` workflow, which deploys the docs.

## Version Check

1. Inspect the pyproject.toml's Python package version:
2. If there is already a Git tag with that version (e.g. tag "v0.1.0" when the pyproject package version inicates "0.1.0"), then continue.
3. Else, assert that the new version is a proper semantic version (major.minor.patch integers) and assert that it is strictly increasing, relative to existing tags.
4. If either of the assertions fail from the earlier step, fail that step, but continue with the build-and-test sequence before failing the overall run. Do not push a new tag or issue a new release if any step fails.

## Docs

Pushing a `v*` tag rebuilds and republishes the docs, but it does not validate semver formatting or create a release. Releases are created by the `on-main-push` workflow (for package versions that do not already have a tag), or manually in the GitHub UI for an existing tag.

## Admin recovery

If tag creation fails after a version bump, an admin can push the required `vX.Y.Z` tag, then create the GitHub Release manually from that tag.

If docs fail after a tag or release is created, an admin can rerun the failed docs job or workflow from the Actions UI. This does not require a new tag or code push.
