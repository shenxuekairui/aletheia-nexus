"""Shared cancellation signal and task-receipt primitives. No UI dependencies."""

from datetime import datetime, timezone

from .logging_utils import redact_sensitive

_IMPORT_ERRORS = {
    "local PDF is unreadable": "IMPORT_PDF_UNREADABLE",
    "local PDF requires a password": "IMPORT_PDF_ENCRYPTED",
    "local PDF contains no pages": "IMPORT_PDF_EMPTY",
    "select a PDF": "IMPORT_PDF_REQUIRED",
}
_IMPORT_CODES = frozenset(_IMPORT_ERRORS.values()) | {
    "IMPORT_FILE_MISSING",
    "IMPORT_ACCESS_DENIED",
}


def import_failure_code(error: object, code: object = None) -> str | None:
    """Return a fixed category for local imports, including older string-only receipts."""
    if isinstance(code, str) and code in _IMPORT_CODES:
        return code
    if isinstance(error, FileNotFoundError):
        return "IMPORT_FILE_MISSING"
    if isinstance(error, PermissionError):
        return "IMPORT_ACCESS_DENIED"
    if isinstance(error, ValueError):
        error = str(error)
    if not isinstance(error, str):
        return None
    if error.startswith(("[Errno 2]", "[WinError 2]", "[WinError 3]")):
        return "IMPORT_FILE_MISSING"
    if error.startswith(("[Errno 13]", "[WinError 5]", "[WinError 32]")):
        return "IMPORT_ACCESS_DENIED"
    return _IMPORT_ERRORS.get(error.partition(":")[0])


class TaskCancelled(RuntimeError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def safe_data(value):
    """No raw exception/provider body or environment credential in task receipts."""
    return redact_sensitive(value, max_str_len=None)
