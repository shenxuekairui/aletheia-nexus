"""Bounded category browsing and explicit creation within an authorized library."""

from __future__ import annotations

import inspect

from aletheia_nexus.core.organization import normalize_folder

from .file_delivery import (
    _INTERNAL,
    _is_reparse_point,
    _relative,
)
from .file_delivery import (
    create_library_subfolder as _create_library_subfolder,
)
from .file_delivery import (
    resolve_library_folder as _resolve_library_folder,
)
from .file_delivery import (
    scan_library_folders as _scan_library_folders,
)

__all__ = [
    "_INTERNAL",
    "_is_reparse_point",
    "_relative",
    "choose_library_folder",
    "create_library_subfolder",
    "resolve_library_folder",
    "scan_library_folders",
]


def resolve_library_folder(library, relative, *, must_exist=True):
    return _resolve_library_folder(
        library,
        relative,
        must_exist=must_exist,
        reparse_check=lambda p: _is_reparse_point(p),
    )


def create_library_subfolder(library, parent, name):
    return _create_library_subfolder(
        library, parent, name, reparse_check=lambda p: _is_reparse_point(p)
    )


def scan_library_folders(
    library, *, max_directories=1000, max_depth=24, max_entries=20000
):
    return _scan_library_folders(
        library,
        max_directories=max_directories,
        max_depth=max_depth,
        max_entries=max_entries,
        reparse_check=lambda p: _is_reparse_point(p),
    )


def choose_library_folder(library, on_choose, initial=""):
    """Open a local folder dialog; callback receives a relative str (root='')."""
    from nicegui import run, ui

    from .messages import user_message
    from .ui_common import guard

    with ui.dialog() as dialog, ui.card().classes("w-[850px] max-w-[96vw] an-card"):
        ui.label("选择或新建分类目录").classes("text-xl font-semibold")
        ui.label(f"当前文库：{library.root}").classes("an-muted text-xs break-all")
        status = ui.label("正在读取现有目录；不会读取 PDF 内容…").classes(
            "an-info w-full"
        )
        search = (
            ui.input("查找已有目录").props("clearable outlined dense").classes("w-full")
        )
        relative = ui.input(
            "分类位置（留空为文库根目录）", value=initial or ""
        ).classes("w-full")
        selected_path = ui.label("").classes("text-sm whitespace-pre-wrap break-all")
        state = {"revision": 0, "busy": False, "loaded": {""}}

        def selected(event):
            if event.value is not None:
                relative.set_value(event.value.removeprefix("dir:"))

        tree = ui.tree([], on_select=selected).classes("w-full max-h-72 overflow-auto")
        tree.bind_filter_from(search, "value")
        search.on_value_change(lambda _: tree.expand())
        with ui.row().classes("an-toolbar"):

            def parent():
                path = _relative(relative.value)
                relative.set_value(path.rsplit("/", 1)[0] if "/" in path else "")

            ui.button(
                "上一级目录", icon="drive_folder_upload", on_click=guard(parent)
            ).props("flat")
            ui.button("文库根目录", on_click=lambda: relative.set_value("")).props(
                "flat"
            )
        child = ui.input("新建子目录名称").classes("w-full")
        new_path = ui.label("").classes(
            "an-muted text-sm whitespace-pre-wrap break-all"
        )

        async def deliver(info):
            result = on_choose(info["relative"])
            if inspect.isawaitable(result):
                await result
            dialog.close()

        async def use_existing():
            info = await run.io_bound(resolve_library_folder, library, relative.value)
            await deliver(info)

        async def create():
            state["busy"] = True
            use_button.disable()
            create_button.disable()
            try:
                info = await run.io_bound(
                    create_library_subfolder, library, relative.value, child.value
                )
                await deliver(info)
            finally:
                state["busy"] = False
                await preview()

        with ui.row().classes("an-toolbar"):
            use_button = ui.button(
                "使用选中目录", icon="folder", on_click=guard(use_existing)
            )
            create_button = ui.button(
                "新建子目录并使用", icon="create_new_folder", on_click=guard(create)
            )
            ui.button("取消", on_click=dialog.close).props("flat")
        use_button.disable()
        create_button.disable()

        async def preview():
            state["revision"] += 1
            revision = state["revision"]
            use_button.disable()
            create_button.disable()
            info = None
            selected_path.set_text("正在校验当前目录…")
            new_path.set_text("")
            try:
                info = await run.io_bound(
                    resolve_library_folder, library, relative.value, must_exist=False
                )
                if revision != state["revision"]:
                    return
                if info["exists"] and info["relative"] in state["loaded"]:
                    tree.select("dir:" + info["relative"])
                    pieces = info["relative"].split("/") if info["relative"] else []
                    tree.expand(
                        [
                            "dir:",
                            *(
                                "dir:" + "/".join(pieces[:i])
                                for i in range(1, len(pieces))
                            ),
                        ]
                    )
                else:
                    tree.deselect()
                selected_path.set_text(
                    f"当前选择：{info['relative'] or '文库根目录'}\n{info['path']}"
                )
                if not info["exists"]:
                    selected_path.set_text(
                        selected_path.text + "\n此目录尚不存在；选择操作不会创建目录。"
                    )
                use_button.set_enabled(info["exists"] and not state["busy"])
                new_path.set_text("")
                if child.value:
                    child_name = normalize_folder(child.value)
                    if "/" in child_name:
                        raise ValueError(
                            "子目录名称请填写一级名称；多层分类可逐级创建。"
                        )
                    new_relative = "/".join(
                        filter(None, (info["relative"], child_name))
                    )
                    future = await run.io_bound(
                        resolve_library_folder, library, new_relative, must_exist=False
                    )
                    if revision != state["revision"]:
                        return
                    new_path.set_text(
                        f"新建后路径：{future['relative']}\n{future['path']}"
                        + (
                            "\n该目录已存在，请直接选择。"
                            if future["exists"]
                            else "\n仅点击“新建子目录并使用”才会创建。"
                        )
                    )
                    create_button.set_enabled(
                        info["exists"] and not future["exists"] and not state["busy"]
                    )
            except (ValueError, OSError) as exc:
                if revision == state["revision"]:
                    if info is None:
                        selected_path.set_text("当前路径不能用作分类目录。")
                    new_path.set_text(user_message(exc))

        async def load():
            report = await run.io_bound(scan_library_folders, library)
            state["loaded"] = {item["relative"] for item in report["items"]}
            tree.props["nodes"] = report["nodes"]
            tree.expand(None if search.value else ["dir:"])
            tree.select("dir:" + (initial or ""))
            status.set_text(
                f"显示 {report['count'] - 1} 个分类（含空目录）。选择一个已有目录，或在其下新建子目录。"
            )
            if report["truncated"] or report["warnings"]:
                status.set_text(status.text + "\n" + "\n".join(report["warnings"]))
            await preview()

        relative.on_value_change(guard(preview))
        child.on_value_change(guard(preview))
        ui.timer(0.01, guard(load), once=True)
    dialog.open()
    return dialog
