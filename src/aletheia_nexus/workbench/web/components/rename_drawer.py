"""Atomic rename & category move preview drawer with form-drift protection."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aletheia_nexus.workbench.web.presenters.rename_presenter import RenamePresenter

from .action_guard import action_guard
from .folder_picker import choose_library_folder


def open_rename_dialog(
    ctx,
    selected_ids: list[str],
    *,
    on_submitted: Callable[[dict[str, Any]], Any] | None = None,
) -> None:
    """Open naming template, conflict preview, and atomic disk rename/move modal."""
    from nicegui import ui

    if not selected_ids:
        raise ValueError("请先在文献库勾选中需要改名或移动目录的文献。")

    presenter = RenamePresenter(ctx)
    templates = presenter.saved_templates()
    naming_defaults = ctx.settings.get("naming") or {}
    default_tpl = str(
        naming_defaults.get("template") or "{year}-{first_author}-{title_zh}"
    )

    state: dict[str, Any] = {
        "preview_bundle": None,
        "move_mode": "keep",
        "folder": "",
    }

    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[860px] max-w-[96vw] p-5 gap-3"),
    ):
        ui.label(f"科研命名与物理分类移动（已选 {len(selected_ids)} 篇）").classes(
            "text-lg font-bold"
        )
        ui.label(
            "正文位于所属分类根目录，关联 SI 随正文迁入同分类唯一共享 SI/；必须先预览无冲突后再真实提交原子事务。"
        ).classes("an-info-banner w-full text-xs")

        with ui.row().classes("w-full gap-2 items-center flex-wrap"):
            if templates:
                ui.select(
                    list(templates.keys()),
                    label="套用命名模板",
                    on_change=lambda e: tpl_input.set_value(
                        templates.get(e.value) or default_tpl
                    ),
                ).props("outlined dense").classes("w-48")
            tpl_input = (
                ui.input("命名模板", value=default_tpl)
                .props("outlined dense")
                .classes("grow")
            )

        with ui.row().classes("w-full gap-3 items-center flex-wrap"):
            move_sel = (
                ui.select(
                    {
                        "keep": "保持各篇当前物理分类",
                        "folder": "移动到指定分类目录",
                        "root": "全部移回文库根目录",
                    },
                    value="keep",
                    label="物理目录迁移策略",
                )
                .props("outlined dense")
                .classes("w-56")
            )
            folder_input = (
                ui.input("目标分类目录").props("outlined dense").classes("w-56")
            )
            ui.button(
                "选目录",
                icon="folder_open",
                on_click=lambda: choose_library_folder(
                    ctx.library,
                    lambda rel: (
                        folder_input.set_value(rel),
                        move_sel.set_value("folder" if rel else "root"),
                    ),
                ),
            ).props("outline dense")
            missing_sel = (
                ui.select(
                    {"fallback": "缺中文译名时回退原题", "skip": "缺译名则跳过此篇"},
                    value="fallback",
                    label="缺中文译名策略",
                )
                .props("outlined dense")
                .classes("w-52")
            )

        preview_area = ui.column().classes("w-full gap-2 max-h-72 overflow-y-auto")

        def current_sig() -> str:
            mm = move_sel.value
            return presenter.form_signature(
                selected_ids,
                tpl_input.value or default_tpl,
                folder=(folder_input.value or "").strip() if mm == "folder" else None,
                move_to_root=(mm == "root"),
                missing_translation=missing_sel.value or "fallback",
            )

        def generate_preview():
            mm = move_sel.value
            bundle = presenter.build_preview(
                selected_ids,
                tpl_input.value or default_tpl,
                folder=(folder_input.value or "").strip() if mm == "folder" else None,
                move_to_root=(mm == "root"),
                missing_translation=missing_sel.value or "fallback",
            )
            state["preview_bundle"] = bundle
            prev = bundle["preview"]
            preview_area.clear()
            with preview_area:
                if prev.get("conflicts"):
                    for c in prev["conflicts"]:
                        ui.label(f"命名冲突：{c}").classes(
                            "an-warn-banner w-full text-xs"
                        )
                for row in prev.get("rows") or []:
                    with ui.row().classes(
                        "w-full items-center justify-between gap-2 py-1.5 px-2 border-b border-[var(--an-border-subtle)] text-xs"
                    ):
                        with ui.column().classes("gap-0 min-w-0 flex-1"):
                            ui.label(
                                f"{row.get('current') or row.get('source')}  →  {row.get('target')}"
                            ).classes("font-mono text-[11px] break-all")
                            if row.get("attachments"):
                                ui.label(
                                    f"联动迁移 SI：{len(row['attachments'])} 份（至同分类共享 SI/）"
                                ).classes("an-muted text-[11px]")
                        if row.get("status"):
                            ui.label(str(row["status"])).classes(
                                "an-status-chip tone-neutral"
                            )

        def submit():
            if state["preview_bundle"] is None:
                raise ValueError("请先点击“生成路径预览”核对目标文件名与冲突。")
            job = presenter.execute_rename_job(
                state["preview_bundle"],
                current_signature=current_sig(),
            )
            dialog.close()
            ui.notify(
                "已提交原子改名与移动事务，可在任务中心核对并支持回滚", type="positive"
            )
            if on_submitted is not None:
                on_submitted(job)

        with ui.row().classes("w-full justify-between items-center pt-2"):
            ui.button(
                "生成路径预览",
                icon="preview",
                on_click=action_guard(generate_preview),
            ).props("outline color=primary")
            with ui.row().classes("gap-2"):
                ui.button("取消", on_click=dialog.close).props("flat")
                ui.button(
                    "确认执行磁盘改名与移动",
                    icon="drive_file_move",
                    on_click=action_guard(submit),
                ).props("color=primary")

    dialog.open()
