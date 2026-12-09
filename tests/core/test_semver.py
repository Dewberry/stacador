"""Check SemVer (semantic version) parsing, spelling, and ordering."""

import logging
from pathlib import Path

import pytest

from stacador.semver import SemVer, SemVerError, SemVerSeries
from stacador.utils.naming import is_version_folder


@pytest.mark.parametrize(
    ("text", "parts"),
    [
        ("0.2.3", (0, 2, 3)),
        ("3", (3, None, None)),
        ("v1.2", (1, 2, None)),
        ("v.0.2.1", (0, 2, 1)),
        ("collection-v0.2.json", (0, 2, None)),
        ("collection-v.0.3.json", (0, 3, None)),
        ("dams_v2.tif", (2, None, None)),
        ("x.v1.2.3.edits.json", (1, 2, 3)),
        ("items/a-v0.1.broken-hrefs.csv", (0, 1, None)),
        (Path("data/v9/collection-v0.1.json"), (0, 1, None)),
    ],
)
def test_from_str_finds_the_version(text: str | Path, parts: tuple[int | None, ...]) -> None:
    """Parse a bare version, a `v` version, the legacy `v.` form, or the one inside a name."""
    version = SemVer.from_str(text)
    assert (version.major, version.minor, version.patch) == parts


@pytest.mark.parametrize(
    "text",
    [".0.2.1", "collection.json", "a-v1.2-broken-hrefs.csv", "dev1.json", "0.2.json", "nsi_2026.json"],
)
def test_from_str_without_a_version(text: str) -> None:
    """Raise, or return a versionless value with `no_semver_ok`."""
    with pytest.raises(SemVerError, match="No version"):
        SemVer.from_str(text)
    empty = SemVer.from_str(text, no_semver_ok=True)
    assert (empty.major, empty.minor, empty.patch, empty.has_semver) == (None, None, None, False)


@pytest.mark.parametrize("text", ["v1.2.3.4.json", "1.2.3.4", "v01.2", "v1.02.json"])
def test_from_str_rejects_malformed_versions_even_when_none_is_ok(text: str) -> None:
    """More than three numbers or a leading zero is an error, not a missing version."""
    with pytest.raises(SemVerError):
        SemVer.from_str(text, no_semver_ok=True)


def test_the_right_most_candidate_wins_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Keep the last version in a name and warn that there were several."""
    with caplog.at_level(logging.WARNING):
        assert SemVer.from_str("foo_bar.v1.2.final.v3.2.txt") == SemVer.from_parts(3, 2)
    assert "Several versions" in caplog.text


def test_from_parts_validates() -> None:
    """Reject negative parts and a patch without a minor."""
    with pytest.raises(SemVerError):
        SemVer.from_parts(-1)
    with pytest.raises(SemVerError):
        SemVer.from_parts(1, None, 3)


def test_spelling() -> None:
    """Print parts as written, or with missing parts as 0."""
    version = SemVer.from_parts(3, 2)
    assert (version.as_str(), version.as_vstr(), str(version)) == ("3.2", "v3.2", "3.2")
    assert (version.as_str(none_is_zero=True), version.as_vstr(none_is_zero=True)) == ("3.2.0", "v3.2.0")


def test_ordering_treats_missing_parts_as_zero() -> None:
    """Compare almost numerically, with `v1 == v1.0`, and refuse to order a versionless value."""
    one, one_zero = SemVer.from_str("v1"), SemVer.from_str("1.0")
    assert one == one_zero and hash(one) == hash(one_zero) and one.as_str() != one_zero.as_str()
    assert sorted(SemVer.from_str(text) for text in ("1.10", "1.2.1", "0.9", "1.2")) == [
        SemVer.from_parts(0, 9),
        SemVer.from_parts(1, 2),
        SemVer.from_parts(1, 2, 1),
        SemVer.from_parts(1, 10),
    ]
    assert SemVer.from_parts(1, 2, 3).next_minor().as_str() == "1.3"
    with pytest.raises(TypeError):
        _ = SemVer() < one


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("v1", True),
        ("v0.3", True),
        ("v2.1.4", True),
        ("2026", False),
        ("1", False),
        ("vendor", False),
        ("v1.2.final", False),
        ("v2-rc1", False),
    ],
)
def test_version_folders_need_the_v(name: str, expected: bool) -> None:
    """Treat `v1` and `v0.3` as version folders, but keep bare numbers and other names as real folders."""
    assert is_version_folder(name) is expected


def test_series_membership_needs_the_major_and_a_minor() -> None:
    """A bare `v1` or a version of another major is not in the series."""
    series = SemVerSeries.from_str("1.x")
    assert (series.major, str(series)) == (1, "1.x")
    assert series.contains(SemVer.from_str("1.4")) and series.contains(SemVer.from_str("1.0.2"))
    assert not series.contains(SemVer.from_str("1")) and not series.contains(SemVer.from_str("2.1"))
    assert not series.contains(None)


def test_series_next_starts_at_one_for_major_zero_and_zero_otherwise() -> None:
    """Count minors within the series only."""
    assert SemVerSeries(0).next([]) == SemVer.from_parts(0, 1)
    assert SemVerSeries(2).next([]) == SemVer.from_parts(2, 0)
    assert SemVerSeries(1).next([SemVer.from_str("1.3"), SemVer.from_str("2.9"), None]) == SemVer.from_parts(1, 4)


@pytest.mark.parametrize("text", ["1", "x.1", "1.x.x", "1.2", ""])
def test_series_rejects_anything_but_major_dot_x(text: str) -> None:
    """Only `<major>.x` is a series."""
    with pytest.raises(ValueError, match="must look like"):
        SemVerSeries.from_str(text)
