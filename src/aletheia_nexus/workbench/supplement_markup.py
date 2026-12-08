"""Compatibility shim for :mod:`aletheia_nexus.services.supplement_markup`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import supplement_markup as _impl
from aletheia_nexus.services.supplement_markup import (
    LIMIT,
    MAX_LINKS,
    SupplementMarkup,
    structured_articles,
    structured_links,
)

__all__ = [
    "LIMIT",
    "MAX_LINKS",
    "SupplementMarkup",
    "structured_articles",
    "structured_links",
]

sys.modules[__name__] = _impl
