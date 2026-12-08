"""Compatibility shim for :mod:`aletheia_nexus.services.scientific_text`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import scientific_text as _impl
from aletheia_nexus.services.scientific_text import (
    scientific_filename_text,
)

__all__ = [
    "scientific_filename_text",
]

sys.modules[__name__] = _impl
