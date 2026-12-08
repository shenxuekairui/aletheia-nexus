"""Compatibility shim for :mod:`aletheia_nexus.services.standalone_supplements`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import standalone_supplements as _impl
from aletheia_nexus.services.standalone_supplements import (
    ROLES,
    ROOT,
    SCHEMA,
    StandaloneSupplementService,
)

__all__ = [
    "ROOT",
    "ROLES",
    "SCHEMA",
    "StandaloneSupplementService",
]

sys.modules[__name__] = _impl
