"""OpenWorkshop.Manager application package."""

from __future__ import annotations

import sys

if sys.version_info < (3, 13):
    raise RuntimeError("Python 3.13 or newer is required.")

__all__ = ["__version__"]

__version__ = "0.1.0"
