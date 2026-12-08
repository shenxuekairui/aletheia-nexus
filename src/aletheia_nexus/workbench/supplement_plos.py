"""Compatibility shim for :mod:`aletheia_nexus.services.supplement_plos`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import supplement_plos as _impl
from aletheia_nexus.services.supplement_plos import (
    storage_url_allowed,
)

__all__ = [
    "storage_url_allowed",
]

sys.modules[__name__] = _impl
