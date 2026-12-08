"""Compatibility shim for :mod:`aletheia_nexus.services.supplements_browser`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import supplements_browser as _impl
from aletheia_nexus.services.supplements_browser import (
    SupplementBrowserError,
    SupplementBrowserTransport,
)

__all__ = [
    "SupplementBrowserError",
    "SupplementBrowserTransport",
]

sys.modules[__name__] = _impl
