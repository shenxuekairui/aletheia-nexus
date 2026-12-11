"""Compatibility shim for :mod:`aletheia_nexus.services.library`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import library as _impl
from aletheia_nexus.services.library import (
    DEFAULT_VIEWS,
    FIELDS,
    SCHEMA,
    TEMPLATES,
    LibraryService,
    collect_import_paths,
)

__all__ = [
    "DEFAULT_VIEWS",
    "FIELDS",
    "SCHEMA",
    "TEMPLATES",
    "LibraryService",
    "collect_import_paths",
]

sys.modules[__name__] = _impl
