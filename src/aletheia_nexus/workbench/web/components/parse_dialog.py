"""Local PDF/SI parsing dialog with OCR toggle and historical artifact version switcher."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .action_guard import action_guard
from .catalog_source_picker import submit_catalog_sources


def open_parse_dialog(
    ctx,
    selected_rows: list[dict[str, Any]],
    *,
    on_submitted: Callable[[dict[str, Any]], Any] | None = None,
) -> None:
    """Configure local PDF parsing (OCR off by default, SI on) and manage versions."""
    from nicegui import ui

    if not selected_rows:
        raise ValueError("请先勾选至少一篇需要解析或管理版本的文献。")

    opts = ctx.research.parser_options()

    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[760px] max-w-[96vw] p-5 gap-3"),
    ):
        ui.label(f"全文本地解析与版本切换（已选 {len(selected_rows)} 篇）").classes(
            "text-lg font-bold"
        )
        ui.label(
            "全文本地解析完全离线运行（零外部模型调用）。注意：解析页覆盖率不代表科学信息准确率。"
        ).classes("an-info-banner w-full text-xs")

        include_si = ui.checkbox("同时解析关联 SI PDF 附件", value=True).props("dense")
        ocr_cb = ui.checkbox(
            "启用本地 OCR 识别扫描页（默认关闭，耗时显著增加）",
            value=bool(opts.get("ocr", False)),
        ).props("dense")
        new_ver_cb = ui.checkbox("强制生成新的不可变解析版本", value=False).props(
            "dense"
        )

        with ui.expansion(
            "已有解析版本切换（仅作用于后续新建研究任务，前 20 篇）", icon="history"
        ).classes("an-advanced-panel w-full"):
            ver_col = ui.column().classes("w-full gap-2 max-h-56 overflow-y-auto")
            for row in selected_rows[:20]:
                try:
                    versions_info = ctx.research.versions(row["id"], include_si=True)
                except Exception:
                    versions_info = []
                for mat in versions_info:
                    vlist = mat.get("versions") or []
                    if not vlist:
                        continue
                    with ver_col:
                        options = {
                            v["document"]["artifact"]: (
                                f"{v.get('created_at', '')[:19]} · {v['document'].get('parser', 'native')} · "
                                f"{v['document'].get('status', 'PARSED')}"
                            )
                            for v in vlist
                            if isinstance(v.get("document"), dict)
                        }
                        if options:
                            ui.select(
                                options,
                                value=mat.get("active_artifact"),
                                label=f"{mat.get('title')}（{mat.get('document_role')}）",
                                on_change=action_guard(
                                    lambda e, pid=row["id"], mid=mat["id"]: (
                                        (
                                            ctx.research.select_version(
                                                pid, e.value, material_id=mid
                                            ),
                                            ui.notify(
                                                "已切换默认解析版本（仅影响后续任务）",
                                                type="positive",
                                            ),
                                        )
                                        if e.value
                                        else None
                                    )
                                ),
                            ).props("outlined dense").classes("w-full")

        def launch_parse(resolved_ids: list[str]):
            parse_opts = {
                **opts,
                "ocr": bool(ocr_cb.value),
                "new_version": bool(new_ver_cb.value),
            }
            si_flag = bool(include_si.value)
            job = ctx.jobs.submit(
                "parse",
                f"本地解析（{len(resolved_ids)} 篇）",
                [{"id": pid} for pid in resolved_ids],
                lambda _ctx: ctx.research.parse(
                    resolved_ids,
                    options=parse_opts,
                    context=_ctx,
                    include_si=si_flag,
                ),
                parameters={
                    "ids": resolved_ids,
                    "include_si": si_flag,
                    "options": parse_opts,
                },
            )
            dialog.close()
            ui.notify("已提交全文本地解析任务", type="positive")
            if on_submitted is not None:
                on_submitted(job)

        with ui.row().classes("w-full justify-end gap-2 mt-2"):
            ui.button("取消", on_click=dialog.close).props("flat")
            ui.button(
                "开始本地解析",
                icon="article",
                on_click=action_guard(
                    lambda: submit_catalog_sources(
                        ctx,
                        selected_rows,
                        launch_parse,
                        action_label="确认来源并解析",
                    )
                ),
            ).props("color=primary")

    dialog.open()
