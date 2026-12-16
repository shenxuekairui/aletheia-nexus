"""Compatibility shim for :mod:`aletheia_nexus.services.supplements`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import supplements as _impl
from aletheia_nexus.services.supplements import (
    acquire_supplements,
    attachment_role,
    discover_attachments,
    discover_supplement_candidates,
    rebuild_supplement_inventory,
    supplement_outcome,
    validate_downloaded_attachment,
)

__all__ = [
    "acquire_supplements",
    "attachment_role",
    "discover_attachments",
    "discover_supplement_candidates",
    "rebuild_supplement_inventory",
    "supplement_outcome",
    "validate_downloaded_attachment",
]

sys.modules[__name__] = _impl
