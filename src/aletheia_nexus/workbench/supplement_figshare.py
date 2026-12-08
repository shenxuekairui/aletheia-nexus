"""Compatibility shim for :mod:`aletheia_nexus.services.supplement_figshare`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import supplement_figshare as _impl
from aletheia_nexus.services.supplement_figshare import (
    API,
    BASIS,
    MAX_FILES,
    MAX_JSON_BYTES,
    MAX_RECORDS,
    PUBLISHER_BASIS,
    PUBLISHERS,
    discover_acs_attachments,
    discover_publisher_attachments,
    file_url_allowed,
)

__all__ = [
    "API",
    "BASIS",
    "MAX_FILES",
    "MAX_JSON_BYTES",
    "MAX_RECORDS",
    "PUBLISHERS",
    "PUBLISHER_BASIS",
    "discover_acs_attachments",
    "discover_publisher_attachments",
    "file_url_allowed",
]

sys.modules[__name__] = _impl
