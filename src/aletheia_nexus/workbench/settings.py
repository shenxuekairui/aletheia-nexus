"""Compatibility shim for :mod:`aletheia_nexus.services.settings`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import settings as _impl
from aletheia_nexus.services.settings import (
    SCHEMA,
    SECRET_KEY,
    SettingsStore,
    atomic_json,
    atomic_replace,
    check_preferences,
    state_directory,
)

__all__ = [
    "SCHEMA",
    "SECRET_KEY",
    "SettingsStore",
    "atomic_json",
    "atomic_replace",
    "check_preferences",
    "state_directory",
]

sys.modules[__name__] = _impl
