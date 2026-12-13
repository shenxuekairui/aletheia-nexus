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
from uuid import uuid4

from aletheia_nexus.acquire.access.browser_engine.runtime import (
    fixed_installed_browser,
    fixed_portable_browser,
)
from aletheia_nexus.core.logging_utils import (
    EVENT_LOG_SCHEMA,
    is_reparse_point,
    redact_sensitive,
    sanitize_diagnostic_value,
)
from aletheia_nexus.core.urls import redact_url_for_record

DIAGNOSTIC_BUNDLE_SCHEMA = "aletheia-nexus/diagnostic-bundle/v1"
_FAILED_TASK_STATUSES = frozenset({"FAILED", "PARTIAL", "INTERRUPTED"})
_SAFE_TEMPLATE_RE = re.compile(r"^[{}A-Za-z0-9_.-]{1,120}$")
_TASK_DIAGNOSTIC_KEYS = (
    "original_batch_key",
    "effective_batch_key",
    "paper_key",
    "request_key",
    "batch_key",
    "key_hint",
)
_TASK_PARAMETER_ALLOWLIST = frozenset(
    {
        "mode",
        "extraction_strategy",
        "include_si",
        "include_peer_review",
        "public_only",
        "browser_enabled",
        "max_calls",
        "max_supplement_rounds",
        "context_pages",
        "si_max_files",
        "si_max_bytes",
        "task_digest",
        "task_id",
        "scope_epoch",
        "scope_digest",
        "allow_fake_ip",
        "headless",
        "max_cost",
    }
)
_ERROR_ALLOWLIST = frozenset(
    {
        "type",
        "code",
        "cause_type",
        "http_status",
        "errno",
        "winerror",
        "request_url",
        "response_url",
        "message",
        "truncated",
    }
)
_LOG_DETAIL_ALLOWLIST = frozenset(
    {
        "kind",
        "phase",
        "step",
        "status",
        "elapsed_seconds",
        "duration_seconds",
        "count",
        "index",
        "total",
        "http_status",
        "errno",
        "winerror",
        "error_code",
        "error_type",
        "truncated",
        "original_bytes",
        "max_bytes",
        "url",
        "raw",
    }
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
    if not has_playwright or not has_chromium:
        recommendations.append(
            'Install optional browser support: python -m pip install "aletheia-nexus[browser]" && python -m playwright install chromium'
        )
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


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (bool, int, float, str))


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
    if raw_error is None:
        return None
    if isinstance(raw_error, str):
        return {
            "message": sanitize_diagnostic_value(
                raw_error, max_str_len=1200, **path_roots
            )
        }
    if not isinstance(raw_error, Mapping):
        return {
            "message": sanitize_diagnostic_value(
                str(raw_error), max_str_len=1200, **path_roots
            )
        }
    projected: dict[str, Any] = {}
    for key in _ERROR_ALLOWLIST:
        if key not in raw_error:
            continue
        val = raw_error.get(key)
        if key in {"http_status", "errno", "winerror"}:
            if val is None or (isinstance(val, int) and not isinstance(val, bool)):
                projected[key] = val
        elif key == "truncated":
            projected[key] = bool(val)
        elif key in {"request_url", "response_url"}:
            if isinstance(val, str) and val:
                redacted_url = redact_url_for_record(val)
                projected[key] = (
                    sanitize_diagnostic_value(
                        redacted_url, max_str_len=1200, **path_roots
                    )
                    if redacted_url is not None
                    else None
                )
            else:
                projected[key] = None
        elif key == "message":
            if val is not None:
                projected[key] = sanitize_diagnostic_value(
                    str(val), max_str_len=1200, **path_roots
                )
        elif val is None or isinstance(val, str):
            projected[key] = (
                sanitize_diagnostic_value(val, max_str_len=120, **path_roots)
                if isinstance(val, str)
                else None
            )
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
    for scalar_key in (
        "schema",
        "id",
        "kind",
        "status",
        "created_at",
        "updated_at",
        "finished_at",
        "interrupted_at",
        "resume_of",
        "waiting_reason",
        "error_code",
        "error_type",
    ):
        if scalar_key in payload:
            val = payload.get(scalar_key)
            if val is None or isinstance(val, str):
                projected[scalar_key] = val

    for int_key in ("total", "current_index", "http_status", "errno", "winerror"):
        if int_key in payload:
            val = payload.get(int_key)
            if val is None or (isinstance(val, int) and not isinstance(val, bool)):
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
    elif isinstance(payload.get("item_count"), int) and not isinstance(
        payload.get("item_count"), bool
    ):
        projected["item_count"] = payload["item_count"]

    records = payload.get("records")
    if isinstance(records, list):
        projected["record_count"] = len(records)
        status_counts: dict[str, int] = {}
        for rec in records:
            if isinstance(rec, Mapping):
                st = rec.get("status")
                if isinstance(st, str) and st:
                    status_counts[st] = status_counts.get(st, 0) + 1
        if status_counts:
            projected["record_status_counts"] = status_counts

    events = payload.get("events")
    if isinstance(events, list):
        projected["event_count"] = len(events)
        projected_events: list[dict[str, Any]] = []
        for ev in events:
            if isinstance(ev, Mapping):
                clean_ev: dict[str, Any] = {}
                for ev_key in ("at", "status", "action"):
                    if ev_key in ev and (
                        ev.get(ev_key) is None or isinstance(ev.get(ev_key), str)
                    ):
                        clean_ev[ev_key] = ev.get(ev_key)
                if clean_ev:
                    projected_events.append(clean_ev)
        projected["events"] = projected_events

    for diag_key in _TASK_DIAGNOSTIC_KEYS:
        if diag_key in payload:
            val = payload.get(diag_key)
            if val is None or isinstance(val, str):
                projected[diag_key] = val

    raw_params = payload.get("parameters")
    if isinstance(raw_params, Mapping):
        clean_params: dict[str, Any] = {}
        for p_key in sorted(_TASK_PARAMETER_ALLOWLIST):
            if p_key in raw_params and _is_scalar(raw_params.get(p_key)):
                clean_params[p_key] = raw_params.get(p_key)
        if clean_params:
            projected["parameters"] = clean_params

    projected_error = _project_error_mapping(
        payload.get("error"), path_roots=path_roots
    )
    if projected_error is not None:
        projected["error"] = projected_error

    raw_result = payload.get("result")
    if isinstance(raw_result, Mapping):
        result_summary: dict[str, Any] = {}
        if isinstance(raw_result.get("status"), str):
            result_summary["status"] = raw_result["status"]
        if isinstance(raw_result.get("items"), list):
            result_summary["item_count"] = len(raw_result["items"])
        if isinstance(raw_result.get("si_count"), int) and not isinstance(
            raw_result.get("si_count"), bool
        ):
            result_summary["si_count"] = raw_result["si_count"]
        res_err = raw_result.get("error_code") or raw_result.get("error")
        if isinstance(res_err, str) and res_err:
            result_summary["error_code"] = sanitize_diagnostic_value(
                res_err, max_str_len=120, **path_roots
            )
        if result_summary:
            projected["result_summary"] = result_summary

    if (
        payload.get("interaction_resolution") is not None
        or payload.get("interaction_error_type") is not None
    ):
        projected["interaction_summary"] = {
            "resolution": payload.get("interaction_resolution"),
            "error_type": payload.get("interaction_error_type"),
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
    return raw if _SAFE_TEMPLATE_RE.fullmatch(raw) else "<CUSTOM>"


def _project_settings_for_bundle(
    raw: Any,
    *,
    path_roots: Mapping[str, str | Path | None],
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {"error": "invalid_settings_shape"}
    projected: dict[str, Any] = {}
    if isinstance(raw.get("schema"), str):
        projected["schema"] = sanitize_diagnostic_value(
            raw["schema"], max_str_len=120, **path_roots
        )

    raw_defaults = raw.get("defaults")
    if isinstance(raw_defaults, Mapping):
        clean_defaults: dict[str, Any] = {
            "library_root_configured": bool(raw_defaults.get("library_root"))
        }
        for ui_key in ("title_mode", "row_height"):
            val = raw_defaults.get(ui_key)
            if isinstance(val, str) and val:
                clean_defaults[ui_key] = sanitize_diagnostic_value(
                    val, max_str_len=64, **path_roots
                )

        acq = raw_defaults.get("acquisition")
        if isinstance(acq, Mapping):
            clean_acq: dict[str, Any] = {}
            for key in sorted(_ACQUISITION_SETTING_ALLOWLIST):
                if key in acq and _is_scalar(acq.get(key)):
                    clean_acq[key] = acq.get(key)
            browser = acq.get("browser")
            if isinstance(browser, Mapping):
                clean_browser: dict[str, Any] = {
                    "executable_path_configured": bool(browser.get("executable_path"))
                }
                for b_key in sorted(_BROWSER_SETTING_ALLOWLIST):
                    if b_key in browser and _is_scalar(browser.get(b_key)):
                        clean_browser[b_key] = browser.get(b_key)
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
            clean_res = {
                key: res.get(key)
                for key in sorted(_RESEARCH_SETTING_ALLOWLIST)
                if key in res and _is_scalar(res.get(key))
            }
            if clean_res:
                clean_defaults["research"] = clean_res

        trans = raw_defaults.get("translation")
        if isinstance(trans, Mapping):
            clean_trans: dict[str, Any] = {}
            if "enabled" in trans:
                clean_trans["enabled"] = bool(trans.get("enabled"))
            max_cost = trans.get("max_cost")
            if isinstance(max_cost, (int, float)) and not isinstance(max_cost, bool):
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
        projected["preset_counts"] = {
            str(kind): len(entries)
            for kind, entries in raw_presets.items()
            if isinstance(entries, Mapping)
        }

    sanitized = sanitize_diagnostic_value(projected, max_str_len=512, **path_roots)
    return dict(sanitized) if isinstance(sanitized, dict) else {}


def _project_log_entry_for_bundle(
    parsed: Any,
    *,
    path_roots: Mapping[str, str | Path | None],
) -> dict[str, Any]:
    if not isinstance(parsed, Mapping):
        return {
            "schema": EVENT_LOG_SCHEMA,
            "event": "unparsed_log_line",
            "raw": sanitize_diagnostic_value(
                str(parsed), max_str_len=1200, **path_roots
            ),
        }
    projected: dict[str, Any] = {
        "schema": (
            str(parsed.get("schema"))
            if isinstance(parsed.get("schema"), str)
            else EVENT_LOG_SCHEMA
        )
    }
    for key in ("timestamp", "level", "event", "job_id", "stage", "error_code"):
        if key in parsed:
            val = parsed.get(key)
            if val is None or isinstance(val, str):
                projected[key] = val
    if "truncated" in parsed:
        projected["truncated"] = bool(parsed.get("truncated"))

    if "root_cause" in parsed and parsed.get("root_cause") is not None:
        projected["root_cause"] = _project_error_mapping(
            parsed.get("root_cause"), path_roots=path_roots
        )

    raw_details = parsed.get("details")
    if isinstance(raw_details, Mapping):
        clean_details: dict[str, Any] = {}
        for d_key in sorted(_LOG_DETAIL_ALLOWLIST):
            if d_key not in raw_details:
                continue
            d_val = raw_details.get(d_key)
            if d_key == "url":
                if isinstance(d_val, str) and d_val:
                    redacted_url = redact_url_for_record(d_val)
                    clean_details["url"] = (
                        sanitize_diagnostic_value(
                            redacted_url, max_str_len=1200, **path_roots
                        )
                        if redacted_url is not None
                        else None
                    )
                else:
                    clean_details["url"] = None
            elif d_key == "raw":
                if isinstance(d_val, str) and d_val.startswith("<bytes len="):
                    clean_details["raw"] = d_val
                else:
                    clean_details["raw"] = "<redacted>"
            elif _is_scalar(d_val):
                clean_details[d_key] = d_val
        projected["details"] = clean_details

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
    for raw_line in lines_bytes:
        text_line = raw_line.decode("utf-8", errors="replace").strip()
        if not text_line:
            continue
        try:
            parsed = json.loads(text_line)
            redacted_obj = _project_log_entry_for_bundle(parsed, path_roots=path_roots)
        except ValueError:
            redacted_obj = _project_log_entry_for_bundle(
                text_line, path_roots=path_roots
            )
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
