"""AI input-normalization modal with fingerprint drift guard and explicit CNY consent."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aletheia_nexus.workbench.jobs import TERMINAL
from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
    is_large_normalization_input,
    text_fingerprint,
)

from .action_guard import action_guard, json_view


def open_normalization_dialog(
    app_ctx,
    raw_text: str,
    on_adopt: Callable[[str], Any],
) -> None:
    """Open model-assisted bibliographic list normalization with strict consent & stale-draft checks."""
    from nicegui import ui

    ctx = app_ctx.lease
    initial_fp = text_fingerprint(raw_text)
    large_input = is_large_normalization_input(raw_text)

    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[820px] max-w-[96vw] p-5 gap-3"),
    ):
        ui.label("AI 智能整理文献清单（可选外部模型）").classes("text-lg font-bold")
        ui.label(
            "仅整理输入文本中的文献线索；不会访问文库 PDF，也不会自动发起下载。"
        ).classes("an-info-banner w-full text-xs")

        if large_input:
            ui.label(
                "检测到输入超过 6000 字节或 35 行：已切换推荐分批参数并重置付费授权，请核对费用上限后明确勾选授权。"
            ).classes("an-warn-banner w-full text-xs")

        text_area = (
            ui.textarea("待整理清单原文", value=raw_text)
            .props("outlined dense rows=5")
            .classes("w-full")
        )
        with ui.row().classes("w-full items-center gap-3 flex-wrap"):
            max_cost = (
                ui.number(
                    "单次费用上限（CNY，最低 0.01）",
                    value=0.10,
                    min=0.01,
                    max=50.0,
                    step=0.05,
                )
                .props("outlined dense")
                .classes("w-52")
            )
            consent_cb = ui.checkbox(
                "我已知晓费用上限（人民币 CNY），明确授权本次调用外部模型整理输入",
                value=False,
            ).props("dense")

        status_area = ui.column().classes("w-full gap-2")
        state: dict[str, Any] = {
            "job_id": None,
            "result_text": "",
            "fingerprint": initial_fp,
            "submitting": False,
        }

        def check_drift():
            cur_fp = text_fingerprint(text_area.value or "")
            if cur_fp != state["fingerprint"]:
                state["fingerprint"] = cur_fp
                consent_cb.set_value(False)

        text_area.on_value_change(lambda _: check_drift())

        def render_status(job: dict[str, Any] | None = None):
            status_area.clear()
            with status_area:
                if job is None:
                    return
                st = str(job.get("status") or "")
                ui.label(
                    f"整理任务 {job.get('id')} · 状态：{st} · {job.get('stage') or ''}"
                ).classes("text-xs font-semibold")
                res = job.get("result") or {}
                normalized_text = res.get("normalized_text") or res.get("text") or ""
                if normalized_text:
                    state["result_text"] = str(normalized_text)
                    ui.textarea(
                        "整理结果预览",
                        value=state["result_text"],
                    ).props("outlined dense readonly rows=5").classes("w-full")
                if res:
                    json_view(res, label="整理回执与告警（专家）")
                adopt_btn.set_enabled(
                    st in TERMINAL and bool(state["result_text"].strip())
                )

        def start_normalize():
            if state["submitting"]:
                return
            check_drift()
            if not consent_cb.value:
                raise ValueError("请先明确勾选授权并确认 CNY 费用上限。")
            cost_val = float(max_cost.value or 0)
            if cost_val < 0.01:
                raise ValueError("人民币费用上限至少为 0.01 CNY。")
            state["submitting"] = True
            try:
                job = ctx.input_normalization.normalize(
                    text_area.value or "",
                    options={"max_cost": cost_val, "currency": "CNY"},
                    consent=True,
                    context=ctx,
                )
                state["job_id"] = job.get("id")
                render_status(job)
                ui.notify("已提交输入整理任务", type="positive")
            finally:
                state["submitting"] = False

        def show_last_cached():
            jobs = [
                j
                for j in ctx.jobs.list()
                if j.get("kind") in {"input_normalization", "normalization"}
            ]
            if not jobs:
                raise ValueError("当前工作区尚无历史输入整理记录（本次不会调用模型）。")
            state["job_id"] = jobs[0].get("id")
            render_status(jobs[0])

        def adopt_and_preview():
            if text_fingerprint(text_area.value or "") != state["fingerprint"]:
                raise ValueError("原文在整理后已修改，请重新核对再采用。")
            if not state["result_text"].strip():
                raise ValueError("当前没有可采用的整理结果。")
            dialog.close()
            on_adopt(state["result_text"])

        with ui.row().classes(
            "w-full items-center justify-between gap-2 flex-wrap pt-2"
        ):
            with ui.row().classes("gap-2"):
                ui.button(
                    "查看上次整理（不调用模型）",
                    icon="history",
                    on_click=action_guard(show_last_cached),
                ).props("flat dense")
                ui.button(
                    "开始整理输入",
                    icon="auto_fix_high",
                    on_click=action_guard(start_normalize),
                ).props("outline dense color=primary")
            with ui.row().classes("gap-2"):
                ui.button("取消", on_click=dialog.close).props("flat")
                adopt_btn = ui.button(
                    "采用并预览",
                    icon="check",
                    on_click=action_guard(adopt_and_preview),
                ).props("color=primary")
                adopt_btn.set_enabled(False)

        norm_api = getattr(app_ctx.raw_context, "normalization_api", None)
        token = getattr(norm_api, "token", None)
        if token:
            ui.label(f"本机自动化接口令牌（X-AN-Preview-Token）：{token}").classes(
                "text-[11px] an-muted break-all"
            )

        unsub = app_ctx.hub.subscribe_page(
            "normalization_modal",
            lambda snap: (
                render_status(
                    next(
                        (
                            j
                            for j in snap.get("jobs", [])
                            if j.get("id") == state["job_id"]
                        ),
                        None,
                    )
                )
                if state["job_id"] and not dialog.is_deleted
                else None
            ),
        )
        dialog.on("hide", lambda: unsub())

    dialog.open()
