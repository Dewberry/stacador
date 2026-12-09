"""Parse, spell, and order `major[.minor[.patch]]` versions, such as the one in `collection-v0.2.json`."""

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import total_ordering
from pathlib import PurePath
from typing import Self

LOGGER = logging.getLogger(__name__)
MAX_VERSION_PARTS = 3

# A `v` (optionally `v.`) that starts the name or follows `-`, `_`, or `.`, then the numbers, then the end or `.<suffix>`.
_SEMVER_IN_NAME = re.compile(r"(?:^|(?<=[-_.]))v\.?(?P<parts>\d+(?:\.\d+)*)(?=$|\.\D)")
_BARE_SEMVER = re.compile(r"\d+(?:\.\d+)*")


class SemVerError(ValueError):
    """A version that is missing where one is required, or malformed."""


@total_ordering
@dataclass(frozen=True, eq=False)
class SemVer:
    """A `major[.minor[.patch]]` version, or no version at all when every part is None.

    Ordering and equality treat a missing minor or patch as 0, so `v1 == v1.0`. Printing keeps the parts as written.

    Attributes:
        major: The major version, or None when there is no version.
        minor: The minor version, or None.
        patch: The patch version, or None.
    """

    major: int | None = None
    minor: int | None = None
    patch: int | None = None

    @classmethod
    def from_parts(cls, major: int, minor: int | None = None, patch: int | None = None) -> Self:
        """Build a version from its numbers.

        Raises:
            SemVerError: A part is negative, or a patch is given without a minor.
        """
        if patch is not None and minor is None:
            raise SemVerError(f"A version with a patch needs a minor: {major}.?.{patch}")
        if any(part is not None and part < 0 for part in (major, minor, patch)):
            raise SemVerError(f"Version parts cannot be negative: {major}, {minor}, {patch}")
        return cls(major, minor, patch)

    @classmethod
    def from_str(cls, text: str | PurePath, *, no_semver_ok: bool = False) -> Self:
        """Parse a version such as `0.2.3` or `v0.2`, or the one in a name such as `collection-v0.2.json`.

        A Path is parsed by its final name only. Inside a longer name the `v` is required. The right-most
        candidate wins, with a warning when there are several.

        Args:
            text: A bare version, or a name or path holding one.
            no_semver_ok: Return a version whose parts are all None, instead of raising, when there is none.

        Raises:
            SemVerError: There is no version (unless `no_semver_ok`), or it has more than three numbers or a
                leading zero.
        """
        name = text.name if isinstance(text, PurePath) else text
        if _BARE_SEMVER.fullmatch(name):
            parts = name
        else:
            candidates = list(_SEMVER_IN_NAME.finditer(name))
            if not candidates:
                if no_semver_ok:
                    return cls()
                raise SemVerError(f"No version in {name!r}")
            if len(candidates) > 1:
                LOGGER.warning("Several versions in %r, using the last: %s", name, candidates[-1].group())
            parts = candidates[-1]["parts"]
        numbers = parts.split(".")
        if len(numbers) > MAX_VERSION_PARTS:
            raise SemVerError(f"A version has at most major, minor, and patch: {parts!r} in {name!r}")
        if any(len(number) > 1 and number.startswith("0") for number in numbers):
            raise SemVerError(f"Version parts cannot have leading zeros: {parts!r} in {name!r}")
        return cls.from_parts(*map(int, numbers))

    @property
    def has_semver(self) -> bool:
        """Whether there is a version at all."""
        return self.major is not None

    def as_str(self, none_is_zero: bool = False) -> str:
        """Spell the version as written, such as `3.2`, or with missing parts as 0, such as `3.2.0`."""
        parts = (self.major, self.minor, self.patch)
        if none_is_zero:
            parts = tuple(0 if part is None else part for part in parts)
        return ".".join(str(part) for part in parts if part is not None)

    def as_vstr(self, none_is_zero: bool = False) -> str:
        """Spell the version with a leading `v`, such as `v3.2` or `v3.2.0`."""
        return f"v{self.as_str(none_is_zero)}"

    def next_minor(self) -> "SemVer":
        """Return the next minor version, without a patch: 1.2.3 becomes 1.3."""
        return SemVer.from_parts(self._key()[0], self._key()[1] + 1)

    def _key(self) -> tuple[int, int, int]:
        if self.major is None:
            raise TypeError("Cannot order a SemVer that has no version")
        return (self.major, self.minor or 0, self.patch or 0)

    def __str__(self) -> str:
        """Spell the version as written."""
        return self.as_str()

    def __eq__(self, other: object) -> bool:
        """Compare with missing parts as 0. Two versionless values are equal."""
        if not isinstance(other, SemVer):
            return NotImplemented
        if not (self.has_semver and other.has_semver):
            return self.has_semver == other.has_semver
        return self._key() == other._key()

    def __lt__(self, other: object) -> bool:
        """Order with missing parts as 0.

        Raises:
            TypeError: Either side has no version.
        """
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._key() < other._key()

    def __hash__(self) -> int:
        """Hash consistently with `==`."""
        return hash(self._key() if self.has_semver else None)


@dataclass(frozen=True)
class SemVerSeries:
    """The versions that share one major version, written `<major>.x`, such as `0.x`.

    Attributes:
        major: The major version every member shares.
    """

    major: int

    @classmethod
    def from_str(cls, text: str) -> Self:
        """Read `<major>.x`."""
        match = re.fullmatch(r"(\d+)\.x", text)
        if match is None:
            raise ValueError(f"Version series must look like '1.x': {text!r}")
        return cls(int(match.group(1)))

    def contains(self, version: SemVer | None) -> bool:
        """Return whether a version has this major and a minor. A bare `v1` or `v1.x` is not a member."""
        return version is not None and version.major == self.major and version.minor is not None

    def next(self, versions: Iterable[SemVer | None]) -> SemVer:
        """Return the next minor after the members of `versions`, starting at `0.1` for major 0 and `N.0` otherwise."""
        minors = [version.minor or 0 for version in versions if self.contains(version) and version is not None]
        return SemVer.from_parts(self.major, max(minors) + 1 if minors else (1 if self.major == 0 else 0))

    def __str__(self) -> str:
        """Spell the series as `<major>.x`."""
        return f"{self.major}.x"
