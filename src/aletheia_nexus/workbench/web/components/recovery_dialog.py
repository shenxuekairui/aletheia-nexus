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
    selected: set[str] = {
        r["id"] for r in rows if r.get("selected") and r.get("can_retry")
    }

    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[820px] max-w-[96vw] p-5 gap-3"),
    ):
        ui.label("部分失败重试 / 仅补取 SI 预览").classes("text-lg font-bold")
        ui.label(
            "已按当前磁盘字节重新核验：已完整论文自动排除；仅缺 SI 条目将复用正文并保留原物理文件名；本次重试已强制清除自动翻译付费授权。"
        ).classes("an-info-banner w-full text-xs")

        for warn in preview.get("warnings") or []:
            ui.label(str(warn)).classes("an-warn-banner w-full text-xs")

        list_col = ui.column().classes("w-full gap-1 max-h-80 overflow-y-auto")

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
                        cb = ui.checkbox(
                            r.get("title") or rid,
                            value=rid in selected,
                            on_change=lambda e, k=rid: (
                                selected.add(k) if e.value else selected.discard(k)
                            ),
                        ).props("dense")
                        if not r.get("can_retry"):
                            cb.disable()
                        with ui.row().classes("gap-1 items-center shrink-0"):
                            ui.label(label_txt).classes(f"an-status-chip tone-{tone}")
                            status_chip("acquisition", r.get("main_status"))

        def select_scope(mode: str):
            selected.clear()
            for r in rows:
                if not r.get("can_retry"):
                    continue
                if mode == "si_only" and r["category"] == "SI_INCOMPLETE":
                    selected.add(r["id"])
                elif mode == "main_failed" and r["category"] == "MAIN_FAILED":
                    selected.add(r["id"])
                elif mode == "all":
                    selected.add(r["id"])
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
            job = presenter.submit_retry(
                preview,
                [r["id"] for r in rows if r["id"] in selected],
                parameters=parameters,
                workflow=workflow,
            )
            dialog.close()
            ui.notify(
                f"已提交恢复任务：{job.get('label', job.get('id'))}", type="positive"
            )
            if on_submitted is not None:
                on_submitted(job)

        with ui.row().classes("w-full justify-end gap-2 mt-2"):
            ui.button("取消", on_click=dialog.close).props("flat")
            ui.button(
                "提交所选恢复任务",
                icon="replay",
                on_click=action_guard(submit),
            ).props("color=primary")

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
