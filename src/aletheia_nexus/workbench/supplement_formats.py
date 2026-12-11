"""Compatibility shim for :mod:`aletheia_nexus.services.supplement_formats`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import supplement_formats as _impl
from aletheia_nexus.services.supplement_formats import (
    MIME_SUFFIXES,
    reject_reference_only_archive,
    resolve_extension,
    response_filename_suffix,
    validate_isobmff_container,
    validate_rar_archive,
)

__all__ = [
    "MIME_SUFFIXES",
    "reject_reference_only_archive",
    "resolve_extension",
    "response_filename_suffix",
    "validate_isobmff_container",
    "validate_rar_archive",
]

sys.modules[__name__] = _impl
