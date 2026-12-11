"""Compatibility shim for :mod:`aletheia_nexus.services.supplement_inventory`."""

from __future__ import annotations

import sys

from aletheia_nexus.services import supplement_inventory as _impl
from aletheia_nexus.services.supplement_inventory import (
    CLEAR,
    DELIVERED,
    SCHEMA,
    candidate_id,
    incomplete_discovery_errors,
    reconcile_delivery,
    reconcile_inventory,
    record_delivery,
    record_source,
)

__all__ = [
    "CLEAR",
    "DELIVERED",
    "SCHEMA",
    "candidate_id",
    "incomplete_discovery_errors",
    "reconcile_delivery",
    "reconcile_inventory",
    "record_delivery",
    "record_source",
]

sys.modules[__name__] = _impl
