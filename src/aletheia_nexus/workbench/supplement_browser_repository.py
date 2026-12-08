"""Compatibility shim for :mod:`aletheia_nexus.services.supplement_browser_repository`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import supplement_browser_repository as _impl
from aletheia_nexus.services.supplement_browser_repository import (
    read_pmc_evidence,
    read_public_manifest,
)

__all__ = [
    "read_pmc_evidence",
    "read_public_manifest",
]

sys.modules[__name__] = _impl
