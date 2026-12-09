#!/usr/bin/env python3
"""Build and version Zensical documentation from release tags.

TODO: simplify this after Zensical adds native support for versioning. See: https://zensical.org/roadmap
"""

import argparse
import html
import json
import re
import shutil
import subprocess
from pathlib import Path

TAG_PATTERN = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
SELECTOR_SCRIPT = """(() => {
  const current = document.currentScript;
  const root = new URL(current.dataset.root, current.src);
  const currentVersion = current.dataset.currentVersion;
  const pagePath = current.dataset.pagePath;

  fetch(new URL('versions.json', root))
    .then((response) => response.json())
    .then((versions) => {
      const header = document.querySelector('.md-header__inner');
      if (!header) return;

      const wrapper = document.createElement('div');
      wrapper.className = 'version-selector';

      const label = document.createElement('label');
      label.textContent = 'Version';

      const select = document.createElement('select');
      select.setAttribute('aria-label', 'Documentation version');
      versions.forEach((version) => {
        const option = document.createElement('option');
        option.value = version.value;
        option.textContent = version.label;
        select.appendChild(option);
      });
      select.value = currentVersion;
      select.addEventListener('change', () => {
        window.location.assign(new URL(`${select.value}/${pagePath}`, root));
      });

      wrapper.append(label, select);
      header.appendChild(wrapper);
    });
})();
"""


def run(*args: str, cwd: Path, capture_output: bool = False) -> str:
    """Run a command from a working directory and return captured output."""
    result = subprocess.run(args, cwd=cwd, check=True, text=True, capture_output=capture_output)
    return result.stdout.strip() if result.stdout else ""


def release_tags(repo_root: Path) -> list[str]:
    """Return semantic release tags in newest-first order."""
    tags = run("git", "tag", "--list", "v*", "--sort=-v:refname", cwd=repo_root, capture_output=True).splitlines()
    return [tag for tag in tags if TAG_PATTERN.fullmatch(tag)]


def current_branch(repo_root: Path) -> str:
    """Return the checked-out branch or a detached-head label."""
    branch = run("git", "branch", "--show-current", cwd=repo_root, capture_output=True)
    return branch or "detached HEAD"


def inject_selector(site: Path, version: str) -> None:
    """Inject the release selector loader into every HTML page."""
    for page in site.rglob("*.html"):
        relative_page = page.relative_to(site).as_posix()
        page_depth = len(page.relative_to(site).parent.parts)
        root = "../" * (page_depth + 1)
        script = (
            '<script defer src="{root}version-selector.js" '
            'data-root="{root}" data-current-version="{version}" '
            'data-page-path="{page}"></script>'
        ).format(root=root, version=html.escape(version, quote=True), page=html.escape(relative_page, quote=True))
        document = page.read_text(encoding="utf-8")
        if "version-selector.js" not in document:
            page.write_text(document.replace("</head>", f"{script}\n</head>", 1), encoding="utf-8")


def assemble_site(source_sites: list[tuple[str, str, Path]], output: Path) -> None:
    """Combine tagged sites, selector assets, and release aliases."""
    if not source_sites:
        raise SystemExit("No documentation sources are available")

    output.mkdir(parents=True, exist_ok=True)
    _, latest_label, _ = source_sites[0]
    latest_label = f"{latest_label} (latest)" if TAG_PATTERN.fullmatch(latest_label) else latest_label
    versions = [{"value": "latest", "label": latest_label}]
    versions.extend(
        {"value": value, "label": label} for value, label, _ in source_sites if TAG_PATTERN.fullmatch(label)
    )
    output.joinpath("versions.json").write_text(json.dumps(versions), encoding="utf-8")
    output.joinpath("version-selector.js").write_text(SELECTOR_SCRIPT, encoding="utf-8")

    for value, _, source in source_sites:
        destination = output / value
        shutil.copytree(source, destination)
        inject_selector(destination, value)

    latest = output / "latest"
    shutil.copytree(source_sites[0][2], latest)
    inject_selector(latest, "latest")
    redirect = '<!doctype html><meta http-equiv="refresh" content="0; url=latest/">'
    output.joinpath("index.html").write_text(redirect, encoding="utf-8")


def build(repo_root: Path, output: Path) -> None:
    """Build documentation for every release tag and assemble it for Pages."""
    tags = release_tags(repo_root)
    workspace = repo_root / ".docs-versioned"
    worktrees = workspace / "worktrees"
    sources = workspace / "sources"
    staged = workspace / "site"
    shutil.rmtree(workspace, ignore_errors=True)
    worktrees.mkdir(parents=True)
    sources.mkdir()
    staged.mkdir()

    source_sites: list[tuple[str, str, Path]] = []
    try:
        if not tags:
            run("uv", "run", "zensical", "build", "--clean", cwd=repo_root)
            source = sources / "local"
            shutil.copytree(repo_root / "site", source)
            source_sites.append(("local", current_branch(repo_root), source))

        for tag in tags:
            worktree = worktrees / tag
            run("git", "worktree", "add", "--detach", str(worktree), tag, cwd=repo_root)
            try:
                if not worktree.joinpath("zensical.toml").is_file():
                    continue
                run("uv", "sync", "--group", "dev", cwd=worktree)
                run("uv", "run", "zensical", "build", "--clean", cwd=worktree)
                source = sources / tag
                shutil.copytree(worktree / "site", source)
                source_sites.append((tag, tag, source))
            finally:
                run("git", "worktree", "remove", "--force", str(worktree), cwd=repo_root)

        assemble_site(source_sites, staged)
        shutil.rmtree(output, ignore_errors=True)
        staged.replace(output)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def main() -> None:
    """Build versioned documentation using command-line arguments."""
    parser = argparse.ArgumentParser(description="Build release-tagged Zensical documentation.")
    parser.add_argument("--output", type=Path, default=Path("site"))
    args = parser.parse_args()
    build(Path.cwd(), args.output)


if __name__ == "__main__":
    main()
