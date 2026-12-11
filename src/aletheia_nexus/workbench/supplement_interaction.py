"""Compatibility shim for :mod:`aletheia_nexus.services.supplement_interaction`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import supplement_interaction as _impl
from aletheia_nexus.services.supplement_interaction import (
    SIInteraction,
    SIWaitStopped,
)

__all__ = [
    "SIInteraction",
    "SIWaitStopped",
]

sys.modules[__name__] = _impl
