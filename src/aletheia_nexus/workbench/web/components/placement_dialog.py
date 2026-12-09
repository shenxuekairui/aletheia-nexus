"""Batch/single-row placement dialog backed by workbench.acquisition_batch."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aletheia_nexus.workbench.file_delivery import split_tags

from .action_guard import action_guard
from .folder_picker import choose_library_folder


def open_placement_dialog(
    library,
    selected_rows: list[dict[str, Any]],
    on_apply: Callable[[dict[str, Any]], Any],
) -> None:
    """Edit folder_action and tag_action for one or more acquisition preview rows."""
    from nicegui import ui

    if not selected_rows:
        raise ValueError("请先勾选或双击要安排分类与标签的文献行。")

    first = selected_rows[0]
    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[660px] max-w-[95vw] p-5 gap-3"),
    ):
        ui.label(f"安排分类与标签（已选 {len(selected_rows)} 行）").classes(
            "text-lg font-bold"
        )
        ui.label(
            "仅根据当前目录元数据校验目标分类；下载前绝不读取已有 PDF 内容。"
        ).classes("an-info-banner w-full text-xs")

        folder_action = (
            ui.select(
                {
                    "keep": "保持各行当前设置",
                    "inherit": "沿用批次默认分类",
                    "set": "指定分类目录",
                    "root": "放入文库根目录",
                },
                value="set"
                if len(selected_rows) == 1 and first.get("folder")
                else "keep",
                label="物理分类动作",
            )
            .props("outlined dense")
            .classes("w-full")
        )

        with ui.row().classes("w-full items-center gap-2"):
            folder_input = (
                ui.input(
                    "目标分类目录",
                    value=str(first.get("folder") or ""),
                )
                .props("outlined dense")
                .classes("grow")
            )
            ui.button(
                "浏览/新建目录",
                icon="folder_open",
                on_click=lambda: choose_library_folder(
                    library,
                    lambda rel: (
                        folder_input.set_value(rel),
                        folder_action.set_value("set" if rel else "root"),
                    ),
                    initial=folder_input.value or "",
                ),
            ).props("outline dense")

        tag_action = (
            ui.select(
                {
                    "keep": "保持各行当前标签",
                    "inherit": "沿用批次默认标签",
                    "add": "追加以下标签",
                    "remove": "移除以下标签",
                    "replace": "替换为以下标签",
                    "clear": "清空自定义标签",
                },
                value="keep",
                label="标签操作",
            )
            .props("outlined dense")
            .classes("w-full")
        )

        tags_input = (
            ui.input(
                "标签（逗号分隔）",
                value=", ".join(first.get("tags") or [])
                if len(selected_rows) == 1
                else "",
            )
            .props("outlined dense")
            .classes("w-full")
        )

        def apply():
            payload = {
                "selected_ids": [r["id"] for r in selected_rows],
                "folder_action": folder_action.value,
                "folder": (folder_input.value or "").strip(),
                "tag_action": tag_action.value,
                "tags": split_tags(tags_input.value or ""),
            }
            dialog.close()
            res = on_apply(payload)
            if hasattr(res, "__await__"):
                import asyncio

                asyncio.ensure_future(res)

        with ui.row().classes("w-full justify-end gap-2 mt-2"):
            ui.button("取消", on_click=dialog.close).props("flat")
            ui.button("应用安排", icon="check", on_click=action_guard(apply)).props(
                "color=primary"
            )

    dialog.open()
