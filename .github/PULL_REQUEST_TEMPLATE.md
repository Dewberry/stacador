## Overview

...

## Details

...

## Contributor Checklist

**Branch name conforms**

- [ ] Yes
- [ ] No

**Incremented semver in `pyproject.toml` (triggers tag and release)**

- [ ] Yes
- [ ] No, no need
- [ ] No, but will

**Commit hooks pass: `uv run pre-commit run --all-files`**

- [ ] Yes
- [ ] No

**Updated `uv.lock`: `uv lock --check`**

- [ ] Yes
- [ ] No, no need
- [ ] No, but will

**Updated docs**

- [ ] Yes
- [ ] No, no need
- [ ] No, but will

### Tests

**Existing tests pass: `uv sync --group dev --extra hecstac && uv run pytest`**

- [ ] Yes
- [ ] No
- [ ] No, but see below

**Changed test logic**

- [ ] Yes
- [ ] No, no need
- [ ] No, but will

**Changed test data: `uv sync --group dev --extra hecstac && uv run pytest --update-expected`**

- [ ] Yes
- [ ] No, no need
- [ ] No, but will
