"""STAC documents: how they are named, read, built, and validated."""

import warnings

from pystac.errors import DeprecatedWarning

# `deprecated: true` is data, not a problem. Process-wide because catch_warnings is not thread-safe.
warnings.filterwarnings("ignore", category=DeprecatedWarning, module=r"pystac\.")
