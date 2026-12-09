"""Check GitHub skeletons are downloaded once and then read locally."""

import io
import zipfile
from collections.abc import Iterator
from urllib.request import Request

import pytest

from stacador.ops import skeleton as skeleton_module
from stacador.ops.configs.catalog import GitHubCatalogSkeletonSource
from stacador.ops.skeleton import GitHubSkeletonSource


def _archive(files: dict[str, bytes]) -> bytes:
    """Build a GitHub-shaped ZIP archive."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, content in files.items():
            archive.writestr(f"repo-ref/{name}", content)
    return output.getvalue()


@pytest.fixture(autouse=True)
def _clear_checkout_cache() -> Iterator[None]:
    """Remove process cache entries between tests."""
    yield
    for temp in skeleton_module._GITHUB_TEMP_DIRS:
        temp.cleanup()
    skeleton_module._GITHUB_TEMP_DIRS.clear()
    skeleton_module._GITHUB_CHECKOUTS.clear()


def test_github_source_reuses_one_archive_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """Download one configured skeleton ref once across adapter instances."""
    requests: list[str] = []
    body = _archive({"metadata/examples/dams/collection-v0.1.json": b'{"type": "Collection"}'})

    def urlopen(request: Request, timeout: int) -> io.BytesIO:
        assert timeout > 0
        requests.append(request.full_url)
        return io.BytesIO(body)

    monkeypatch.setattr(skeleton_module, "urlopen", urlopen)
    source = GitHubCatalogSkeletonSource(
        repository="https://github.com/org/repo.git",
        branch="main",
        subdirectory="metadata/examples",
        commit="abc123",
    )

    assert GitHubSkeletonSource(source).read("dams", "collection") == b'{"type": "Collection"}'
    assert GitHubSkeletonSource(source).read("missing", "collection") is None
    assert requests == ["https://codeload.github.com/org/repo/zip/abc123"]


def test_github_source_rejects_multiple_local_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse to choose between multiple matching JSON files after download."""
    body = _archive(
        {
            "metadata/dams/collection-a.json": b"{}",
            "metadata/dams/collection-b.json": b"{}",
        }
    )
    monkeypatch.setattr(skeleton_module, "urlopen", lambda request, timeout: io.BytesIO(body))
    source = GitHubSkeletonSource(
        GitHubCatalogSkeletonSource(repository="org/repo", branch="main", subdirectory="metadata")
    )
    with pytest.raises(ValueError, match="Expected one collection JSON"):
        source.read("dams", "collection")
