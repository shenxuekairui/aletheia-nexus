"""Batch & offline single-paper Chinese title translation dialog."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aletheia_nexus.workbench.web.presenters.translation_presenter import (
    TranslationPresenter,
    _est_count,
)

from .action_guard import action_guard


def open_translation_dialog(
    ctx,
    selected_ids: list[str],
    *,
    on_done: Callable[[], Any] | None = None,
) -> None:
    """Open manual-title-protected batch translation or single-paper offline edit."""
    from nicegui import ui

    if not selected_ids:
        raise ValueError("请先选定至少一篇文献。")

    presenter = TranslationPresenter(ctx)
    analysis = presenter.estimate_batch(selected_ids, mode="missing")
    est = analysis["estimate"]
    first_item = ctx.library.get(selected_ids[0]) or {}

    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[760px] max-w-[96vw] p-5 gap-3"),
    ):
        ui.label(f"中文标题管理与批译（已选 {len(selected_ids)} 篇）").classes(
            "text-lg font-bold"
        )
        ui.label(
            "人工确认或手填的中文标题始终受保护；批量补译默认仅处理缺失译名的英文原题，且必须显式勾选付费授权。"
        ).classes("an-info-banner w-full text-xs")

        # Offline single-paper manual edit section (works without any API budget)
        with ui.element("div").classes("an-inset-panel w-full flex flex-col gap-2"):
            ui.label(
                f"离线单篇人工编辑/确认（不调用模型 · {first_item.get('title') or selected_ids[0]}）"
            ).classes("font-semibold text-xs")
            manual_title = (
                ui.input("中文标题", value=str(first_item.get("title_zh") or ""))
                .props("outlined dense")
                .classes("w-full")
            )
            manual_confirm = ui.checkbox(
                "标记为“人工已确认译名”（后续批译跳过保护）", value=True
            ).props("dense")
            ui.button(
                "保存此篇人工中文标题",
                icon="save",
                on_click=action_guard(
                    lambda: (
                        presenter.save_single_manual(
                            selected_ids[0],
                            manual_title.value or "",
                            confirmed=bool(manual_confirm.value),
                        ),
                        ui.notify("已离线保存并保护中文标题", type="positive"),
                        dialog.close(),
                        on_done() if on_done else None,
                    )
                ),
            ).props("outline dense color=primary")

        # Batch remote translation section
        with ui.element("div").classes("an-inset-panel w-full flex flex-col gap-2"):
            ui.label("批量调用模型补全中文标题").classes("font-semibold text-xs")
            ui.label(
                f"本次范围：可处理 {len(analysis['eligible_ids'])} 篇 · "
                f"受人工保护跳过 {len(analysis['protected_ids'])} 篇 · "
                f"已有译名/中文原题 {len(analysis['skipped_existing_ids'])} 篇 · "
                f"待调模型 {_est_count(est.get('pending'))} 篇（本地命中缓存 {_est_count(est.get('cached'))} 篇）"
            ).classes("text-xs an-muted")
            consent_cb = ui.checkbox(
                "我明确授权本次对未缓存英文原题调用外部模型翻译并承担相应费用",
                value=False,
            ).props("dense")

            ui.button(
                "提交批量标题翻译任务",
                icon="translate",
                on_click=action_guard(
                    lambda: (
                        presenter.submit_batch(
                            selected_ids,
                            mode="missing",
                            consent=bool(consent_cb.value),
                        ),
                        ui.notify("已提交批量翻译任务", type="positive"),
                        dialog.close(),
                        on_done() if on_done else None,
                    )
                ),
            ).props("color=primary dense")

        with ui.row().classes("w-full justify-end"):
            ui.button("关闭", on_click=dialog.close).props("flat")

    dialog.open()
