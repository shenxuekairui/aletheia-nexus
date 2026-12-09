"""Structured redacted JSONL logging and exception root-cause summarization."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from datetime import datetime, timezone
from http.cookiejar import CookieJar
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
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?"
    r"(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
    re.I,
)
_QUOTED_KV_RE = re.compile(
    r"""(?P<q>\\?["'])(?P<key>[A-Za-z0-9_.-]{1,64})(?P=q)\s*:\s*"""
    r"""(?P<vq>\\?["'])(?P<val>(?:\\.|[^"'\\])*)(?P=vq)"""
)
_AUTH_SCHEME_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}")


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


def _redact_quoted_kv_match(match: re.Match[str]) -> str:
    key = match.group("key")
    if not is_sensitive_key(key):
        return match.group(0)
    q = match.group("q")
    vq = match.group("vq")
    return f"{q}{key}{q}: {vq}[REDACTED]{vq}"


def _redact_string(text: str, *, max_str_len: int | None = 4096) -> str:
    scrubbed = _PDF_FRAGMENT_RE.sub("<pdf-bytes-redacted>", text)
    scrubbed = _PEM_PRIVATE_KEY_RE.sub("[REDACTED_PRIVATE_KEY]", scrubbed)
    scrubbed = _URL_RE.sub(_redact_url_match, scrubbed)
    scrubbed = _QUOTED_KV_RE.sub(_redact_quoted_kv_match, scrubbed)
    scrubbed = _HEADER_RE.sub(lambda m: f"{m.group(1)}: [REDACTED]", scrubbed)
    scrubbed = _INLINE_PARAM_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", scrubbed)
    scrubbed = _AUTH_SCHEME_RE.sub(lambda m: f"{m.group(1)} [REDACTED]", scrubbed)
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


def _safe_getattr(obj: object, name: str, default: Any = None) -> Any:
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


def _safe_str(obj: object) -> str:
    try:
        return str(obj)
    except Exception:
        return type(obj).__name__


def _first_int(values: list[object]) -> int | None:
    for item in values:
        if isinstance(item, int) and not isinstance(item, bool):
            return item
    return None


def _extract_url_from_exc(chain: list[BaseException], attr: str) -> str | None:
    for err in chain:
        holder = _safe_getattr(err, attr, None)
        raw_url = _safe_getattr(holder, "url", None) if holder is not None else None
        if raw_url is not None:
            redacted = redact_url_for_record(_safe_str(raw_url))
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
        next_cause = _safe_getattr(current, "__cause__", None)
        next_context = _safe_getattr(current, "__context__", None)
        current = (
            next_cause
            if isinstance(next_cause, BaseException)
            else (next_context if isinstance(next_context, BaseException) else None)
        )
    root_cause = chain[-1]

    http_status = _first_int(
        [
            val
            for err in chain
            for val in (
                _safe_getattr(
                    _safe_getattr(err, "response", None), "status_code", None
                ),
                _safe_getattr(err, "http_status", None),
            )
        ]
    )
    winerror = _first_int([_safe_getattr(err, "winerror", None) for err in chain])
    raw_errno = _first_int([_safe_getattr(err, "errno", None) for err in chain])
    effective_errno = winerror if winerror is not None else raw_errno

    explicit_code: str | None = None
    for err in chain:
        candidate = _safe_getattr(err, "code", None)
        if candidate is not None:
            candidate_text = _safe_str(candidate).strip()
            if candidate_text:
                explicit_code = candidate_text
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
        message = _redact_string(_safe_str(exc), max_str_len=1200)[:1200]
    elif isinstance(root_cause, safe_types):
        message = _redact_string(_safe_str(root_cause), max_str_len=1200)[:1200]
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
    if isinstance(value, (CookieJar, httpx.Cookies)) or (
        "cookie" in type(value).__name__.lower()
    ):
        return "[REDACTED_COOKIES]"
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

    def _encode_record(self, record: dict[str, Any]) -> bytes:
        line = json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n"
        return line.encode("utf-8")

    def _bound_record_to_max_bytes(
        self, record: dict[str, Any]
    ) -> tuple[dict[str, Any], bytes]:
        encoded = self._encode_record(record)
        if len(encoded) <= self.max_bytes:
            return record, encoded

        original_bytes = len(encoded)
        bounded = dict(record)
        bounded["truncated"] = True
        bounded["details"] = {
            "_truncated": True,
            "original_bytes": original_bytes,
            "max_bytes": self.max_bytes,
        }
        encoded = self._encode_record(bounded)
        if len(encoded) <= self.max_bytes:
            return bounded, encoded

        if isinstance(bounded.get("root_cause"), dict):
            rc = bounded["root_cause"]
            bounded["root_cause"] = {
                "type": rc.get("type"),
                "code": rc.get("code"),
                "cause_type": rc.get("cause_type"),
                "http_status": rc.get("http_status"),
                "errno": rc.get("errno"),
                "truncated": True,
            }
        elif isinstance(bounded.get("root_cause"), str):
            bounded["root_cause"] = bounded["root_cause"][:256]
        encoded = self._encode_record(bounded)
        if len(encoded) <= self.max_bytes:
            return bounded, encoded

        bounded["details"] = None
        for key in ("stage", "doi", "job_id", "error_code", "event"):
            val = bounded.get(key)
            if isinstance(val, str) and len(val) > 64:
                bounded[key] = val[:64]
        encoded = self._encode_record(bounded)
        if len(encoded) <= self.max_bytes:
            return bounded, encoded

        minimal: dict[str, Any] = {
            "schema": EVENT_LOG_SCHEMA,
            "timestamp": bounded["timestamp"],
            "level": bounded.get("level"),
            "event": str(bounded.get("event") or "")[:32],
            "truncated": True,
        }
        encoded = self._encode_record(minimal)
        if len(encoded) <= self.max_bytes:
            return minimal, encoded

        tiny: dict[str, Any] = {"truncated": True}
        encoded = self._encode_record(tiny)
        if len(encoded) <= self.max_bytes:
            return tiny, encoded
        raise ValueError(
            f"max_bytes ({self.max_bytes}) is too small to store a valid JSONL record"
        )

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
        record, encoded = self._bound_record_to_max_bytes(record)
        with self._lock:
            self._validate_paths()
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self._validate_paths()
            self._rotate_if_needed(len(encoded))
            with self.log_path.open("ab") as handle:
                handle.write(encoded)
                handle.flush()
        return record
