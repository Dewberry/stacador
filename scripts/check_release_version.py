#!/usr/bin/env python3
"""Validate the package version and expose release information to GitHub Actions."""

import os
import re
import subprocess
import tomllib
from pathlib import Path

SEMVER_PATTERN = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def parse_version(text: str) -> tuple[int, int, int]:
    """Return a semantic version tuple, rejecting unsupported formats."""
    match = SEMVER_PATTERN.fullmatch(text)
    if match is None:
        raise ValueError(f"Invalid semantic version: {text}")
    return tuple(map(int, match.groups()))


def check_version(project_file: Path) -> tuple[str, bool]:
    """Validate the project version against existing release tags."""
    with project_file.open("rb") as stream:
        version_text = tomllib.load(stream)["project"]["version"]

    version = parse_version(version_text)
    tags = subprocess.check_output(["git", "tag", "--list"], text=True).splitlines()
    tag = f"v{version_text}"
    if tag not in tags:
        previous = [
            parse_version(existing[1:])
            for existing in tags
            if existing.startswith("v") and SEMVER_PATTERN.fullmatch(existing[1:])
        ]
        if previous and version <= max(previous):
            raise ValueError(f"Version {version_text} must be greater than all existing version tags")
    return version_text, tag in tags


def main() -> None:
    """Write the validated version information to the GitHub Actions output file."""
    try:
        version, tag_exists = check_version(Path("pyproject.toml"))
    except ValueError as error:
        raise SystemExit(str(error)) from error

    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"version={version}", file=output)
        print(f"tag_exists={str(tag_exists).lower()}", file=output)


if __name__ == "__main__":
    main()
