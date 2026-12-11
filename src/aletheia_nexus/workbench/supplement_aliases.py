"""Compatibility shim for :mod:`aletheia_nexus.services.supplement_aliases`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import supplement_aliases as _impl
from aletheia_nexus.services.supplement_aliases import (
    enrich_official_aliases,
)

__all__ = [
    "enrich_official_aliases",
]

sys.modules[__name__] = _impl
