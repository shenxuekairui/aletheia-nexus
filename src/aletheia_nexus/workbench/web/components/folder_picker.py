"""Bounded category folder picker backed by workbench.file_delivery."""

from __future__ import annotations

from aletheia_nexus.core.organization import normalize_folder
from aletheia_nexus.workbench.file_delivery import (
    create_library_subfolder,
    resolve_library_folder,
    scan_library_folders,
)
from aletheia_nexus.workbench.messages import user_message

from .action_guard import action_guard


def choose_library_folder(library, on_choose, initial: str = ""):
    """Open a bounded category folder browser/creator dialog."""
    from nicegui import run, ui

    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[820px] max-w-[96vw] p-5 gap-3"),
    ):
        ui.label("选择或新建分类目录").classes("text-lg font-semibold")
        ui.label(f"当前文库：{library.root}").classes("an-muted text-xs break-all")
        status = ui.label("正在读取现有目录；不会读取 PDF 内容…").classes(
            "an-info-banner w-full"
        )
        search = (
            ui.input("查找已有目录").props("clearable outlined dense").classes("w-full")
        )
        selected = (
            ui.input("目标分类（留空为文库根目录）", value=initial or "")
            .props("outlined dense")
            .classes("w-full")
        )
        tree_area = ui.column().classes("w-full max-h-64 overflow-y-auto")
        latest_items: list[dict] = []

        async def load_tree():
            report = await run.io_bound(scan_library_folders, library)
            if dialog.is_deleted:
                return
            latest_items[:] = list(report["items"])
            status.set_text(
                f"已发现 {report['count']} 个可用分类目录"
                + (
                    "（已按安全上限截断，可手动输入相对路径）"
                    if report["truncated"]
                    else ""
                )
            )
            render_tree(latest_items)

        def render_tree(items: list[dict]):
            tree_area.clear()
            term = (search.value or "").strip().casefold()
            with tree_area:
                for item in items:
                    rel = item["relative"]
                    label = rel or "文库根目录"
                    if term and term not in label.casefold():
                        continue
                    ui.button(
                        label,
                        icon="folder_special" if not rel else "folder",
                        on_click=lambda r=rel: selected.set_value(r),
                    ).props("flat dense align=left").classes("w-full")

        search.on_value_change(lambda: render_tree(latest_items))

        with ui.row().classes("w-full items-center gap-2"):
            child_name = (
                ui.input("在当前分类下新建一级子目录")
                .props("outlined dense")
                .classes("grow")
            )

            async def create_sub():
                raw = (child_name.value or "").strip()
                if not raw:
                    raise ValueError("请输入子目录名称。")
                normalized = normalize_folder(raw)
                if "/" in normalized:
                    raise ValueError("子目录名称请填写一级名称；多层分类可逐级创建。")
                created = await run.io_bound(
                    create_library_subfolder, library, selected.value or "", normalized
                )
                selected.set_value(created["relative"])
                child_name.set_value("")
                await load_tree()
                ui.notify(f"已创建分类：{created['relative']}", type="positive")

            ui.button(
                "新建子目录",
                icon="create_new_folder",
                on_click=action_guard(create_sub),
            ).props("outline")

        async def confirm():
            try:
                checked = resolve_library_folder(
                    library, selected.value or "", must_exist=True
                )
            except Exception as exc:
                raise ValueError(user_message(exc)) from exc
            dialog.close()
            result = on_choose(checked["relative"])
            if hasattr(result, "__await__"):
                await result

        with ui.row().classes("w-full justify-end gap-2 mt-2"):
            ui.button("取消", on_click=dialog.close).props("flat")
            ui.button("使用此分类", icon="check", on_click=action_guard(confirm)).props(
                "color=primary"
            )

    dialog.open()
    ui.timer(0.05, load_tree, once=True)
    return dialog
