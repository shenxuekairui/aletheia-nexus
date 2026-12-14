"""Partial-failure & SI-only acquisition recovery preview/submit modal."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .action_guard import action_guard
from .status_chip import status_chip

CATEGORY_LABELS = {
    "COMPLETE": ("已完整核验（不可重选）", "source"),
    "SI_INCOMPLETE": ("仅缺 SI（保留已验证正文与文件名）", "supplement"),
    "MAIN_FAILED": ("正文未成功（待重试）", "danger"),
    "NOT_STARTED": ("尚未执行", "neutral"),
    "NEEDS_REVIEW": ("需人工核对", "warn"),
}

SCOPE_LABELS = {
    "si_only": "仅补取缺失 SI",
    "main_failed": "仅重试正文失败",
    "all": "全部可重试项",
    "selected_subset": "自定义所选子集",
    "standalone_si": "独立 SI 恢复（正文未请求）",
    "needs_review": "需重新核对（已阻断自动重试正文）",
}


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
    is_standalone_si = preview.get("kind") == "si_acquisition"
    rows = preview["rows"]
    selected: set[str] = {
        r["id"] for r in rows if r.get("selected") and r.get("can_retry")
    }
    source_job_id = str(preview.get("source_job_id") or job_id)
    lineage_root_id = str(preview.get("lineage_root_id") or source_job_id)
    checkpoint_source = preview.get("checkpoint") or preview.get("checkpoint_source")
    has_needs_review = any(r.get("category") == "NEEDS_REVIEW" for r in rows)
    saved_si_max_files = int(
        (preview.get("options") or {}).get("max_files")
        or parameters.get("max_si_files")
        or 20
    )
    standalone_limit_state = {"max_files": saved_si_max_files}

    def _infer_scope(chosen_ids: set[str]) -> str:
        if is_standalone_si:
            return "standalone_si"
        chosen_rows = [r for r in rows if r["id"] in chosen_ids]
        retryable_rows = [r for r in rows if r.get("can_retry")]
        if not chosen_rows:
            return "needs_review" if has_needs_review else "selected_subset"
        if all(r.get("category") == "SI_INCOMPLETE" for r in chosen_rows):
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
        if is_standalone_si:
            return False
        if bool(parameters.get("include_si", True)):
            return False
        if scope_state["mode"] == "si_only":
            return True
        return any(
            r.get("category") == "SI_INCOMPLETE" for r in rows if r["id"] in selected
        )

    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[820px] max-w-[96vw] p-5 gap-3"),
    ):
        ui.label(
            "独立 SI 失败 / 取消恢复预览（正文保持未请求）"
            if is_standalone_si
            else "部分失败重试 / 仅补取 SI 预览"
        ).classes("text-lg font-bold")
        ui.label(
            "已按当前独立 SI 池与磁盘清单核验：已有附件自动复用（REUSED），仅补抓缺失或失败条目；全程保持正文未请求（NOT_REQUESTED），不会转为下载正文。"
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
                    "任务类型：独立 SI 获取池（DOI_ONLY）· 正文状态：NOT_REQUESTED"
                ).classes("an-muted break-all")
            else:
                ui.label(
                    f"检查点来源：{checkpoint_source or '无（将创建独立空检查点）'}"
                ).classes("an-muted break-all")
            scope_label = ui.label("").classes("text-xs font-semibold")

        if is_standalone_si:
            with ui.row().classes("w-full items-center justify-between gap-2 text-xs"):
                ui.label(
                    "单篇 SI 总量上限（含池中已复用附件，若受 FILE_LIMIT 限制可适当调高）"
                ).classes("an-muted")
                ui.number(
                    value=standalone_limit_state["max_files"],
                    min=1,
                    max=100,
                    on_change=lambda e: standalone_limit_state.__setitem__(
                        "max_files",
                        max(1, min(100, int(e.value or saved_si_max_files))),
                    ),
                ).props("outlined dense").classes("w-32")

        banner_box = ui.column().classes("w-full gap-1")
        submit_btn = None

        def update_scope_label() -> None:
            mode = scope_state["mode"]
            scope_label.set_text(
                f"当前恢复范围：{SCOPE_LABELS.get(mode, mode)}（已选 {len(selected)} / {len(rows)} 篇）"
            )
            banner_box.clear()
            with banner_box:
                if has_needs_review:
                    ui.label(
                        "存在需要重新核对（NEEDS_REVIEW）的条目：原已验证正文或来源文件已变化/缺失，已禁用勾选并阻止默认转为正文重试；请先恢复原文件后刷新预览以继续仅补 SI，或使用下方独立按钮明确重新获取正文。"
                    ).classes("an-warn-banner w-full text-xs")
                if _needs_si_override():
                    ui.label(
                        "提示：获取页当前已关闭“同步获取补充材料 (SI)”。提交包含仅缺 SI 条目的恢复任务时，将为本次恢复任务强制启用 SI 获取（不会更改获取页默认开关）。"
                    ).classes("an-warn-banner w-full text-xs")
                if not selected:
                    ui.label(
                        "当前未选择任何可重试条目；请先恢复待核对文件或勾选至少一篇可重试论文后再提交。"
                    ).classes("an-warn-banner w-full text-xs")
            if submit_btn is not None:
                if selected:
                    submit_btn.enable()
                else:
                    submit_btn.disable()

        update_scope_label()

        for warn in preview.get("warnings") or []:
            ui.label(str(warn)).classes("an-warn-banner w-full text-xs")

        list_col = ui.column().classes("w-full gap-1 max-h-80 overflow-y-auto")

        def on_toggle(checked: bool, key: str) -> None:
            if checked:
                selected.add(key)
            else:
                selected.discard(key)
            scope_state["mode"] = _infer_scope(selected)
            update_scope_label()

        def render_rows():
            list_col.clear()
            with list_col:
                for r in rows:
                    rid = r["id"]
                    cat = r["category"]
                    label_txt, tone = CATEGORY_LABELS.get(cat, (cat, "neutral"))
                    with ui.row().classes(
                        "w-full items-center justify-between gap-2 py-1.5 px-2 border-b border-[var(--an-border-subtle)] text-xs"
                    ):
                        with ui.column().classes("gap-0 min-w-0 flex-1"):
                            cb = ui.checkbox(
                                r.get("title") or rid,
                                value=rid in selected,
                                on_change=lambda e, k=rid: on_toggle(bool(e.value), k),
                            ).props("dense")
                            if not r.get("can_retry"):
                                cb.disable()
                            if r.get("reason"):
                                ui.label(str(r["reason"])).classes(
                                    "an-muted text-[11px] pl-6"
                                )
                        with ui.row().classes("gap-1 items-center shrink-0"):
                            ui.label(label_txt).classes(f"an-status-chip tone-{tone}")
                            status_chip("acquisition", r.get("main_status"))

        def select_scope(mode: str):
            selected.clear()
            for r in rows:
                if not r.get("can_retry"):
                    continue
                if mode == "standalone_si":
                    selected.add(r["id"])
                elif mode == "si_only" and r["category"] == "SI_INCOMPLETE":
                    selected.add(r["id"])
                elif mode == "main_failed" and r["category"] in {
                    "MAIN_FAILED",
                    "NOT_STARTED",
                }:
                    selected.add(r["id"])
                elif mode == "all":
                    selected.add(r["id"])
            scope_state["mode"] = _infer_scope(selected) if not selected else mode
            update_scope_label()
            render_rows()

        with ui.row().classes("w-full gap-2 flex-wrap"):
            if is_standalone_si:
                ui.button(
                    "全选可重试 DOI",
                    on_click=lambda: select_scope("standalone_si"),
                ).props("outline dense")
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

        render_rows()

        def submit():
            if not selected:
                ui.notify("请至少选择一篇可重试论文", type="warning")
                return
            if is_standalone_si:
                submit_parameters = {
                    **parameters,
                    "max_files": standalone_limit_state["max_files"],
                }
                submit_scope = "standalone_si"
            else:
                submit_parameters = (
                    {**parameters, "include_si": True}
                    if _needs_si_override()
                    else parameters
                )
                submit_scope = scope_state["mode"]
            job = presenter.submit_retry(
                preview,
                [r["id"] for r in rows if r["id"] in selected],
                parameters=submit_parameters,
                workflow=workflow,
                recovery_scope=submit_scope,
            )
            dialog.close()
            ui.notify(
                f"已提交恢复任务：{job.get('label', job.get('id'))}", type="positive"
            )
            if on_submitted is not None:
                on_submitted(job)

        def _open_explicit_main_refresh() -> None:
            lookup = getattr(presenter, "_lookup_job", None)
            src_job = lookup(source_job_id) if callable(lookup) else None
            if not isinstance(src_job, dict):
                ui.notify("未找到原任务参数，请在获取页重新提交。", type="warning")
                return
            dialog.close()
            open_refresh_dialog(presenter, src_job, on_submitted=on_submitted)

        with ui.row().classes(
            "w-full justify-between items-center gap-2 mt-2 flex-wrap"
        ):
            with ui.row().classes("gap-2"):
                if has_needs_review and not is_standalone_si:
                    ui.button(
                        "放弃旧绑定并强制重新获取正文…",
                        icon="refresh",
                        on_click=action_guard(_open_explicit_main_refresh),
                    ).props("outline dense color=warning")
            with ui.row().classes("gap-2"):
                ui.button("取消", on_click=dialog.close).props("flat")
                submit_btn = ui.button(
                    "提交独立 SI 恢复任务" if is_standalone_si else "提交所选恢复任务",
                    icon="replay",
                    on_click=action_guard(submit),
                ).props("color=primary")
                if not selected:
                    submit_btn.disable()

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
