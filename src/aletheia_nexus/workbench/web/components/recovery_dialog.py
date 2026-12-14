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
    "needs_review": "存在需重新核对项（已禁止自动重下正文）",
    "none": "无可重试项",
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
    rows = preview["rows"]
    selected: set[str] = {r["id"] for r in rows if r.get("selected") and r.get("can_retry")}
    source_job_id = str(preview.get("source_job_id") or job_id)
    lineage_root_id = str(preview.get("lineage_root_id") or source_job_id)
    checkpoint_source = preview.get("checkpoint") or preview.get("checkpoint_source")

    has_needs_review = any(r.get("category") == "NEEDS_REVIEW" for r in rows)

    def _infer_scope(chosen_ids: set[str]) -> str:
        chosen_rows = [r for r in rows if r["id"] in chosen_ids]
        retryable_rows = [r for r in rows if r.get("can_retry")]
        if not chosen_rows:
            if has_needs_review:
                return "needs_review"
            if rows and all(r.get("category") == "COMPLETE" for r in rows):
                return "none"
            return "selected_subset"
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
        if bool(parameters.get("include_si", True)):
            return False
        if scope_state["mode"] == "si_only":
            return True
        return any(
            r.get("category") == "SI_INCOMPLETE"
            for r in rows
            if r["id"] in selected
        )

    with ui.dialog() as dialog, ui.card().classes("an-modal-card w-[820px] max-w-[96vw] p-5 gap-3"):
        ui.label("部分失败重试 / 仅补取 SI 预览").classes("text-lg font-bold")
        ui.label(
            "已按当前磁盘字节重新核验：已完整论文自动排除；仅缺 SI 条目将复用正文并保留原物理文件名；本次重试已强制清除自动翻译付费授权。"
        ).classes("an-info-banner w-full text-xs")

        with ui.element("div").classes("an-inset-panel w-full flex flex-col gap-1 text-xs"):
            ui.label(
                f"原任务 ID：{source_job_id} · 谱系根任务：{lineage_root_id}"
            ).classes("font-medium break-all")
            ui.label(
                f"检查点来源：{checkpoint_source or '无（将创建独立空检查点）'}"
            ).classes("an-muted break-all")
            scope_label = ui.label("").classes("text-xs font-semibold")

        banner_box = ui.column().classes("w-full gap-1")
        submit_btn = None

        def update_scope_label() -> None:
            mode = scope_state["mode"]
            scope_label.set_text(
                f"当前恢复范围：{SCOPE_LABELS.get(mode, mode)}（已选 {len(selected)} / {len(rows)} 篇）"
            )
            banner_box.clear()
            with banner_box:
                if _needs_si_override():
                    ui.label(
                        "提示：获取页当前已关闭“同步获取补充材料 (SI)”。提交包含仅缺 SI 条目的恢复任务时，将为本次恢复任务强制启用 SI 获取（不会更改获取页默认开关）。"
                    ).classes("an-warn-banner w-full text-xs")
                if not selected:
                    if has_needs_review:
                        ui.label(
                            "存在需要重新核对的条目，已禁止自动重下正文。请先恢复原文件后重新打开预览；如确需放弃旧文件并从来源重新下载正文，请点击下方“强制重新获取（忽略缓存）”。"
                        ).classes("an-warn-banner w-full text-xs")
                    else:
                        ui.label(
                            "当前未选择任何可重试条目；请至少勾选一篇论文后再提交恢复任务。"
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
                            status_chip("acquisition", r.get("main_status"))
                            if r.get("si_status") and r.get("si_status") != "NOT_REQUESTED":
                                status_chip("supplement", r.get("si_status"))

        def select_scope(mode: str):
            selected.clear()
            for r in rows:
                if not r.get("can_retry"):
                    continue
                if mode == "si_only" and r["category"] == "SI_INCOMPLETE":
                    selected.add(r["id"])
                elif mode == "main_failed" and r["category"] in {
                    "MAIN_FAILED",
                    "NOT_STARTED",
                }:
                    selected.add(r["id"])
                elif mode == "all":
                    selected.add(r["id"])
            scope_state["mode"] = mode if selected else _infer_scope(selected)
            update_scope_label()
            render_rows()

        with ui.row().classes("w-full gap-2 flex-wrap"):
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
            submit_parameters = (
                {**parameters, "include_si": True}
                if _needs_si_override()
                else parameters
            )
            job = presenter.submit_retry(
                preview,
                [r["id"] for r in rows if r["id"] in selected],
                parameters=submit_parameters,
                workflow=workflow,
                recovery_scope=scope_state["mode"],
            )
            dialog.close()
            ui.notify(f"已提交恢复任务：{job.get('label', job.get('id'))}", type="positive")
            if on_submitted is not None:
                on_submitted(job)

        source_job_obj = (
            presenter._lookup_job(job_id)
            if hasattr(presenter, "_lookup_job")
            else None
        )
        with ui.row().classes("w-full justify-end gap-2 mt-2"):
            if has_needs_review and isinstance(source_job_obj, dict):
                def _open_refresh() -> None:
                    dialog.close()
                    open_refresh_dialog(
                        presenter,
                        source_job_obj,
                        on_submitted=on_submitted,
                    )

                ui.button(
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

    with ui.dialog() as dialog, ui.card().classes("an-modal-card w-[540px] max-w-[94vw] p-5 gap-3"):
        ui.label("强制重新获取（忽略已验证正文缓存）").classes("text-lg font-bold")
        ui.label(
            f"将基于任务「{label}」的 {req_count} 篇请求列表发起新任务（refresh=True）："
            "系统会忽略文库中已验证的正文缓存并重新从来源下载，同时默认清除自动翻译付费授权。"
        ).classes("an-info-banner w-full text-xs")

        def submit():
            new_job = presenter.submit_refresh_acquisition(jid)
            dialog.close()
            ui.notify(f"已提交重新获取任务：{new_job.get('label', new_job.get('id'))}", type="positive")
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
