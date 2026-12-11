"""Compatibility shim for :mod:`aletheia_nexus.services.acquisition_input`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import acquisition_input as _impl
from aletheia_nexus.services.acquisition_input import (
    build_input_preview,
    is_bracket_group,
    normalize_request,
    parse_text_input,
    structured_entries,
)

__all__ = [
    "build_input_preview",
    "is_bracket_group",
    "normalize_request",
    "parse_text_input",
    "structured_entries",
]

sys.modules[__name__] = _impl
