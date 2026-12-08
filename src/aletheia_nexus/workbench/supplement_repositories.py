"""Compatibility shim for :mod:`aletheia_nexus.services.supplement_repositories`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import supplement_repositories as _impl
from aletheia_nexus.services.supplement_repositories import (
    discover_pmc_attachments,
    discover_pmc_version_attachments,
    file_url_allowed,
)

__all__ = [
    "discover_pmc_attachments",
    "discover_pmc_version_attachments",
    "file_url_allowed",
]

sys.modules[__name__] = _impl
