"""Shared cancellation signal and task-receipt primitives. No UI dependencies."""

from datetime import datetime, timezone

from .logging_utils import redact_sensitive


class TaskCancelled(RuntimeError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def safe_data(value):
    """No raw exception/provider body or environment credential in task receipts."""
    return redact_sensitive(value, max_str_len=None)
