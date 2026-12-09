"""Pure Python presenter for naming template preview, form-drift check, and atomic rename."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from typing import Any


class RenamePresenter:
    """Prepares conflict-free rename/move previews and executes atomic rename transactions."""

    def __init__(self, ctx):
        self.ctx = ctx

    @staticmethod
    def form_signature(
        ids: list[str],
        template: str,
        *,
        folder: str | None = None,
        move_to_root: bool = False,
        missing_translation: str = "fallback",
        overrides: dict[str, str] | None = None,
    ) -> str:
        payload = {
            "ids": list(ids),
            "template": template,
            "folder": folder or "",
            "move_to_root": bool(move_to_root),
            "missing_translation": missing_translation,
            "overrides": overrides or {},
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def saved_templates(self) -> dict[str, Any]:
        return self.ctx.library.templates()

    def save_template(self, name: str, template: str) -> str:
        clean = (name or "").strip()
        if not clean:
            raise ValueError("请输入命名模板名称。")
        return self.ctx.library.save_template(clean, template)

    def build_preview(
        self,
        ids: list[str],
        template: str,
        *,
        folder: str | None = None,
        move_to_root: bool = False,
        missing_translation: str = "fallback",
        overrides: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not ids:
            raise ValueError("请先选定至少一篇要整理的文献。")
        sig = self.form_signature(
            ids,
            template,
            folder=folder,
            move_to_root=move_to_root,
            missing_translation=missing_translation,
            overrides=overrides,
        )
        preview = self.ctx.library.preview_rename(
            ids,
            template,
            folder=folder or None,
            overrides=deepcopy(overrides or {}),
            missing_translation=missing_translation,
            move_to_root=bool(move_to_root),
        )
        return {"signature": sig, "preview": preview}

    def execute_rename_job(
        self,
        preview_bundle: dict[str, Any],
        *,
        current_signature: str,
    ) -> dict[str, Any]:
        if preview_bundle.get("signature") != current_signature:
            raise ValueError(
                "重命名条件或覆盖表在预览后已更改，请重新点击“生成路径预览”。"
            )
        preview = preview_bundle["preview"]
        if preview.get("conflicts"):
            raise ValueError("预览存在目标路径冲突，请调整模板或单篇覆盖名后再执行。")
        return self.ctx.jobs.submit(
            "rename",
            f"整理并改名（{len(preview.get('rows') or [])} 篇）",
            [{"id": r.get("id")} for r in preview.get("rows") or []],
            lambda _job_ctx: self.ctx.library.execute_rename(preview),
            parameters={
                "root": preview.get("root"),
                "count": len(preview.get("rows") or []),
            },
        )
