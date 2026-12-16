"""Partial-failure & SI-only acquisition recovery preview/submit modal."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from aletheia_nexus.workbench.defaults import browser_profile_choices
from aletheia_nexus.workbench.task_view import sanitize_ordinary_text
from aletheia_nexus.workbench.web.status_registry import status_spec

from .action_guard import action_guard
from .status_chip import status_chip

CATEGORY_LABELS = {
    "COMPLETE": ("已完整核验（不可重选）", "source"),
    "SI_INCOMPLETE": ("仅缺 SI（保留已验证正文与文件名）", "supplement"),
    "MAIN_FAILED": ("正文未成功（待重试）", "danger"),
    "NOT_STARTED": ("尚未执行", "neutral"),
    "NEEDS_REVIEW": ("需人工核对", "warn"),
}

STANDALONE_CATEGORY_LABELS = {
    "COMPLETE": ("已完整核验（不可重选）", "source"),
    "SI_INCOMPLETE": ("独立 SI 待恢复 / 补齐", "supplement"),
    "NEEDS_REVIEW": ("需人工核对（未动原件）", "warn"),
}

SCOPE_LABELS = {
    "si_only": "仅补取缺失 SI",
    "main_failed": "仅重试正文失败",
    "all": "全部可重试项",
    "selected_subset": "自定义所选子集",
    "inventory_repair": "仅重建本地 SI 清单",
    "needs_review": "存在需重新核对项（已禁止自动重下正文）",
    "none": "无可重试项",
}


def format_resolved_item_diagnostics(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract sanitized per-item file/receipt diagnostics for recovery preview rows."""
    raw_items = row.get("resolved_items")
    if not isinstance(raw_items, list) or not raw_items:
        binding = row.get("main_binding")
        if isinstance(binding, dict):
            snap = binding.get("si_evidence_snapshot")
            if isinstance(snap, dict) and isinstance(snap.get("items"), list):
                raw_items = snap["items"]
    if not isinstance(raw_items, list):
        return []

    diagnostics: list[dict[str, Any]] = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        raw_path = (
            it.get("resolved_path")
            or it.get("historical_path")
            or it.get("path")
            or it.get("source_record")
            or ""
        )
        fname = Path(str(raw_path)).name if raw_path else "未命名附件"
        role = str(it.get("role") or "SUPPLEMENT")
        receipt_issue = it.get("receipt_issue")
        file_issue = it.get("file_issue")
        sr = it.get("source_record")
        if isinstance(receipt_issue, str) and receipt_issue:
            receipt_label = status_spec("supplement", receipt_issue).label
        elif sr:
            receipt_label = "回执正常"
        else:
            receipt_label = "缺少回执"

        if isinstance(file_issue, str) and file_issue:
            file_label = status_spec("supplement", file_issue).label
        elif it.get("valid") is True:
            file_label = "文件已核验"
        else:
            file_label = "待人工核对"

        conflict_reason = sanitize_ordinary_text(
            it.get("conflict_reason") or it.get("reason") or "",
            fallback_code=(
                str(file_issue)
                if isinstance(file_issue, str) and file_issue
                else (
                    str(receipt_issue)
                    if isinstance(receipt_issue, str) and receipt_issue
                    else None
                )
            ),
            allow_empty=True,
        )
        diagnostics.append(
            {
                "filename": fname,
                "role": role,
                "valid": bool(it.get("valid")),
                "file_issue": str(file_issue) if file_issue else None,
                "receipt_issue": str(receipt_issue) if receipt_issue else None,
                "file_label": file_label,
                "receipt_label": receipt_label,
                "conflict_reason": conflict_reason,
            }
        )
    return diagnostics


def resolve_standalone_browser_choices(
    presenter,
    parameters: dict[str, Any] | None,
    preview_opts: dict[str, Any] | None,
    selected_profile: str | None = None,
) -> dict[str, Any]:
    """Resolve browser profile choices honoring configured workspace profile_root."""
    default_browser_cfg: dict[str, Any] = {}
    if hasattr(presenter, "default_parameters"):
        try:
            dp = presenter.default_parameters()
            if isinstance(dp, dict) and isinstance(dp.get("browser"), dict):
                default_browser_cfg = dict(dp["browser"])
        except Exception:
            default_browser_cfg = {}
    param_browser_cfg = (
        dict(parameters["browser"])
        if isinstance(parameters, dict) and isinstance(parameters.get("browser"), dict)
        else {}
    )
    opts_map = preview_opts if isinstance(preview_opts, dict) else {}
    opts_browser_cfg = (
        dict(opts_map["browser"]) if isinstance(opts_map.get("browser"), dict) else {}
    )
    effective_profile_root = (
        opts_map.get("profile_root")
        or opts_browser_cfg.get("profile_root")
        or param_browser_cfg.get("profile_root")
        or default_browser_cfg.get("profile_root")
    )
    cfg: dict[str, Any] = {}
    eff_name = (
        selected_profile
        or opts_browser_cfg.get("profile_name")
        or param_browser_cfg.get("profile_name")
        or default_browser_cfg.get("profile_name")
    )
    if isinstance(eff_name, str) and eff_name.strip():
        cfg["profile_name"] = eff_name.strip()
    if effective_profile_root is not None:
        cfg["profile_root"] = effective_profile_root
    return browser_profile_choices(cfg or None)


def _coverage_only(row: dict) -> bool:
    return (
        row.get("category") == "SI_INCOMPLETE"
        and row.get("si_task_status") == "COMPLETED"
        and row.get("evidence_issue") == "DISCOVERY_INCOMPLETE"
        and not row.get("file_limit_count")
        and not row.get("conflict_count")
        and not row.get("needs_manual_review")
    )


def _can_repair_inventory(row: dict) -> bool:
    return bool(
        row.get("can_retry")
        and not _coverage_only(row)
        and (
            row.get("local_repair_only")
            or row.get("inventory_rebuilt_needed")
            or int(row.get("verified_local_count") or 0) > 0
        )
    )


def open_recovery_dialog(
    presenter,
    job_id: str,
    *,
    parameters: dict[str, Any],
    workflow: dict[str, Any],
    on_submitted: Callable[[dict[str, Any]], Any] | None = None,
) -> None:
    """Open live disk-verified retry scope dialog via acquisition_recovery."""
    from nicegui import ui

    preview = presenter.retry_preview(job_id)
    dlg_state: dict[str, Any] = {
        "preview": preview,
        "rows": list(preview.get("rows") or []),
        "is_standalone_si": preview.get("recovery_mode") == "standalone_si",
        "has_needs_review": any(
            r.get("category") == "NEEDS_REVIEW" for r in (preview.get("rows") or [])
        ),
    }
    selected: set[str] = {
        r["id"]
        for r in dlg_state["rows"]
        if r.get("selected") and r.get("can_retry") and not _coverage_only(r)
    }
    source_job_id = str(preview.get("source_job_id") or job_id)
    lineage_root_id = str(preview.get("lineage_root_id") or source_job_id)
    checkpoint_source = preview.get("checkpoint") or preview.get("checkpoint_source")

    preview_opts = (
        preview.get("options") if isinstance(preview.get("options"), dict) else {}
    )
    init_max_files = int(
        preview_opts.get("max_files") or preview_opts.get("max_si_files") or 20
    )
    init_max_bytes = int(
        preview_opts.get("max_bytes")
        or preview_opts.get("si_max_bytes")
        or (100 * 1024 * 1024)
    )
    init_max_mib = max(1, min(2048, round(init_max_bytes / (1024 * 1024))))
    init_local_repair = bool(
        dlg_state["is_standalone_si"]
        and selected
        and all(
            r.get("local_repair_only") for r in dlg_state["rows"] if r["id"] in selected
        )
    )
    init_profile = preview_opts.get("browser_profile") or preview_opts.get(
        "browser_session"
    )
    public_only = bool(
        parameters.get("public_only", preview_opts.get("public_only", False))
    )
    browser_allowed = not public_only and bool(
        parameters.get("browser_enabled", preview_opts.get("browser_enabled", False))
    )
    si_state: dict[str, Any] = {
        "max_files": init_max_files,
        "max_size_mib": init_max_mib,
        "include_peer_review": bool(preview_opts.get("include_peer_review", False)),
        "interaction_timeout": float(preview_opts.get("interaction_timeout") or 0),
        "auto_resume_interaction": bool(
            preview_opts.get("auto_resume_interaction", False)
        ),
        "browser_enabled": browser_allowed
        and bool(preview_opts.get("browser_enabled", False)),
        "browser_profile": str(init_profile).strip()
        if isinstance(init_profile, str) and init_profile.strip()
        else None,
        "timeout": float(preview_opts.get("timeout") or 30.0),
        "allow_fake_ip": bool(preview_opts.get("allow_fake_ip", False)),
        "local_repair_only": init_local_repair,
        "force_recheck_si": False,
        "_syncing_cb": False,
    }
    local_repair_cb: Any = None
    force_recheck_cb: Any = None
    can_offer_local_repair = any(_can_repair_inventory(r) for r in dlg_state["rows"])
    can_offer_force_recheck = not dlg_state["has_needs_review"] and any(
        r.get("category") == "COMPLETE" for r in dlg_state["rows"]
    )

    def _infer_scope(chosen_ids: set[str]) -> str:
        cur_rows = dlg_state["rows"]
        chosen_rows = [r for r in cur_rows if r["id"] in chosen_ids]
        retryable_rows = [r for r in cur_rows if r.get("can_retry")]
        if not chosen_rows:
            if dlg_state["has_needs_review"]:
                return "needs_review"
            if not retryable_rows:
                return "none"
            return "selected_subset"
        if dlg_state["is_standalone_si"]:
            if si_state["local_repair_only"]:
                return "inventory_repair"
            if retryable_rows and len(chosen_rows) == len(retryable_rows):
                return "all"
            return "selected_subset"
        if all(
            r.get("category") == "SI_INCOMPLETE"
            or (
                r.get("category") == "COMPLETE"
                and bool(r.get("can_retry"))
                and r.get("main_verified") is True
            )
            for r in chosen_rows
        ):
            return "si_only"
        if all(
            r.get("category") in {"MAIN_FAILED", "NOT_STARTED"} for r in chosen_rows
        ):
            return "main_failed"
        if retryable_rows and len(chosen_rows) == len(retryable_rows):
            return "all"
        return "selected_subset"

    scope_state = {"mode": _infer_scope(selected)}

    def _needs_si_override() -> bool:
        if dlg_state["is_standalone_si"]:
            return False
        if bool(parameters.get("include_si", True)):
            return False
        if scope_state["mode"] == "si_only":
            return True
        return any(
            r.get("category") == "SI_INCOMPLETE"
            or (
                r.get("category") == "COMPLETE"
                and bool(r.get("can_retry"))
                and bool(si_state.get("force_recheck_si"))
            )
            for r in dlg_state["rows"]
            if r["id"] in selected
        )

    is_standalone_si = dlg_state["is_standalone_si"]

    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[840px] max-w-[96vw] p-5 gap-3"),
    ):
        ui.label(
            "独立 SI 恢复与清单重建预览"
            if is_standalone_si
            else "部分失败重试 / 仅补取 SI 预览"
        ).classes("text-lg font-bold")
        ui.label(
            "独立 SI 恢复模式（DOI_ONLY）：正文全程保持未请求（NOT_REQUESTED），不会自动转成正文获取；将按当前磁盘实盘核验并复用已验证独立 SI 附件。"
            if is_standalone_si
            else "已按当前磁盘字节重新核验：已完整论文自动排除；仅缺 SI 条目将复用正文并保留原物理文件名；本次重试已强制清除自动翻译付费授权。"
        ).classes("an-info-banner w-full text-xs")

        with ui.element("div").classes(
            "an-inset-panel w-full flex flex-col gap-1 text-xs"
        ):
            ui.label(
                f"原任务 ID：{source_job_id} · 谱系根任务：{lineage_root_id}"
            ).classes("font-medium break-all")
            if is_standalone_si:
                ui.label(
                    "恢复模式：独立 SI 池（DOI_ONLY） · 正文状态：未请求（NOT_REQUESTED）"
                ).classes("an-muted break-all")
            else:
                ui.label(
                    f"检查点来源：{checkpoint_source or '无（将创建独立空检查点）'}"
                ).classes("an-muted break-all")
            scope_label = ui.label("").classes("text-xs font-semibold")

        banner_box = ui.column().classes("w-full gap-1")
        refresh_btn = None

        def update_scope_label() -> None:
            cur_rows = dlg_state["rows"]
            cur_has_needs_review = dlg_state["has_needs_review"]
            mode = scope_state["mode"]
            unit = "条" if is_standalone_si else "篇"
            scope_txt = (
                "存在需人工核对的独立 SI 项（已保留原件，未动正文）"
                if is_standalone_si and mode == "needs_review"
                else SCOPE_LABELS.get(mode, mode)
            )
            scope_label.set_text(
                f"当前恢复范围：{scope_txt}（已选 {len(selected)} / {len(cur_rows)} {unit}）"
            )
            if refresh_btn is not None:
                refresh_btn.set_visibility(cur_has_needs_review)
            banner_box.clear()
            with banner_box:
                if _needs_si_override():
                    ui.label(
                        "提示：获取页当前已关闭“同步获取补充材料 (SI)”。提交包含仅缺 SI 条目的恢复任务时，将为本次恢复任务强制启用 SI 获取（不会更改获取页默认开关）。"
                    ).classes("an-warn-banner w-full text-xs")
                if not selected:
                    if cur_has_needs_review:
                        if is_standalone_si:
                            ui.label(
                                "存在需要人工核对的独立 SI 条目，已禁止覆盖既有文件；正文未请求。请先核对磁盘回执或提交记录后再重新打开预览。"
                            ).classes("an-warn-banner w-full text-xs")
                        else:
                            guidance = "已禁止自动重下正文。请先恢复原文件，再点击“重新核对磁盘证据”。"
                            if refresh_btn is not None:
                                guidance += "如需重新下载，请点击“强制重新获取正文（忽略缓存）”。"
                            ui.label(guidance).classes("an-warn-banner w-full text-xs")
                    elif mode == "none":
                        if cur_rows and all(
                            r.get("category") == "COMPLETE" for r in cur_rows
                        ):
                            ui.label("所有条目已核验，无需提交恢复任务。").classes(
                                "an-muted w-full text-xs"
                            )
                    elif any(_coverage_only(r) for r in cur_rows) and all(
                        _coverage_only(r) or r.get("category") == "COMPLETE"
                        for r in cur_rows
                    ):
                        ui.label(
                            "所选附件已核验，无需补取。如需继续检查来源，可手动勾选论文。"
                        ).classes("an-muted w-full text-xs")
                    else:
                        ui.label(
                            "当前未选择任何可重试条目；请至少勾选一条后再提交恢复任务。"
                        ).classes("an-warn-banner w-full text-xs")
            submit_btn.set_enabled(bool(selected))

        warnings_col = ui.column().classes("w-full gap-1")

        def render_warnings() -> None:
            warnings_col.clear()
            with warnings_col:
                for warn in dlg_state["preview"].get("warnings") or []:
                    ui.label(str(warn)).classes("an-warn-banner w-full text-xs")

        render_warnings()

        list_col = ui.column().classes("w-full gap-1 max-h-80 overflow-y-auto")

        def on_toggle(checked: bool, key: str) -> None:
            if checked:
                selected.add(key)
            else:
                selected.discard(key)
            scope_state["mode"] = _infer_scope(selected)
            update_scope_label()

        def render_rows():
            cur_rows = dlg_state["rows"]
            list_col.clear()
            with list_col:
                cat_map = (
                    STANDALONE_CATEGORY_LABELS if is_standalone_si else CATEGORY_LABELS
                )
                for r in cur_rows:
                    rid = r["id"]
                    cat = r["category"]
                    label_txt, tone = cat_map.get(cat, (cat, "neutral"))
                    coverage_only = _coverage_only(r)
                    if coverage_only:
                        label_txt, tone = "已核验所选附件，可继续查找", "neutral"
                    elif cat == "COMPLETE" and r.get("can_retry"):
                        label_txt = "已完整核验（可重新核对 SI）"
                    item_diags = format_resolved_item_diagnostics(r)
                    with ui.row().classes(
                        "w-full items-center justify-between gap-2 py-1.5 px-2 border-b border-[var(--an-border-subtle)] text-xs"
                    ):
                        with ui.column().classes("gap-0 min-w-0 flex-1"):
                            cb = ui.checkbox(
                                r.get("title") or r.get("doi") or rid,
                                value=rid in selected,
                                on_change=lambda e, k=rid: on_toggle(bool(e.value), k),
                            ).props("dense")
                            if not r.get("can_retry"):
                                cb.disable()
                            if r.get("reason"):
                                ui.label(str(r["reason"])).classes(
                                    "an-muted text-[11px] pl-6"
                                )
                            if cat == "NEEDS_REVIEW" or any(
                                not d["valid"] for d in item_diags
                            ):
                                if r.get("evidence_issue"):
                                    ev_spec = status_spec(
                                        "supplement", str(r["evidence_issue"])
                                    )
                                    ui.label(
                                        f"核对问题：{ev_spec.label}（{ev_spec.code}）"
                                    ).classes(
                                        "text-[var(--an-tone-warn-fg)] text-[11px] pl-6 font-medium"
                                    )
                                for d in item_diags:
                                    if cat != "NEEDS_REVIEW" and d["valid"]:
                                        continue
                                    reason_part = (
                                        f" — {d['conflict_reason']}"
                                        if d["conflict_reason"]
                                        else ""
                                    )
                                    ui.label(
                                        f"• {d['filename']}（{d['role']}）· {d['file_label']} · {d['receipt_label']}{reason_part}"
                                    ).classes("an-muted text-[11px] pl-6")
                            if is_standalone_si:
                                saved_c = int(r.get("saved_count") or 0)
                                reused_c = int(r.get("reused_count") or 0)
                                rebuilt_txt = (
                                    "是" if r.get("inventory_rebuilt_needed") else "否"
                                )
                                rem_c = int(r.get("remaining_count") or 0)
                                net_txt = (
                                    "仅继续查找时联网"
                                    if coverage_only
                                    else "仅本地重建清单（无需联网）"
                                    if si_state["local_repair_only"]
                                    and r.get("local_repair_only")
                                    else (
                                        "需联网核对"
                                        if r.get("needs_network")
                                        else "无需联网"
                                    )
                                )
                                review_txt = (
                                    " · 需人工核对"
                                    if r.get("needs_manual_review")
                                    else ""
                                )
                                row_scope_txt = (
                                    "已核验所选附件"
                                    if coverage_only
                                    else "人工核对/已完成"
                                    if not r.get("can_retry")
                                    else (
                                        "仅重建本地 SI 清单"
                                        if si_state["local_repair_only"]
                                        else "独立 SI 恢复与补齐"
                                    )
                                )
                                ui.label(
                                    f"上次保存 {saved_c} · 磁盘已保存且可复用 {reused_c} · 清单重建：{rebuilt_txt} · "
                                    f"仍需获取 {rem_c} · {net_txt}{review_txt} · 恢复范围：{row_scope_txt}"
                                ).classes("an-muted text-[11px] pl-6")
                            if int(r.get("file_limit_count") or 0) > 0:
                                limit_labels = ", ".join(
                                    str(lbl)
                                    for lbl in (r.get("file_limit_labels") or [])
                                    if lbl
                                )
                                limit_msg = (
                                    f"SI 数量上限（FILE_LIMIT）：已保存 {r.get('saved_count', 0)}、已复用 {r.get('reused_count', 0)}，"
                                    f"尚有 {r['file_limit_count']} 项未尝试"
                                    + (f"（{limit_labels}）" if limit_labels else "")
                                    + "；调高“每篇最多获取 SI 数量”后恢复可补齐。"
                                )
                                ui.label(limit_msg).classes(
                                    "text-[var(--an-tone-warn-fg)] text-[11px] pl-6"
                                )
                        with ui.row().classes("gap-1 items-center shrink-0"):
                            ui.label(label_txt).classes(f"an-status-chip tone-{tone}")
                            if is_standalone_si:
                                status_chip("supplement", "DOI_ONLY")
                            else:
                                status_chip("acquisition", r.get("main_status"))
                            if (
                                r.get("si_status")
                                and r.get("si_status") != "NOT_REQUESTED"
                            ):
                                status_chip(
                                    "supplement",
                                    "COMPLETED"
                                    if coverage_only
                                    else r.get("si_status"),
                                )

        def select_scope(mode: str):
            cur_rows = dlg_state["rows"]
            selected.clear()
            if is_standalone_si:
                si_state["local_repair_only"] = mode == "inventory_repair"
                if local_repair_cb is not None:
                    si_state["_syncing_cb"] = True
                    try:
                        local_repair_cb.set_value(si_state["local_repair_only"])
                    finally:
                        si_state["_syncing_cb"] = False
            for r in cur_rows:
                if not r.get("can_retry"):
                    continue
                if _coverage_only(r) and mode in {"si_only", "inventory_repair"}:
                    continue
                if mode == "si_only" and (
                    r["category"] == "SI_INCOMPLETE"
                    or (
                        r["category"] == "COMPLETE"
                        and bool(r.get("can_retry"))
                        and r.get("main_verified") is True
                    )
                ):
                    selected.add(r["id"])
                elif mode == "main_failed" and r["category"] in {
                    "MAIN_FAILED",
                    "NOT_STARTED",
                }:
                    selected.add(r["id"])
                elif mode == "inventory_repair" and _can_repair_inventory(r):
                    selected.add(r["id"])
                elif mode == "all":
                    selected.add(r["id"])
            scope_state["mode"] = mode if selected else _infer_scope(selected)
            update_scope_label()
            render_rows()

        def _reload_preview(
            *, force_recheck: bool | None = None, notify_user: bool = True
        ) -> None:
            if force_recheck is not None:
                si_state["force_recheck_si"] = bool(force_recheck)
            new_prev = presenter.retry_preview(
                job_id,
                force_recheck_si=bool(si_state["force_recheck_si"]),
            )
            new_rows = list(new_prev.get("rows") or [])
            previous_optional = {
                r["id"] for r in dlg_state["rows"] if _coverage_only(r)
            }
            dlg_state["preview"] = new_prev
            dlg_state["rows"] = new_rows
            dlg_state["is_standalone_si"] = (
                new_prev.get("recovery_mode") == "standalone_si"
            )
            dlg_state["has_needs_review"] = any(
                r.get("category") == "NEEDS_REVIEW" for r in new_rows
            )
            # Restoring a missing file can turn a repair into an optional
            # network search. Preserve only an explicit opt-in for that search.
            preserved = {
                r["id"]
                for r in new_rows
                if r.get("can_retry")
                and r["id"] in selected
                and (not _coverage_only(r) or r["id"] in previous_optional)
            }
            # Refreshing evidence must preserve an empty selection as well.
            # Only the explicit force toggle can opt completed tasks back in.
            selected.clear()
            selected.update(preserved)
            if force_recheck is True and not selected:
                selected.update(
                    r["id"]
                    for r in new_rows
                    if r.get("can_retry") and r.get("category") == "COMPLETE"
                )
            new_can_offer_force_recheck = not dlg_state["has_needs_review"] and any(
                r.get("category") == "COMPLETE" for r in new_rows
            )
            if force_recheck_cb is not None:
                si_state["_syncing_cb"] = True
                try:
                    if not new_can_offer_force_recheck:
                        si_state["force_recheck_si"] = False
                        force_recheck_cb.set_value(False)
                        force_recheck_cb.set_visibility(False)
                    else:
                        force_recheck_cb.set_value(bool(si_state["force_recheck_si"]))
                        force_recheck_cb.set_visibility(True)
                finally:
                    si_state["_syncing_cb"] = False
            if local_repair_cb is not None:
                new_can_offer_local_repair = any(
                    _can_repair_inventory(r) for r in new_rows
                )
                si_state["_syncing_cb"] = True
                try:
                    if not new_can_offer_local_repair:
                        si_state["local_repair_only"] = False
                        local_repair_cb.set_value(False)
                        local_repair_cb.set_visibility(False)
                    else:
                        local_repair_cb.set_value(bool(si_state["local_repair_only"]))
                        local_repair_cb.set_visibility(True)
                finally:
                    si_state["_syncing_cb"] = False
            scope_state["mode"] = _infer_scope(selected)
            render_warnings()
            update_scope_label()
            render_rows()
            if notify_user:
                ui.notify("已重新核对磁盘证据与最新状态", type="info")

        with ui.row().classes("w-full gap-2 flex-wrap items-center"):
            if is_standalone_si:
                if can_offer_local_repair:
                    ui.button(
                        "仅重建本地清单",
                        on_click=lambda: select_scope("inventory_repair"),
                    ).props("outline dense")
                ui.button(
                    "全选可重试项",
                    on_click=lambda: select_scope("all"),
                ).props("flat dense")
            else:
                ui.button(
                    "仅选缺失 SI",
                    on_click=lambda: select_scope("si_only"),
                ).props("outline dense")
                ui.button(
                    "仅选正文失败",
                    on_click=lambda: select_scope("main_failed"),
                ).props("outline dense")
                ui.button(
                    "全选可重试项",
                    on_click=lambda: select_scope("all"),
                ).props("flat dense")
            ui.element("span").classes("grow")
            ui.button(
                "重新核对磁盘证据",
                icon="refresh",
                on_click=action_guard(lambda: _reload_preview(notify_user=True)),
            ).props("outline dense")

        render_rows()

        def _on_force_recheck_change(checked: bool) -> None:
            if si_state.get("_syncing_cb"):
                return
            if checked and si_state["local_repair_only"]:
                si_state["local_repair_only"] = False
                if local_repair_cb is not None:
                    si_state["_syncing_cb"] = True
                    try:
                        local_repair_cb.set_value(False)
                    finally:
                        si_state["_syncing_cb"] = False
            _reload_preview(force_recheck=checked, notify_user=False)

        force_recheck_cb = (
            ui.checkbox(
                "强制重新联网核对 SI（仅重查已完成/无SI项，不重下已验证正文）",
                value=bool(si_state["force_recheck_si"]),
                on_change=lambda e: _on_force_recheck_change(bool(e.value)),
            )
            .props("dense")
            .classes("text-xs")
        )
        force_recheck_cb.set_visibility(can_offer_force_recheck)

        if is_standalone_si:

            def _on_local_repair_change(checked: bool) -> None:
                if si_state.get("_syncing_cb"):
                    return
                si_state["local_repair_only"] = checked
                if checked and si_state["force_recheck_si"]:
                    if force_recheck_cb is not None:
                        si_state["_syncing_cb"] = True
                        try:
                            force_recheck_cb.set_value(False)
                        finally:
                            si_state["_syncing_cb"] = False
                    _reload_preview(force_recheck=False, notify_user=False)
                    return
                scope_state["mode"] = _infer_scope(selected)
                update_scope_label()
                render_rows()

            local_repair_cb = (
                ui.checkbox(
                    "仅在本地修复/重建清单（不联网，优先复用磁盘已核验附件与回执）",
                    value=bool(si_state["local_repair_only"]),
                    on_change=lambda e: _on_local_repair_change(bool(e.value)),
                )
                .props("dense")
                .classes("text-xs")
            )
            local_repair_cb.set_visibility(can_offer_local_repair)

            with ui.expansion(
                "独立 SI 恢复参数（沿用原任务配置）", icon="tune", value=False
            ).classes("an-advanced-panel w-full"):
                with ui.column().classes("w-full gap-2 px-3 pb-2 text-xs"):
                    with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                        ui.number(
                            "每篇最多获取 SI 数量",
                            value=si_state["max_files"],
                            min=1,
                            max=100,
                            on_change=lambda e: si_state.__setitem__(
                                "max_files",
                                int(e.value) if e.value is not None else init_max_files,
                            ),
                        ).props("outlined dense").classes("w-44")
                        ui.number(
                            "单个文件体积上限 (MiB)",
                            value=si_state["max_size_mib"],
                            min=1,
                            max=2048,
                            on_change=lambda e: si_state.__setitem__(
                                "max_size_mib",
                                int(e.value) if e.value is not None else init_max_mib,
                            ),
                        ).props("outlined dense").classes("w-44")
                        ui.number(
                            "人工验证等待秒数",
                            value=int(si_state["interaction_timeout"]),
                            min=0,
                            max=3600,
                            on_change=lambda e: si_state.__setitem__(
                                "interaction_timeout",
                                float(e.value or 0),
                            ),
                        ).props("outlined dense").classes("w-40")
                    with ui.row().classes("w-full items-center gap-4 flex-wrap"):
                        ui.checkbox(
                            "同时获取审稿材料",
                            value=si_state["include_peer_review"],
                            on_change=lambda e: si_state.__setitem__(
                                "include_peer_review", bool(e.value)
                            ),
                        ).props("dense")
                        browser_toggle = ui.checkbox(
                            "遇到登录或人机验证时使用 AN 受控浏览器",
                            value=si_state["browser_enabled"],
                            on_change=lambda e: si_state.__setitem__(
                                "browser_enabled", bool(e.value)
                            ),
                        ).props("dense")
                        if not browser_allowed:
                            browser_toggle.disable()
                        ui.checkbox(
                            "自动检测人工验证完成",
                            value=si_state["auto_resume_interaction"],
                            on_change=lambda e: si_state.__setitem__(
                                "auto_resume_interaction", bool(e.value)
                            ),
                        ).props("dense")
                    prof_choices = resolve_standalone_browser_choices(
                        presenter,
                        parameters,
                        preview_opts,
                        si_state["browser_profile"],
                    )
                    prof_opts = {
                        str(name): str(name)
                        for name in (prof_choices.get("options") or [])
                        if isinstance(name, str) and name
                    }
                    if browser_allowed and prof_opts:
                        sel_prof = (
                            si_state["browser_profile"]
                            if si_state["browser_profile"] in prof_opts
                            else next(iter(prof_opts))
                        )
                        if si_state["browser_profile"] is None and sel_prof:
                            si_state["browser_profile"] = sel_prof
                        ui.select(
                            prof_opts,
                            label="浏览器会话",
                            value=sel_prof,
                            on_change=lambda e: si_state.__setitem__(
                                "browser_profile",
                                str(e.value) if e.value else None,
                            ),
                        ).props("outlined dense").classes("w-60")

        def submit():
            cur_preview = dlg_state["preview"]
            cur_rows = dlg_state["rows"]
            if not selected:
                ui.notify("请至少选择一条可重试条目", type="warning")
                return
            if is_standalone_si:
                submit_parameters = {
                    "max_files": int(si_state["max_files"]),
                    "max_si_files": int(si_state["max_files"]),
                    "max_bytes": int(si_state["max_size_mib"]) * 1024 * 1024,
                    "si_max_bytes": int(si_state["max_size_mib"]) * 1024 * 1024,
                    "include_peer_review": bool(si_state["include_peer_review"]),
                    "interaction_timeout": si_state["interaction_timeout"],
                    "auto_resume_interaction": bool(
                        si_state["auto_resume_interaction"]
                    ),
                    "public_only": public_only,
                    "browser_enabled": browser_allowed
                    and bool(si_state["browser_enabled"]),
                    "browser_profile": si_state["browser_profile"],
                    "timeout": si_state["timeout"],
                    "allow_fake_ip": bool(si_state["allow_fake_ip"]),
                    "local_repair_only": bool(si_state["local_repair_only"]),
                    "force_recheck_si": bool(si_state["force_recheck_si"]),
                }
            else:
                submit_parameters = (
                    {**parameters, "include_si": True}
                    if _needs_si_override()
                    else dict(parameters)
                )
            job = presenter.submit_retry(
                cur_preview,
                [r["id"] for r in cur_rows if r["id"] in selected],
                parameters=submit_parameters,
                workflow=workflow,
                recovery_scope=scope_state["mode"],
            )
            dialog.close()
            ui.notify(
                f"已提交恢复任务：{job.get('label', job.get('id'))}", type="positive"
            )
            if on_submitted is not None:
                on_submitted(job)

        source_job_obj = (
            presenter._lookup_job(job_id) if hasattr(presenter, "_lookup_job") else None
        )
        with ui.row().classes("w-full justify-end gap-2 mt-2"):
            if not is_standalone_si and isinstance(source_job_obj, dict):

                def _open_refresh() -> None:
                    if not dlg_state["has_needs_review"]:
                        return
                    dialog.close()
                    open_refresh_dialog(
                        presenter,
                        source_job_obj,
                        on_submitted=on_submitted,
                    )

                refresh_btn = ui.button(
                    "强制重新获取正文（忽略缓存）",
                    icon="refresh",
                    on_click=action_guard(_open_refresh),
                ).props("outline color=warning")
            ui.button("取消", on_click=dialog.close).props("flat")
            submit_btn = ui.button(
                "提交所选恢复任务",
                icon="replay",
                on_click=action_guard(submit),
            ).props("color=primary")
            update_scope_label()

    dialog.open()


def open_refresh_dialog(
    presenter,
    job: dict[str, Any],
    *,
    on_submitted: Callable[[dict[str, Any]], Any] | None = None,
) -> None:
    """Confirm forced re-acquisition with refresh=True (ignoring verified main PDF cache)."""
    from nicegui import ui

    jid = str(job.get("id") or "")
    label = str(job.get("label") or jid)
    req_count = len((job.get("parameters") or {}).get("requests") or [])

    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[540px] max-w-[94vw] p-5 gap-3"),
    ):
        ui.label("强制重新获取（忽略已验证正文缓存）").classes("text-lg font-bold")
        ui.label(
            f"将基于任务「{label}」的 {req_count} 篇请求列表发起新任务（refresh=True）："
            "系统会忽略文库中已验证的正文缓存并重新从来源下载，同时默认清除自动翻译付费授权。"
        ).classes("an-info-banner w-full text-xs")

        def submit():
            new_job = presenter.submit_refresh_acquisition(jid)
            dialog.close()
            ui.notify(
                f"已提交重新获取任务：{new_job.get('label', new_job.get('id'))}",
                type="positive",
            )
            if on_submitted is not None:
                on_submitted(new_job)

        with ui.row().classes("w-full justify-end gap-2 mt-1"):
            ui.button("取消", on_click=dialog.close).props("flat")
            ui.button(
                "确认强制重新获取",
                icon="refresh",
                on_click=action_guard(submit),
            ).props("color=primary")

    dialog.open()
