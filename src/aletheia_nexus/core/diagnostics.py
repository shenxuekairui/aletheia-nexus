"""Headless system diagnostics and redacted diagnostic bundle export."""

from __future__ import annotations

import importlib.util
import json
import os
import platform
import shutil
import sys
import zipfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from aletheia_nexus.acquire.access.browser_engine.runtime import (
    fixed_installed_browser,
    fixed_portable_browser,
)
from aletheia_nexus.core.logging_utils import is_reparse_point, redact_sensitive

DIAGNOSTIC_BUNDLE_SCHEMA = "aletheia-nexus/diagnostic-bundle/v1"
_FAILED_TASK_STATUSES = frozenset({"FAILED", "PARTIAL", "INTERRUPTED"})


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


def _read_redacted_settings(ws: Path, ws_resolved: Path) -> dict[str, Any] | None:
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
    redacted = redact_sensitive(raw, max_str_len=None)
    return dict(redacted) if isinstance(redacted, dict) else {"value": redacted}


def _collect_failed_tasks(
    ws: Path,
    ws_resolved: Path,
    *,
    max_failed_tasks: int,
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
        redacted = redact_sensitive(payload, max_str_len=4096)
        if isinstance(redacted, dict):
            collected.append(((sort_ts, stat_result.st_mtime), redacted))

    collected.sort(key=lambda item: item[0], reverse=True)
    return [entry for _, entry in collected[:max_failed_tasks]]


def _read_redacted_logs(
    ws: Path,
    ws_resolved: Path,
    *,
    max_log_bytes: int,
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
            redacted_obj = redact_sensitive(parsed)
        except ValueError:
            redacted_obj = {"raw": redact_sensitive(text_line)}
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
    library_state_dir: str | Path | None = None,
    paths: Any = None,
    max_failed_tasks: int = 20,
    max_log_bytes: int = 2 * 1024 * 1024,
    find_spec: Callable[[str], Any] | None = None,
    which: Callable[[str], str | None] | None = None,
    fixed_installed: Callable[[], Any] | None = None,
    fixed_portable: Callable[[], Any] | None = None,
) -> Path:
    """Atomically write a redacted diagnostic ZIP archive without secrets or PDFs."""
    del library_state_dir  # Reserved parameter; never bundles library PDFs or sidecars.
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

    doctor_snapshot = collect_doctor_snapshot(
        find_spec=find_spec,
        which=which,
        fixed_installed=fixed_installed,
        fixed_portable=fixed_portable,
    )
    manifest: dict[str, Any] = {
        "schema": DIAGNOSTIC_BUNDLE_SCHEMA,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "platform": doctor_snapshot.get("platform", platform.platform()),
        "python_version": doctor_snapshot.get(
            "python_version", sys.version.split()[0]
        ),
    }

    ws = _resolve_workspace(workspace, paths)
    ws_resolved = _safe_workspace_root(ws)
    settings_payload: dict[str, Any] | None = None
    failed_tasks: list[dict[str, Any]] = []
    redacted_logs: str | None = None
    if ws is not None and ws_resolved is not None:
        settings_payload = _read_redacted_settings(ws, ws_resolved)
        failed_tasks = _collect_failed_tasks(
            ws, ws_resolved, max_failed_tasks=max_failed_tasks
        )
        redacted_logs = _read_redacted_logs(
            ws, ws_resolved, max_log_bytes=max_log_bytes
        )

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
