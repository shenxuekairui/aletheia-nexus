"""Compatibility shim for :mod:`aletheia_nexus.services.input_normalization`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import input_normalization as _impl
from aletheia_nexus.services.input_normalization import (
    DEFAULT_OPTIONS,
    MAX_INPUT_BYTES,
    MAX_INPUT_CHARACTERS,
    MAX_OUTPUT_TOKENS,
    NORMALIZATION_PROMPT,
    RESPONSE_SCHEMA,
    STRATEGY,
    InputNormalizationService,
    input_normalization_options,
    normalization_options,
    validate_input_text,
)

__all__ = [
    "DEFAULT_OPTIONS",
    "MAX_INPUT_BYTES",
    "MAX_INPUT_CHARACTERS",
    "MAX_OUTPUT_TOKENS",
    "NORMALIZATION_PROMPT",
    "RESPONSE_SCHEMA",
    "STRATEGY",
    "InputNormalizationService",
    "input_normalization_options",
    "normalization_options",
    "validate_input_text",
]

sys.modules[__name__] = _impl
