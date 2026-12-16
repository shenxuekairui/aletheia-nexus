"""Headless system diagnostics and redacted diagnostic bundle export."""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
import platform
import re
import shutil
import sys
import zipfile
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from aletheia_nexus.acquire.access.browser_engine.runtime import (
    fixed_installed_browser,
    fixed_portable_browser,
)
from aletheia_nexus.core.logging_utils import (
    EVENT_LOG_SCHEMA,
    contains_bare_secret_token,
    is_reparse_point,
    redact_sensitive,
    sanitize_diagnostic_value,
)
from aletheia_nexus.core.task_control import import_failure_code
from aletheia_nexus.core.urls import redact_url_for_record

DIAGNOSTIC_BUNDLE_SCHEMA = "aletheia-nexus/diagnostic-bundle/v1"
_FAILED_TASK_STATUSES = frozenset({"FAILED", "PARTIAL", "INTERRUPTED"})
_ALLOWED_TEMPLATE_PLACEHOLDERS = frozenset(
    {
        "year",
        "journal",
        "first_author",
        "title_original",
        "title_zh",
        "custom_name",
        "title",
        "doi",
        "author",
    }
)
_TEMPLATE_TOKEN_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}|([-_.\s/]+)")
_SAFE_SCHEMA_RE = re.compile(r"^[A-Za-z0-9_./-]{1,80}$")
_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,99}$")
_SAFE_CODE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_SAFE_DIAG_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SAFE_STATUS_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,39}$")
_SAFE_TIMESTAMP_RE = re.compile(
    r"^\d{4}(?:-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?)?$"
)
_SAFE_BYTES_PLACEHOLDER_RE = re.compile(r"^<bytes len=\d+>$")
_LEGACY_EXC_PREFIX_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Interrupt|Exit|Cancelled|Failure))\s*:"
)
_LEGACY_HTTP_STATUS_RE = re.compile(
    r"(?i)\bHTTP(?:\s+status)?\s*[:=]?\s*([1-5]\d{2})\b"
)
_LEGACY_WINERROR_RE = re.compile(r"(?i)\bWinError\s+(\d{1,6})\b")
_LEGACY_ERRNO_RE = re.compile(r"(?i)\[Errno\s+(\d{1,6})\]")
_ALLOWED_LOG_LEVELS = frozenset(
    {"DEBUG", "INFO", "WARNING", "WARN", "ERROR", "CRITICAL"}
)
_ALLOWED_TITLE_MODES = frozenset({"bilingual", "zh", "original", "custom"})
_ALLOWED_ROW_HEIGHTS = frozenset({"compact", "standard", "comfortable"})
_ALLOWED_LAUNCH_MODES = frozenset({"auto", "normal", "managed"})
_ALLOWED_RESEARCH_MODES = frozenset({"local", "parsed", "hybrid", "direct"})
_TASK_DIAGNOSTIC_KEYS = (
    "original_batch_key",
    "effective_batch_key",
    "paper_key",
    "request_key",
    "batch_key",
    "key_hint",
)
_TASK_PARAMETER_BOOL_KEYS = frozenset(
    {
        "include_si",
        "include_peer_review",
        "public_only",
        "browser_enabled",
        "allow_fake_ip",
        "headless",
    }
)
_TASK_PARAMETER_NUM_KEYS = frozenset(
    {
        "max_calls",
        "max_supplement_rounds",
        "context_pages",
        "si_max_files",
        "si_max_bytes",
        "scope_epoch",
        "max_cost",
    }
)
_TASK_PARAMETER_TOKEN_KEYS = frozenset(
    {
        "mode",
        "extraction_strategy",
        "task_digest",
        "task_id",
        "scope_digest",
    }
)
_TASK_PARAMETER_ALLOWLIST = (
    _TASK_PARAMETER_BOOL_KEYS | _TASK_PARAMETER_NUM_KEYS | _TASK_PARAMETER_TOKEN_KEYS
)
_LOG_DETAIL_NUM_KEYS = frozenset(
    {
        "elapsed_seconds",
        "duration_seconds",
        "duration_ms",
        "count",
        "index",
        "total",
        "http_status",
        "errno",
        "os_errno",
        "winerror",
        "original_bytes",
        "max_bytes",
    }
)
_LOG_DETAIL_CODE_KEYS = frozenset(
    {
        "kind",
        "phase",
        "step",
        "status",
        "stage_code",
        "error_code",
        "error_type",
    }
)
_LOG_DETAIL_ALLOWLIST = (
    _LOG_DETAIL_NUM_KEYS
    | _LOG_DETAIL_CODE_KEYS
    | frozenset({"truncated", "url", "raw"})
)
_ACQUISITION_SETTING_ALLOWLIST = frozenset(
    {
        "include_si",
        "browser_enabled",
        "public_only",
        "auto_metadata",
        "auto_resume_interaction",
        "auto_official_api",
        "max_si_files",
        "si_max_bytes",
        "interaction_timeout",
        "bulk_interval",
        "timeout",
        "max_route_attempts",
        "max_file_attempts",
        "allow_fake_ip",
    }
)
_BROWSER_SETTING_ALLOWLIST = frozenset(
    {"headless", "launch_mode", "use_system_proxy", "direct_connection"}
)
_RESEARCH_SETTING_ALLOWLIST = frozenset(
    {
        "include_si",
        "mode",
        "extraction_strategy",
        "context_pages",
        "max_supplement_rounds",
        "max_calls",
    }
)


def collect_doctor_snapshot(
    *,
    find_spec: Callable[[str], Any] | None = None,
    which: Callable[[str], str | None] | None = None,
    fixed_installed: Callable[[], Any] | None = None,
    fixed_portable: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Collect a JSON-safe, redacted local environment readiness snapshot."""
    find_spec_fn = find_spec or importlib.util.find_spec
    which_fn = which or shutil.which
    installed_fn = fixed_installed or fixed_installed_browser
    portable_fn = fixed_portable or fixed_portable_browser

    has_playwright = find_spec_fn("playwright") is not None
    has_chromium = False
    if has_playwright:
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as driver:
                has_chromium = Path(driver.chromium.executable_path).is_file()
        except Exception:
            has_chromium = False

    installed_runtime = installed_fn()
    portable_runtime = portable_fn()
    safe_runtime = installed_runtime or portable_runtime
    fixed_runtime_path: str | None = None
    if isinstance(installed_runtime, tuple) and len(installed_runtime) >= 2:
        fixed_runtime_path = str(installed_runtime[1])
    elif installed_runtime is not None:
        fixed_runtime_path = str(installed_runtime)
    elif portable_runtime is not None:
        fixed_runtime_path = str(portable_runtime)

    poppler_ready = bool(which_fn("pdftoppm"))
    tesseract_ready = bool(which_fn("tesseract"))

    recommendations: list[str] = []
    if not has_playwright:
        setup = 'Install optional browser support: python -m pip install "aletheia-nexus[browser]"'
        if not safe_runtime and not has_chromium:
            setup += " && python -m playwright install chromium"
        recommendations.append(setup)
    if not safe_runtime:
        recommendations.append(
            "Provision a private fixed runtime: aletheia-nexus browser-install"
        )
    if not poppler_ready or not tesseract_ready:
        recommendations.append(
            "Install Poppler (pdftoppm) and Tesseract (tesseract) on PATH to enable parse --ocr."
        )

    snapshot: dict[str, Any] = {
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "sys_platform": sys.platform,
        "browser_extra_installed": bool(has_playwright),
        "playwright_chromium_present": bool(has_chromium),
        "fixed_runtime_available": bool(safe_runtime),
        "fixed_runtime_path": (
            redact_sensitive(fixed_runtime_path) if fixed_runtime_path else None
        ),
        "poppler_ready": poppler_ready,
        "tesseract_ready": tesseract_ready,
        "recommendations": recommendations,
    }
    redacted = redact_sensitive(snapshot)
    return dict(redacted) if isinstance(redacted, dict) else snapshot


def _resolve_workspace(
    workspace: str | Path | None,
    paths: Any,
) -> Path | None:
    if workspace is not None:
        return Path(workspace).expanduser()
    if paths is not None:
        candidate = getattr(paths, "workspace", None)
        if candidate is not None:
            return Path(candidate).expanduser()
    return None


def _safe_workspace_root(ws: Path | None) -> Path | None:
    if ws is None:
        return None
    if not ws.exists() or is_reparse_point(ws) or not ws.is_dir():
        return None
    return ws.resolve()


def _app_version() -> str:
    try:
        return importlib.metadata.version("aletheia-nexus")
    except importlib.metadata.PackageNotFoundError:
        return "0.9.0"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _safe_schema(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if (
        cleaned
        and _SAFE_SCHEMA_RE.fullmatch(cleaned)
        and not contains_bare_secret_token(cleaned)
    ):
        return cleaned
    return None


def _safe_identifier(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if (
        cleaned
        and _SAFE_IDENTIFIER_RE.fullmatch(cleaned)
        and not contains_bare_secret_token(cleaned)
    ):
        return cleaned
    return None


def _safe_code_token(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if (
        cleaned
        and _SAFE_CODE_TOKEN_RE.fullmatch(cleaned)
        and not contains_bare_secret_token(cleaned)
    ):
        return cleaned
    return None


def _safe_diag_key(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if (
        cleaned
        and _SAFE_DIAG_KEY_RE.fullmatch(cleaned)
        and not contains_bare_secret_token(cleaned)
    ):
        return cleaned
    return None


def _safe_status(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if (
        cleaned
        and _SAFE_STATUS_RE.fullmatch(cleaned)
        and not contains_bare_secret_token(cleaned)
    ):
        return cleaned
    return None


def _safe_timestamp(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if cleaned and _SAFE_TIMESTAMP_RE.fullmatch(cleaned):
        return cleaned
    return None


def _safe_origin_url(raw: Any) -> str | None:
    """Project a URL to scheme://host[:port] only, stripping userinfo, path, and query."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    redacted = redact_url_for_record(raw.strip())
    if not redacted or redacted == "[unparseable-url]":
        return None
    try:
        parts = urlsplit(redacted)
        scheme = parts.scheme.lower()
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if (
        scheme not in {"http", "https", "socks5", "socks5h", "socks4", "socks4a"}
        or not hostname
    ):
        return None
    host = f"[{hostname}]" if ":" in hostname else hostname
    netloc = host if port is None else f"{host}:{port}"
    return urlunsplit((scheme, netloc, "", "", ""))


def _compute_duration_seconds(payload: Mapping[str, Any]) -> float | None:
    raw_duration = payload.get("duration_seconds")
    if isinstance(raw_duration, (int, float)) and not isinstance(raw_duration, bool):
        return round(float(raw_duration), 3)
    start_raw = payload.get("created_at")
    end_raw = payload.get("finished_at") or payload.get("updated_at")
    if isinstance(start_raw, str) and isinstance(end_raw, str):
        try:
            start_dt = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
            end_dt = datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
            delta = (end_dt - start_dt).total_seconds()
            if delta >= 0:
                return round(delta, 3)
        except ValueError:
            return None
    return None


def _project_error_mapping(
    raw_error: Any, *, path_roots: Mapping[str, str | Path | None]
) -> dict[str, Any] | None:
    """Project error payloads strictly to safe structured codes; never copy raw exception text."""
    _ = path_roots
    if raw_error is None:
        return None
    if isinstance(raw_error, str):
        projected: dict[str, Any] = {}
        exc_match = _LEGACY_EXC_PREFIX_RE.match(raw_error)
        if exc_match:
            exc_type = _safe_identifier(exc_match.group(1))
            if exc_type is not None:
                projected["type"] = exc_type
                projected["code"] = exc_type
        http_match = _LEGACY_HTTP_STATUS_RE.search(raw_error)
        if http_match:
            projected["http_status"] = int(http_match.group(1))
        win_match = _LEGACY_WINERROR_RE.search(raw_error)
        if win_match:
            projected["winerror"] = int(win_match.group(1))
        errno_match = _LEGACY_ERRNO_RE.search(raw_error)
        if errno_match:
            projected["errno"] = int(errno_match.group(1))
        projected["message"] = "[REDACTED]"
        return projected
    if not isinstance(raw_error, Mapping):
        return {"message": "[REDACTED]"}

    projected = {}
    for ident_key in ("type", "cause_type"):
        if ident_key in raw_error:
            val = raw_error.get(ident_key)
            if val is None:
                projected[ident_key] = None
            else:
                safe_ident = _safe_identifier(val)
                if safe_ident is not None:
                    projected[ident_key] = safe_ident
    if "code" in raw_error:
        val = raw_error.get("code")
        if val is None:
            projected["code"] = None
        else:
            safe_code = _safe_code_token(val)
            projected["code"] = (
                safe_code
                if safe_code is not None
                else projected.get("type") or "unclassified_error"
            )
    for int_key in ("http_status", "errno", "winerror"):
        if int_key in raw_error:
            val = raw_error.get(int_key)
            if val is None or _is_int(val):
                projected[int_key] = val
    if "truncated" in raw_error:
        projected["truncated"] = bool(raw_error.get("truncated"))
    for url_key in ("request_url", "response_url"):
        if url_key in raw_error:
            projected[url_key] = _safe_origin_url(raw_error.get(url_key))
    if "message" in raw_error and raw_error.get("message") is not None:
        projected["message"] = "[REDACTED]"
    return projected


def project_task_for_diagnostics(
    payload: Mapping[str, Any],
    *,
    workspace: str | Path | None = None,
    library: str | Path | None = None,
    library_state_dir: str | Path | None = None,
    home: str | Path | None = None,
    temp: str | Path | None = None,
) -> dict[str, Any]:
    """Project a task receipt through a strict non-sensitive allowlist."""
    path_roots: dict[str, str | Path | None] = {
        "workspace": workspace,
        "library": library,
        "library_state_dir": library_state_dir,
        "home": home,
        "temp": temp,
    }
    projected: dict[str, Any] = {}
    if "schema" in payload:
        val = payload.get("schema")
        if val is None:
            projected["schema"] = None
        else:
            safe_val = _safe_schema(val)
            if safe_val is not None:
                projected["schema"] = safe_val
    for id_key in ("id", "resume_of"):
        if id_key in payload:
            val = payload.get(id_key)
            if val is None:
                projected[id_key] = None
            else:
                safe_val = _safe_diag_key(val)
                if safe_val is not None:
                    projected[id_key] = safe_val
    for ts_key in (
        "created_at",
        "started_at",
        "updated_at",
        "finished_at",
        "interrupted_at",
    ):
        if ts_key in payload:
            val = payload.get(ts_key)
            if val is None:
                projected[ts_key] = None
            else:
                safe_val = _safe_timestamp(val)
                if safe_val is not None:
                    projected[ts_key] = safe_val
    if "status" in payload:
        val = payload.get("status")
        if val is None:
            projected["status"] = None
        else:
            safe_val = _safe_status(val)
            if safe_val is not None:
                projected["status"] = safe_val
    for code_key in ("kind", "waiting_reason", "stage_code", "error_code"):
        if code_key in payload:
            val = payload.get(code_key)
            if val is None:
                projected[code_key] = None
            else:
                safe_val = _safe_code_token(val)
                if safe_val is not None:
                    projected[code_key] = safe_val
    if "error_type" in payload:
        val = payload.get("error_type")
        if val is None:
            projected["error_type"] = None
        else:
            safe_val = _safe_identifier(val)
            if safe_val is not None:
                projected["error_type"] = safe_val

    for int_key in ("total", "current_index", "http_status", "errno", "winerror"):
        if int_key in payload:
            val = payload.get(int_key)
            if val is None or _is_int(val):
                projected[int_key] = val

    for bool_key in ("needs_recovery", "billing_uncertain"):
        if bool_key in payload:
            projected[bool_key] = bool(payload.get(bool_key))

    duration = _compute_duration_seconds(payload)
    if duration is not None:
        projected["duration_seconds"] = duration

    items = payload.get("items")
    if isinstance(items, list):
        projected["item_count"] = len(items)
    elif _is_int(payload.get("item_count")):
        projected["item_count"] = payload["item_count"]

    records = payload.get("records")
    if isinstance(records, list):
        projected["record_count"] = len(records)
        status_counts: dict[str, int] = {}
        import_errors: dict[str, int] = {}
        for rec in records:
            if isinstance(rec, Mapping):
                st = _safe_status(rec.get("status"))
                if st is not None:
                    status_counts[st] = status_counts.get(st, 0) + 1
                if payload.get("kind") == "import" and st == "FAILED":
                    code = import_failure_code(rec.get("error"), rec.get("error_code"))
                    if code:
                        import_errors[code] = import_errors.get(code, 0) + 1
        if import_errors:
            projected["import_error_counts"] = import_errors
        if status_counts:
            projected["record_status_counts"] = status_counts

    events = payload.get("events")
    if isinstance(events, list):
        projected["event_count"] = len(events)
        projected_events: list[dict[str, Any]] = []
        for ev in events:
            if isinstance(ev, Mapping):
                clean_ev: dict[str, Any] = {}
                if "at" in ev:
                    ts_val = _safe_timestamp(ev.get("at"))
                    if ts_val is not None:
                        clean_ev["at"] = ts_val
                if "status" in ev:
                    st_val = _safe_status(ev.get("status"))
                    if st_val is not None:
                        clean_ev["status"] = st_val
                if "action" in ev:
                    act_val = _safe_code_token(ev.get("action"))
                    if act_val is not None:
                        clean_ev["action"] = act_val
                if clean_ev:
                    projected_events.append(clean_ev)
        projected["events"] = projected_events

    for diag_key in _TASK_DIAGNOSTIC_KEYS:
        if diag_key in payload:
            val = payload.get(diag_key)
            if val is None:
                projected[diag_key] = None
            else:
                safe_val = _safe_diag_key(val)
                if safe_val is not None:
                    projected[diag_key] = safe_val

    raw_params = payload.get("parameters")
    if isinstance(raw_params, Mapping):
        clean_params: dict[str, Any] = {}
        for p_key in sorted(_TASK_PARAMETER_ALLOWLIST):
            if p_key not in raw_params:
                continue
            p_val = raw_params.get(p_key)
            if p_val is None:
                clean_params[p_key] = None
            elif p_key in _TASK_PARAMETER_BOOL_KEYS and isinstance(p_val, bool):
                clean_params[p_key] = p_val
            elif p_key in _TASK_PARAMETER_NUM_KEYS and _is_number(p_val):
                clean_params[p_key] = p_val
            elif p_key in _TASK_PARAMETER_TOKEN_KEYS:
                safe_tok = _safe_diag_key(p_val)
                if safe_tok is not None:
                    clean_params[p_key] = safe_tok
        if clean_params:
            projected["parameters"] = clean_params

    projected_error = _project_error_mapping(
        payload.get("error"), path_roots=path_roots
    )
    if projected_error is not None:
        projected["error"] = projected_error
        if not projected.get("error_type") and isinstance(
            projected_error.get("type"), str
        ):
            projected["error_type"] = projected_error["type"]
        if not projected.get("error_code") and isinstance(
            projected_error.get("code"), str
        ):
            projected["error_code"] = projected_error["code"]
        for int_key in ("http_status", "errno", "winerror"):
            if projected.get(int_key) is None and _is_int(projected_error.get(int_key)):
                projected[int_key] = projected_error[int_key]

    raw_result = payload.get("result")
    if isinstance(raw_result, Mapping):
        result_summary: dict[str, Any] = {}
        res_status = _safe_status(raw_result.get("status"))
        if res_status is not None:
            result_summary["status"] = res_status
        if isinstance(raw_result.get("items"), list):
            result_summary["item_count"] = len(raw_result["items"])
        if _is_int(raw_result.get("si_count")):
            result_summary["si_count"] = raw_result["si_count"]
        res_code = _safe_code_token(raw_result.get("error_code"))
        if res_code is None and isinstance(raw_result.get("error"), str):
            res_code = _safe_code_token(raw_result.get("error"))
            if res_code is None:
                exc_m = _LEGACY_EXC_PREFIX_RE.match(raw_result["error"])
                if exc_m:
                    res_code = _safe_identifier(exc_m.group(1))
        if res_code is not None:
            result_summary["error_code"] = res_code
        if result_summary:
            projected["result_summary"] = result_summary

    if (
        payload.get("interaction_resolution") is not None
        or payload.get("interaction_error_type") is not None
    ):
        projected["interaction_summary"] = {
            "resolution": _safe_code_token(payload.get("interaction_resolution")),
            "error_type": _safe_identifier(payload.get("interaction_error_type")),
        }

    sanitized = sanitize_diagnostic_value(projected, max_str_len=4096, **path_roots)
    return dict(sanitized) if isinstance(sanitized, dict) else {}


def _project_doctor_for_bundle(
    snapshot: Mapping[str, Any],
    *,
    path_roots: Mapping[str, str | Path | None],
) -> dict[str, Any]:
    raw_path = snapshot.get("fixed_runtime_path")
    projected: dict[str, Any] = {
        "python_version": str(snapshot.get("python_version") or sys.version.split()[0]),
        "platform": str(snapshot.get("platform") or platform.platform()),
        "sys_platform": str(snapshot.get("sys_platform") or sys.platform),
        "browser_extra_installed": bool(snapshot.get("browser_extra_installed")),
        "playwright_chromium_present": bool(
            snapshot.get("playwright_chromium_present")
        ),
        "fixed_runtime_available": bool(snapshot.get("fixed_runtime_available")),
        "fixed_runtime_path": (
            sanitize_diagnostic_value(str(raw_path), max_str_len=512, **path_roots)
            if raw_path
            else None
        ),
        "poppler_ready": bool(snapshot.get("poppler_ready")),
        "tesseract_ready": bool(snapshot.get("tesseract_ready")),
        "recommendations": [
            sanitize_diagnostic_value(str(item), max_str_len=512, **path_roots)
            for item in (snapshot.get("recommendations") or [])
        ],
    }
    return projected


def _safe_template_value(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw:
        return None
    if len(raw) > 120 or contains_bare_secret_token(raw):
        return "<CUSTOM>"
    pos = 0
    has_placeholder = False
    for match in _TEMPLATE_TOKEN_RE.finditer(raw):
        if match.start() != pos:
            return "<CUSTOM>"
        pos = match.end()
        placeholder = match.group(1)
        if placeholder is not None:
            if placeholder not in _ALLOWED_TEMPLATE_PLACEHOLDERS:
                return "<CUSTOM>"
            has_placeholder = True
    if pos != len(raw) or not has_placeholder:
        return "<CUSTOM>"
    return raw


def _project_settings_for_bundle(
    raw: Any,
    *,
    path_roots: Mapping[str, str | Path | None],
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {"error": "invalid_settings_shape"}
    projected: dict[str, Any] = {}
    if isinstance(raw.get("schema"), str):
        safe_schema = _safe_schema(raw["schema"])
        if safe_schema is not None:
            projected["schema"] = safe_schema

    raw_defaults = raw.get("defaults")
    if isinstance(raw_defaults, Mapping):
        clean_defaults: dict[str, Any] = {
            "library_root_configured": bool(raw_defaults.get("library_root"))
        }
        title_mode = raw_defaults.get("title_mode")
        if isinstance(title_mode, str) and title_mode:
            clean_defaults["title_mode"] = (
                title_mode if title_mode in _ALLOWED_TITLE_MODES else "<custom>"
            )
        row_height = raw_defaults.get("row_height")
        if isinstance(row_height, str) and row_height:
            clean_defaults["row_height"] = (
                row_height if row_height in _ALLOWED_ROW_HEIGHTS else "<custom>"
            )

        acq = raw_defaults.get("acquisition")
        if isinstance(acq, Mapping):
            clean_acq: dict[str, Any] = {}
            for key in sorted(_ACQUISITION_SETTING_ALLOWLIST):
                if key in acq:
                    val = acq.get(key)
                    if val is None or isinstance(val, bool) or _is_number(val):
                        clean_acq[key] = val
            browser = acq.get("browser")
            if isinstance(browser, Mapping):
                clean_browser: dict[str, Any] = {
                    "executable_path_configured": bool(browser.get("executable_path"))
                }
                for b_key in sorted(_BROWSER_SETTING_ALLOWLIST):
                    if b_key not in browser:
                        continue
                    b_val = browser.get(b_key)
                    if b_key == "launch_mode":
                        if isinstance(b_val, str) and b_val:
                            clean_browser[b_key] = (
                                b_val if b_val in _ALLOWED_LAUNCH_MODES else "<custom>"
                            )
                    elif b_val is None or isinstance(b_val, bool):
                        clean_browser[b_key] = b_val
                clean_acq["browser"] = clean_browser
            if clean_acq:
                clean_defaults["acquisition"] = clean_acq

        wf = raw_defaults.get("workflow")
        if isinstance(wf, Mapping):
            clean_wf: dict[str, Any] = {
                "folder_configured": bool(wf.get("folder")),
            }
            if "auto_parse" in wf:
                clean_wf["auto_parse"] = bool(wf.get("auto_parse"))
            tpl = _safe_template_value(wf.get("template"))
            if tpl is not None:
                clean_wf["template"] = tpl
            clean_defaults["workflow"] = clean_wf

        naming = raw_defaults.get("naming")
        if isinstance(naming, Mapping):
            tpl = _safe_template_value(naming.get("template"))
            if tpl is not None:
                clean_defaults["naming"] = {"template": tpl}

        res = raw_defaults.get("research")
        if isinstance(res, Mapping):
            clean_res: dict[str, Any] = {}
            for key in sorted(_RESEARCH_SETTING_ALLOWLIST):
                if key not in res:
                    continue
                r_val = res.get(key)
                if key == "mode":
                    if isinstance(r_val, str) and r_val:
                        clean_res[key] = (
                            r_val if r_val in _ALLOWED_RESEARCH_MODES else "<custom>"
                        )
                elif key == "extraction_strategy":
                    safe_strat = _safe_code_token(r_val)
                    if safe_strat is not None:
                        clean_res[key] = safe_strat
                elif r_val is None or isinstance(r_val, bool) or _is_number(r_val):
                    clean_res[key] = r_val
            if clean_res:
                clean_defaults["research"] = clean_res

        trans = raw_defaults.get("translation")
        if isinstance(trans, Mapping):
            clean_trans: dict[str, Any] = {}
            if "enabled" in trans:
                clean_trans["enabled"] = bool(trans.get("enabled"))
            max_cost = trans.get("max_cost")
            if _is_number(max_cost):
                clean_trans["max_cost"] = max_cost
            if clean_trans:
                clean_defaults["translation"] = clean_trans

        api = raw_defaults.get("api")
        if isinstance(api, Mapping):
            clean_defaults["api"] = {
                "base_url_configured": bool(api.get("base_url")),
                "persist": bool(api.get("persist")),
            }

        projected["defaults"] = clean_defaults

    raw_presets = raw.get("presets")
    if isinstance(raw_presets, Mapping):
        preset_counts: dict[str, int] = {}
        for kind, entries in raw_presets.items():
            safe_kind = _safe_code_token(str(kind))
            if safe_kind is not None and isinstance(entries, Mapping):
                preset_counts[safe_kind] = len(entries)
        projected["preset_counts"] = preset_counts

    sanitized = sanitize_diagnostic_value(projected, max_str_len=512, **path_roots)
    return dict(sanitized) if isinstance(sanitized, dict) else {}


def _project_log_entry_for_bundle(
    parsed: Any,
    *,
    path_roots: Mapping[str, str | Path | None],
    line_number: int | None = None,
    byte_length: int | None = None,
) -> dict[str, Any]:
    """Project a single event log entry strictly to safe structured allowlisted fields."""
    if not isinstance(parsed, Mapping):
        summary: dict[str, Any] = {
            "schema": EVENT_LOG_SCHEMA,
            "status": "corrupted_or_truncated_line",
        }
        if line_number is not None:
            summary["line_number"] = line_number
        if byte_length is not None:
            summary["byte_length"] = byte_length
        return summary

    schema_val = _safe_schema(parsed.get("schema")) or EVENT_LOG_SCHEMA
    projected: dict[str, Any] = {"schema": schema_val}
    recognized_fields = 0

    for ts_key in ("timestamp", "ts"):
        if ts_key in parsed:
            ts_val = _safe_timestamp(parsed.get(ts_key))
            if ts_val is not None:
                projected[ts_key] = ts_val
                recognized_fields += 1

    if "level" in parsed:
        raw_level = parsed.get("level")
        if (
            isinstance(raw_level, str)
            and raw_level.strip().upper() in _ALLOWED_LOG_LEVELS
        ):
            projected["level"] = raw_level.strip().upper()
            recognized_fields += 1

    for code_key in ("event", "kind", "error_code"):
        if code_key in parsed:
            val = parsed.get(code_key)
            if val is None:
                projected[code_key] = None
            else:
                safe_val = _safe_code_token(val)
                if safe_val is not None:
                    projected[code_key] = safe_val
                    recognized_fields += 1

    if "job_id" in parsed:
        val = parsed.get("job_id")
        if val is None:
            projected["job_id"] = None
        else:
            safe_val = _safe_diag_key(val)
            if safe_val is not None:
                projected["job_id"] = safe_val
                recognized_fields += 1

    if "status" in parsed:
        val = parsed.get("status")
        if val is None:
            projected["status"] = None
        else:
            safe_status = _safe_status(val) or _safe_code_token(val)
            if safe_status is not None:
                projected["status"] = safe_status
                recognized_fields += 1

    if "error_type" in parsed:
        val = parsed.get("error_type")
        if val is None:
            projected["error_type"] = None
        else:
            safe_ident = _safe_identifier(val)
            if safe_ident is not None:
                projected["error_type"] = safe_ident
                recognized_fields += 1

    stage_code = _safe_code_token(parsed.get("stage_code"))
    if stage_code is None and isinstance(parsed.get("stage"), str):
        stage_code = _safe_code_token(parsed.get("stage"))
    if stage_code is not None:
        projected["stage_code"] = stage_code
        recognized_fields += 1

    for int_key in ("http_status", "errno", "os_errno", "winerror"):
        if int_key in parsed:
            val = parsed.get(int_key)
            if val is None or _is_int(val):
                projected[int_key] = val
                if val is not None:
                    recognized_fields += 1

    if "duration_ms" in parsed and _is_number(parsed.get("duration_ms")):
        projected["duration_ms"] = parsed.get("duration_ms")
        recognized_fields += 1

    if "truncated" in parsed:
        projected["truncated"] = bool(parsed.get("truncated"))
        recognized_fields += 1

    raw_counts = parsed.get("counts")
    if isinstance(raw_counts, Mapping):
        clean_counts: dict[str, int | bool] = {}
        for c_key, c_val in raw_counts.items():
            safe_ck = _safe_code_token(str(c_key))
            if safe_ck is not None and isinstance(c_val, (int, bool)):
                clean_counts[safe_ck] = c_val
        if clean_counts:
            projected["counts"] = clean_counts
            recognized_fields += 1

    if "root_cause" in parsed and parsed.get("root_cause") is not None:
        projected_rc = _project_error_mapping(
            parsed.get("root_cause"), path_roots=path_roots
        )
        if projected_rc is not None:
            projected["root_cause"] = projected_rc
            recognized_fields += 1

    raw_details = parsed.get("details")
    if isinstance(raw_details, Mapping):
        clean_details: dict[str, Any] = {}
        for d_key in sorted(_LOG_DETAIL_ALLOWLIST):
            if d_key not in raw_details:
                continue
            d_val = raw_details.get(d_key)
            if d_key == "url":
                clean_details["url"] = _safe_origin_url(d_val)
            elif d_key == "raw":
                if isinstance(d_val, str) and _SAFE_BYTES_PLACEHOLDER_RE.fullmatch(
                    d_val
                ):
                    clean_details["raw"] = d_val
                else:
                    clean_details["raw"] = "<redacted>"
            elif d_key == "truncated":
                clean_details["truncated"] = bool(d_val)
            elif d_key in _LOG_DETAIL_NUM_KEYS:
                if d_val is None or _is_number(d_val):
                    clean_details[d_key] = d_val
            elif d_key == "error_type":
                safe_ident = _safe_identifier(d_val)
                if safe_ident is not None:
                    clean_details[d_key] = safe_ident
            elif d_key in _LOG_DETAIL_CODE_KEYS:
                safe_code = _safe_code_token(d_val)
                if safe_code is not None:
                    clean_details[d_key] = safe_code
        if clean_details:
            projected["details"] = clean_details
            recognized_fields += 1

    if recognized_fields == 0:
        fallback: dict[str, Any] = {
            "schema": EVENT_LOG_SCHEMA,
            "event": "unrecognized_log_record",
        }
        if line_number is not None:
            fallback["line_number"] = line_number
        return fallback

    sanitized = sanitize_diagnostic_value(projected, max_str_len=1200, **path_roots)
    return (
        dict(sanitized) if isinstance(sanitized, dict) else {"schema": EVENT_LOG_SCHEMA}
    )


def _read_redacted_settings(
    ws: Path,
    ws_resolved: Path,
    *,
    path_roots: dict[str, str | Path | None],
) -> dict[str, Any] | None:
    settings_path = ws / "settings.json"
    if not settings_path.exists() or is_reparse_point(settings_path):
        return None
    if not settings_path.is_file():
        return None
    if not settings_path.resolve().is_relative_to(ws_resolved):
        return None
    try:
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"error": "unreadable_settings"}
    if isinstance(raw, Mapping):
        raw_defaults = raw.get("defaults")
        if (
            isinstance(raw_defaults, Mapping)
            and not path_roots.get("library")
            and isinstance(raw_defaults.get("library_root"), str)
            and raw_defaults.get("library_root")
        ):
            path_roots["library"] = raw_defaults.get("library_root")
    return _project_settings_for_bundle(raw, path_roots=path_roots)


def _collect_failed_tasks(
    ws: Path,
    ws_resolved: Path,
    *,
    max_failed_tasks: int,
    path_roots: Mapping[str, str | Path | None],
) -> list[dict[str, Any]]:
    if max_failed_tasks <= 0:
        return []
    tasks_dir = ws / "tasks"
    if (
        not tasks_dir.exists()
        or is_reparse_point(tasks_dir)
        or not tasks_dir.is_dir()
        or not tasks_dir.resolve().is_relative_to(ws_resolved)
    ):
        return []

    collected: list[tuple[tuple[str, float], dict[str, Any]]] = []
    for task_file in sorted(tasks_dir.glob("*.json")):
        if is_reparse_point(task_file) or not task_file.is_file():
            continue
        try:
            if not task_file.resolve().is_relative_to(ws_resolved):
                continue
            stat_result = task_file.stat()
            payload = json.loads(task_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("status") not in _FAILED_TASK_STATUSES:
            continue
        sort_ts = str(payload.get("updated_at") or payload.get("created_at") or "")
        projected = project_task_for_diagnostics(payload, **path_roots)
        collected.append(((sort_ts, stat_result.st_mtime), projected))

    collected.sort(key=lambda item: item[0], reverse=True)
    return [entry for _, entry in collected[:max_failed_tasks]]


def _read_redacted_logs(
    ws: Path,
    ws_resolved: Path,
    *,
    max_log_bytes: int,
    path_roots: Mapping[str, str | Path | None],
) -> str | None:
    if max_log_bytes <= 0:
        return None
    logs_dir = ws / "logs"
    if (
        not logs_dir.exists()
        or is_reparse_point(logs_dir)
        or not logs_dir.is_dir()
        or not logs_dir.resolve().is_relative_to(ws_resolved)
    ):
        return None
    log_file = logs_dir / "an-events.jsonl"
    if (
        not log_file.exists()
        or is_reparse_point(log_file)
        or not log_file.is_file()
        or not log_file.resolve().is_relative_to(ws_resolved)
    ):
        return None

    try:
        size = log_file.stat().st_size
        with log_file.open("rb") as handle:
            if size > max_log_bytes:
                handle.seek(size - max_log_bytes)
                raw_bytes = handle.read()
                lines_bytes = raw_bytes.splitlines()[1:]
            else:
                lines_bytes = handle.read().splitlines()
    except OSError:
        return None

    redacted_lines: list[str] = []
    for line_number, raw_line in enumerate(lines_bytes, start=1):
        stripped_bytes = raw_line.strip()
        if not stripped_bytes:
            continue
        text_line = stripped_bytes.decode("utf-8", errors="replace")
        try:
            parsed: Any = json.loads(text_line)
        except ValueError:
            parsed = None
        if isinstance(parsed, Mapping):
            redacted_obj = _project_log_entry_for_bundle(
                parsed,
                path_roots=path_roots,
                line_number=line_number,
                byte_length=len(raw_line),
            )
        else:
            redacted_obj = {
                "schema": EVENT_LOG_SCHEMA,
                "line_number": line_number,
                "status": "corrupted_or_truncated_line",
                "byte_length": len(raw_line),
            }
        redacted_lines.append(
            json.dumps(redacted_obj, ensure_ascii=False, allow_nan=False)
        )
    if not redacted_lines:
        return ""
    return "\n".join(redacted_lines) + "\n"


def export_diagnostic_bundle(
    output_path: str | Path,
    *,
    workspace: str | Path | None = None,
    library: str | Path | None = None,
    library_state_dir: str | Path | None = None,
    paths: Any = None,
    max_failed_tasks: int = 20,
    max_log_bytes: int = 2 * 1024 * 1024,
    find_spec: Callable[[str], Any] | None = None,
    which: Callable[[str], str | None] | None = None,
    fixed_installed: Callable[[], Any] | None = None,
    fixed_portable: Callable[[], Any] | None = None,
) -> Path:
    """Atomically write an allowlist-projected, redacted diagnostic ZIP without secrets or PDFs."""
    out = Path(os.path.abspath(Path(output_path).expanduser()))
    for part in (out, *out.parents):
        if is_reparse_point(part):
            raise ValueError(
                "Diagnostic output path cannot use symbolic links or junctions"
            )
    out.parent.mkdir(parents=True, exist_ok=True)
    for part in (out, *out.parents):
        if is_reparse_point(part):
            raise ValueError(
                "Diagnostic output path cannot use symbolic links or junctions"
            )

    ws = _resolve_workspace(workspace, paths)
    ws_resolved = _safe_workspace_root(ws)
    resolved_library = (
        library if library is not None else getattr(paths, "library", None)
    )
    resolved_state_dir = (
        library_state_dir
        if library_state_dir is not None
        else getattr(paths, "library_state_dir", None)
    )
    path_roots: dict[str, str | Path | None] = {
        "workspace": ws_resolved or ws,
        "library": resolved_library,
        "library_state_dir": resolved_state_dir,
    }

    settings_payload: dict[str, Any] | None = None
    failed_tasks: list[dict[str, Any]] = []
    redacted_logs: str | None = None
    if ws is not None and ws_resolved is not None:
        settings_payload = _read_redacted_settings(
            ws, ws_resolved, path_roots=path_roots
        )
        failed_tasks = _collect_failed_tasks(
            ws,
            ws_resolved,
            max_failed_tasks=max_failed_tasks,
            path_roots=path_roots,
        )
        redacted_logs = _read_redacted_logs(
            ws,
            ws_resolved,
            max_log_bytes=max_log_bytes,
            path_roots=path_roots,
        )

    raw_doctor = collect_doctor_snapshot(
        find_spec=find_spec,
        which=which,
        fixed_installed=fixed_installed,
        fixed_portable=fixed_portable,
    )
    doctor_snapshot = _project_doctor_for_bundle(raw_doctor, path_roots=path_roots)
    manifest: dict[str, Any] = {
        "schema": DIAGNOSTIC_BUNDLE_SCHEMA,
        "app_version": _app_version(),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "platform": doctor_snapshot.get("platform", platform.platform()),
        "python_version": doctor_snapshot.get("python_version", sys.version.split()[0]),
        "failed_task_count": len(failed_tasks),
    }

    temporary = out.with_name(f"{out.name}.{uuid4().hex}.part")
    if is_reparse_point(temporary):
        raise ValueError("Temporary diagnostic file cannot be a symbolic link")
    try:
        with temporary.open("xb") as raw_handle:
            with zipfile.ZipFile(
                raw_handle, mode="w", compression=zipfile.ZIP_DEFLATED
            ) as archive:
                archive.writestr(
                    "manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False)
                    + "\n",
                )
                archive.writestr(
                    "doctor.json",
                    json.dumps(
                        doctor_snapshot, ensure_ascii=False, indent=2, allow_nan=False
                    )
                    + "\n",
                )
                if settings_payload is not None:
                    archive.writestr(
                        "settings.json",
                        json.dumps(
                            settings_payload,
                            ensure_ascii=False,
                            indent=2,
                            allow_nan=False,
                        )
                        + "\n",
                    )
                archive.writestr(
                    "failed-tasks.json",
                    json.dumps(
                        failed_tasks, ensure_ascii=False, indent=2, allow_nan=False
                    )
                    + "\n",
                )
                if redacted_logs is not None:
                    archive.writestr("logs/an-events.jsonl", redacted_logs)
            raw_handle.flush()
            os.fsync(raw_handle.fileno())
        os.replace(temporary, out)
    finally:
        temporary.unlink(missing_ok=True)
    return out
