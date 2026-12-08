"""Structured redacted JSONL logging and exception root-cause summarization."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

import httpx

from aletheia_nexus.core.urls import redact_url_for_record

EVENT_LOG_SCHEMA = "aletheia-nexus/event-log/v1"

_SENSITIVE_EXACT_KEYS = re.compile(
    r"^(?:authorization|cookie|set-cookie|apikey|secret|password|passwd|"
    r"token|signature|sig|credential|credentials|key|"
    r"x[-_]an[-_]preview[-_]token|x[-_]amz[-_]signature|"
    r"x[-_]amz[-_]security[-_]token|x[-_]els[-_]apikey|x[-_]els[-_]insttoken)$",
    re.I,
)
_SENSITIVE_COMPOUND_KEYS = re.compile(
    r"(?:^|[-_])(?:api|secret|access|private|auth|signing|encryption|session)[-_]?key$|"
    r"(?:^|[-_])(?:access|bearer|auth|authorization|inst|refresh|session|security|preview)[-_]?token$|"
    r"(?:^|[-_])(?:secret|password|passwd|cookie|credential|credentials|signature)$",
    re.I,
)
_ENV_SECRET_KEY = re.compile(
    r"(?:api[_-]?key|secret|password|cookie|authorization|access[_-]?token|token)",
    re.I,
)
_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.I)
_HEADER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(Authorization|Set-Cookie|Cookie|X-AN-Preview-Token)\s*:\s*[^\r\n]+"
)
_INLINE_PARAM_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])("
    r"X-Amz-Signature|X-Amz-Security-Token|X-AN-Preview-Token|"
    r"api[-_]?key|access[-_]?token|bearer[-_]?token|auth[-_]?token|"
    r"secret[-_]?key|token|sig|key"
    r")\s*=\s*[^\s&;,\]\)\"']+"
)
_PDF_FRAGMENT_RE = re.compile(r"%PDF-[\s\S]*")


def is_sensitive_key(key: str) -> bool:
    """Return True only for explicit credential/secret keys (never benign *_key)."""
    normalized = key.strip()
    return bool(
        _SENSITIVE_EXACT_KEYS.match(normalized)
        or _SENSITIVE_COMPOUND_KEYS.search(normalized)
    )


def is_reparse_point(path: Path) -> bool:
    """Return True if path is a symlink or Windows junction/reparse point."""
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        return True
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    return bool(
        getattr(st, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _redact_url_match(match: re.Match[str]) -> str:
    raw = match.group(0)
    trailing = ""
    while raw and raw[-1] in ").,;]}":
        if raw[-1] == ")" and raw.count("(") >= raw.count(")"):
            break
        if raw[-1] == "]" and raw.count("[") >= raw.count("]"):
            break
        trailing = raw[-1] + trailing
        raw = raw[:-1]
    redacted = redact_url_for_record(raw)
    return f"{redacted or ''}{trailing}"


def _redact_string(text: str, *, max_str_len: int | None = 4096) -> str:
    scrubbed = _PDF_FRAGMENT_RE.sub("<pdf-bytes-redacted>", text)
    scrubbed = _URL_RE.sub(_redact_url_match, scrubbed)
    scrubbed = _HEADER_RE.sub(lambda m: f"{m.group(1)}: [REDACTED]", scrubbed)
    scrubbed = _INLINE_PARAM_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", scrubbed)
    env_secrets = sorted(
        {
            secret
            for env_key, secret in os.environ.items()
            if _ENV_SECRET_KEY.search(env_key) and len(secret) >= 8
        },
        key=len,
        reverse=True,
    )
    for secret in env_secrets:
        if secret in scrubbed:
            scrubbed = scrubbed.replace(secret, "[REDACTED]")
    if max_str_len is not None and len(scrubbed) > max_str_len:
        return scrubbed[:max_str_len]
    return scrubbed


def _first_int(values: list[object]) -> int | None:
    for item in values:
        if isinstance(item, int) and not isinstance(item, bool):
            return item
    return None


def _extract_url_from_exc(chain: list[BaseException], attr: str) -> str | None:
    for err in chain:
        holder = getattr(err, attr, None)
        raw_url = getattr(holder, "url", None) if holder is not None else None
        if raw_url is not None:
            redacted = redact_url_for_record(str(raw_url))
            if redacted is not None:
                return _redact_string(redacted, max_str_len=1200)
    return None


def summarize_exception(exc: BaseException) -> dict[str, Any]:
    """Summarize an exception and its deepest root cause without leaking secrets."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = (
            current.__cause__
            if current.__cause__ is not None
            else current.__context__
        )
    root_cause = chain[-1]

    http_status = _first_int(
        [
            val
            for err in chain
            for val in (
                getattr(getattr(err, "response", None), "status_code", None),
                getattr(err, "http_status", None),
            )
        ]
    )
    winerror = _first_int([getattr(err, "winerror", None) for err in chain])
    raw_errno = _first_int([getattr(err, "errno", None) for err in chain])
    effective_errno = winerror if winerror is not None else raw_errno

    explicit_code: str | None = None
    for err in chain:
        candidate = getattr(err, "code", None)
        if candidate is not None and str(candidate).strip():
            explicit_code = str(candidate).strip()
            break

    if explicit_code:
        code = _redact_string(explicit_code, max_str_len=120)
    elif http_status is not None:
        code = f"http_{http_status}"
    elif effective_errno is not None:
        code = f"errno_{effective_errno}"
    else:
        code = type(exc).__name__

    safe_types = (ValueError, FileNotFoundError, OSError, httpx.HTTPError)
    if isinstance(exc, safe_types):
        message = _redact_string(str(exc), max_str_len=1200)[:1200]
    elif isinstance(root_cause, safe_types):
        message = _redact_string(str(root_cause), max_str_len=1200)[:1200]
    else:
        message = _redact_string(code or "See service diagnostics", max_str_len=1200)[
            :1200
        ]

    summary: dict[str, Any] = {
        "type": type(exc).__name__,
        "code": code,
        "cause_type": type(root_cause).__name__,
        "http_status": http_status,
        "errno": effective_errno,
        "message": message,
    }
    if winerror is not None:
        summary["winerror"] = winerror

    request_url = _extract_url_from_exc(chain, "request")
    if request_url is not None:
        summary["request_url"] = request_url
    response_url = _extract_url_from_exc(chain, "response")
    if response_url is not None:
        summary["response_url"] = response_url

    return summary


def redact_sensitive(value: Any, *, max_str_len: int | None = 4096) -> Any:
    """Recursively redact secrets, headers, tokens, URLs, and raw PDF/binary bytes."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<bytes len={len(value)}>"
    if isinstance(value, Path):
        return _redact_string(str(value), max_str_len=max_str_len)
    if isinstance(value, BaseException):
        return redact_sensitive(summarize_exception(value), max_str_len=max_str_len)
    if isinstance(value, str):
        return _redact_string(value, max_str_len=max_str_len)
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for raw_key, item in value.items():
            key_str = str(raw_key)
            if is_sensitive_key(key_str):
                result[key_str] = "[REDACTED]"
            else:
                result[key_str] = redact_sensitive(item, max_str_len=max_str_len)
        return result
    if isinstance(value, (list, tuple)):
        return [redact_sensitive(item, max_str_len=max_str_len) for item in value]
    if isinstance(value, (set, frozenset)):
        items = [redact_sensitive(item, max_str_len=max_str_len) for item in value]
        return sorted(items, key=str)
    return _redact_string(str(value), max_str_len=max_str_len)


class WorkspaceEventLogger:
    """Thread-safe 10 MiB rotating JSONL event logger under <workspace>/logs/."""

    def __init__(
        self,
        workspace: str | Path,
        *,
        max_bytes: int = 10 * 1024 * 1024,
        backup_count: int = 5,
    ) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if backup_count < 0:
            raise ValueError("backup_count must be non-negative")
        self.workspace = Path(workspace).expanduser()
        self.log_dir = self.workspace / "logs"
        self.log_path = self.log_dir / "an-events.jsonl"
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self._lock = RLock()

    def _backup_path(self, index: int) -> Path:
        return self.log_path.with_name(f"{self.log_path.name}.{index}")

    def _validate_paths(self) -> None:
        targets = [self.workspace, self.log_dir, self.log_path]
        for idx in range(1, self.backup_count + 1):
            targets.append(self._backup_path(idx))
        for target in targets:
            if is_reparse_point(target):
                raise ValueError(
                    "Workspace event log cannot traverse symbolic links or junctions"
                )
        if self.log_dir.exists() and self.workspace.exists():
            ws_resolved = self.workspace.resolve()
            dir_resolved = self.log_dir.resolve()
            if not dir_resolved.is_relative_to(ws_resolved):
                raise ValueError(
                    "Workspace event log directory cannot escape workspace"
                )

    def _rotate_if_needed(self, next_bytes: int) -> None:
        if not self.log_path.exists():
            return
        if self.log_path.stat().st_size + next_bytes <= self.max_bytes:
            return
        if self.backup_count == 0:
            self.log_path.unlink(missing_ok=True)
            return
        for idx in range(self.backup_count, 1, -1):
            src = self._backup_path(idx - 1)
            dst = self._backup_path(idx)
            if src.exists():
                if is_reparse_point(src) or is_reparse_point(dst):
                    raise ValueError("Backup log file cannot be a symbolic link")
                os.replace(src, dst)
        first_backup = self._backup_path(1)
        if is_reparse_point(first_backup):
            raise ValueError("Backup log file cannot be a symbolic link")
        os.replace(self.log_path, first_backup)

    def log_event(
        self,
        event: str,
        *,
        level: str = "INFO",
        job_id: str | None = None,
        doi: str | None = None,
        stage: str | None = None,
        error_code: str | None = None,
        root_cause: dict[str, Any] | str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        record: dict[str, Any] = {
            "schema": EVENT_LOG_SCHEMA,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": redact_sensitive(level),
            "event": redact_sensitive(event),
            "job_id": redact_sensitive(job_id),
            "doi": redact_sensitive(doi),
            "stage": redact_sensitive(stage),
            "error_code": redact_sensitive(error_code),
            "root_cause": redact_sensitive(root_cause),
            "details": redact_sensitive(details) if details is not None else None,
        }
        line = json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n"
        encoded = line.encode("utf-8")
        with self._lock:
            self._validate_paths()
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self._validate_paths()
            self._rotate_if_needed(len(encoded))
            with self.log_path.open("ab") as handle:
                handle.write(encoded)
                handle.flush()
        return record
