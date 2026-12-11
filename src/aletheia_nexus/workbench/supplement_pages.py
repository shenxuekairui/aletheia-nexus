"""Compatibility shim for :mod:`aletheia_nexus.services.supplement_pages`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import supplement_pages as _impl
from aletheia_nexus.services.supplement_pages import (
    expand_supplement_pages,
)

__all__ = [
    "expand_supplement_pages",
]

sys.modules[__name__] = _impl
