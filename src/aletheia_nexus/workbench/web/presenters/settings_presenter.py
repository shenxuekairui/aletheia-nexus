"""Pure Python presenter for /settings: API credentials, storage migration, defaults, and density."""

from __future__ import annotations

import json
import shutil
import zipfile
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from aletheia_nexus.core.diagnostics import export_diagnostic_bundle
from aletheia_nexus.core.release_check import check_latest_release
from aletheia_nexus.workbench.defaults import (
    browser_readiness,
    validate_custom_browser_executable,
)
from aletheia_nexus.workbench.file_delivery import FileRegistry
from aletheia_nexus.workbench.web.drafts import strip_sensitive_draft_fields
from aletheia_nexus.workbench.web.tokens import ROW_HEIGHT_LABELS


class SettingsPresenter:
    """Coordinates settings persistence, API lock status, storage migration, and readiness."""

    def __init__(self, ctx, files: FileRegistry | None = None):
        self.ctx = ctx
        self.files = files if files is not None else getattr(ctx, "files", None)

    def can_change_api(self) -> bool:
        fn = getattr(self.ctx, "can_change_api_configuration", None)
        return bool(fn()) if callable(fn) else True

    def api_status(self) -> dict[str, Any]:
        status = dict(self.ctx.api_settings.status())
        status["locked"] = not self.can_change_api()
        return status

    def save_api(
        self, *, base_url: str, api_key: str = "", persist: bool = False
    ) -> dict[str, Any]:
        if not self.can_change_api():
            raise ValueError(
                "当前存在运行中任务或存储切换尚未完成，已锁定 API 配置修改。"
            )
        return self.ctx.api_settings.save(
            base_url=base_url,
            api_key=api_key,
            persist=bool(persist),
        )

    def check_api_connection(
        self, *, base_url: str | None = None, api_key: str = ""
    ) -> dict[str, Any]:
        return self.ctx.api_settings.check_connection(
            base_url=base_url, api_key=api_key
        )

    def storage_status(self) -> dict[str, Any]:
        storage = self.ctx.storage
        paths = storage.paths.strings()
        return {
            "busy": bool(storage.busy),
            "restart_required": bool(storage.restart_required),
            "paths": paths,
        }

    def change_storage(
        self, kind: str, destination: str, *, migrate: bool = True
    ) -> dict[str, Any]:
        return self.ctx.storage.change(kind, destination, migrate=bool(migrate))

    def ui_preferences(self) -> dict[str, Any]:
        return {
            "title_mode": str(
                self.ctx.settings.get("title_mode", "bilingual") or "bilingual"
            ),
            "row_height": str(
                self.ctx.settings.get("row_height", "standard") or "standard"
            ),
            "row_height_options": dict(ROW_HEIGHT_LABELS),
        }

    def save_ui_preferences(self, *, title_mode: str, row_height: str) -> None:
        if title_mode not in {"bilingual", "zh", "original", "custom"}:
            raise ValueError("不支持的标题显示模式。")
        if row_height not in ROW_HEIGHT_LABELS:
            raise ValueError("不支持的行高密度选项。")
        self.ctx.settings.set("title_mode", title_mode)
        self.ctx.settings.set("row_height", row_height)

    def save_defaults_section(self, section: str, payload: dict[str, Any]) -> None:
        clean = strip_sensitive_draft_fields(deepcopy(payload))
        if section == "acquisition" and isinstance(clean, dict):
            browser = clean.get("browser")
            if isinstance(browser, dict) and "executable_path" in browser:
                raw_exe = browser.get("executable_path")
                if raw_exe is None or (
                    isinstance(raw_exe, str) and not raw_exe.strip()
                ):
                    browser["executable_path"] = None
                else:
                    if not isinstance(raw_exe, str):
                        raise ValueError("自定义浏览器程序路径必须为文本。")
                    browser["executable_path"] = validate_custom_browser_executable(
                        raw_exe
                    )
        self.ctx.settings.set(section, clean)

    def defaults_sections(self) -> dict[str, Any]:
        return {
            section: self.ctx.settings.get(section) or {}
            for section in (
                "acquisition",
                "workflow",
                "naming",
                "research",
                "translation",
            )
        }

    def environment_diagnostics(self) -> dict[str, Any]:
        acq = self.ctx.settings.get("acquisition") or {}
        br = browser_readiness(acq)
        api = self.api_status()
        return {
            "pdftoppm": bool(shutil.which("pdftoppm")),
            "tesseract": bool(shutil.which("tesseract")),
            "browser": br,
            "api": api,
        }

    def export_diagnostics(
        self, *, files: FileRegistry | None = None
    ) -> dict[str, Any]:
        """Export a redacted diagnostic ZIP into <workspace>/exports and register it."""
        ws_root = Path(self.ctx.workspace).resolve()
        exports_dir = ws_root / "exports"
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        output_path = exports_dir / f"an-diagnostics-{ts}.zip"
        if output_path.exists():
            output_path = exports_dir / f"an-diagnostics-{ts}-{uuid4().hex[:6]}.zip"

        storage_paths = getattr(getattr(self.ctx, "storage", None), "paths", None)
        lib_obj = getattr(self.ctx, "library", None)
        lib_root = getattr(storage_paths, "library", None) or getattr(
            lib_obj, "root", None
        )
        lib_state = getattr(storage_paths, "library_state_dir", None) or getattr(
            lib_obj, "state_dir", None
        )
        bundle_path = export_diagnostic_bundle(
            output_path,
            workspace=ws_root,
            library=lib_root,
            library_state_dir=lib_state,
            paths=storage_paths,
        )
        with zipfile.ZipFile(bundle_path, mode="r") as archive:
            entries = list(archive.namelist())
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))

        registry = files or self.files or getattr(self.ctx, "files", None)
        if registry is None:
            registry = FileRegistry([self.ctx.library.root, self.ctx.workspace])
        url = registry.register(bundle_path)
        return {
            "path": str(bundle_path),
            "filename": bundle_path.name,
            "url": url,
            "download_url": f"{url}?download=true",
            "size_bytes": bundle_path.stat().st_size,
            "manifest": manifest,
            "entries": entries,
            "redacted_items": [
                "API 密钥、授权令牌（Bearer / Authorization）与环境变量密钥",
                "浏览器 Cookies、会话认证文件与临时授权凭据",
                "签名 URL 参数与本地绝对路径（用户目录/工作区/文献库路径均已脱敏）",
                "研究目标、检索词、规则、笔记、文献标题、表格原值、引文与模型原始输出",
                "文献库 PDF/SI 原文、附件文件名与附件字节（诊断包永不包含文献原件）",
            ],
        }

    def check_for_updates(self, *, transport: Any = None) -> dict[str, Any]:
        """Explicitly check GitHub Releases for a newer stable version (fail-safe)."""
        return check_latest_release(transport=transport)
