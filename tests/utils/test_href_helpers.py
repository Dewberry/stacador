"""Check URL helpers shared by build and promote."""

import pytest

from stacador.utils.paths import bucket, is_store_href, s3_key


@pytest.mark.parametrize(
    ("url", "expected"),
    [("s3://data/a/b.json", "data"), ("file:///tmp/a.json", None), ("https://example.com/a", None), ("a/b.json", None)],
)
def test_bucket(url: str, expected: str | None) -> None:
    """Name the bucket of s3 URLs only."""
    assert bucket(url) == expected


def test_s3_key_unquotes_the_object_key() -> None:
    """Return the key without URL quoting."""
    assert s3_key("s3://data/a%20b/c.json") == "a b/c.json"


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        ("a/b.tif", True),
        ("/a/b.tif", True),
        ("s3://data/a.tif", True),
        ("file:///a.tif", True),
        ("https://x/a.tif", False),
    ],
)
def test_is_store_href(href: str, expected: bool) -> None:
    """Accept relative, s3, and file hrefs and refuse other schemes."""
    assert is_store_href(href) is expected
