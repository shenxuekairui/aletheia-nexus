"""Read-only, explicitly navigated source-folder selection for local imports."""

from __future__ import annotations

import inspect
import os
from pathlib import Path

from .file_delivery import (
    _existing_import_path as _base_existing_import_path,
)
from .file_delivery import (
    _windows_drives,
    import_folder_locations,
)
from .file_delivery import (
    initial_import_folder as _base_initial_import_folder,
)
from .file_delivery import (
    list_import_folders as _base_list_import_folders,
)
from .file_delivery import (
    resolve_import_folder as _base_resolve_import_folder,
)
from .ui_folders import _is_reparse_point

__all__ = [
    "_existing_import_path",
    "_is_reparse_point",
    "_windows_drives",
    "choose_import_folder",
    "import_folder_locations",
    "initial_import_folder",
    "list_import_folders",
    "os",
    "resolve_import_folder",
]


def _existing_import_path(value):
    return _base_existing_import_path(
        value, reparse_check=lambda p: _is_reparse_point(p)
    )


def resolve_import_folder(value):
    return _base_resolve_import_folder(
        value, reparse_check=lambda p: _is_reparse_point(p)
    )


def initial_import_folder(initial=""):
    return _base_initial_import_folder(
        initial, reparse_check=lambda p: _is_reparse_point(p)
    )


def list_import_folders(value, *, offset=0, limit=200, max_entries=4000):
    return _base_list_import_folders(
        value,
        offset=offset,
        limit=limit,
        max_entries=max_entries,
        reparse_check=lambda p: _is_reparse_point(p),
    )


def choose_import_folder(on_select, *, initial=""):
    """Open a picker; only an explicit choice delivers an absolute local path."""
    from nicegui import run, ui

    from .ui_common import guard

    if not callable(on_select):
        raise ValueError("选择文件夹后需要一个有效的接收操作。")
    state = {
        "revision": 0,
        "path": "",
        "report": None,
        "history": [],
        "busy": False,
        "closed": False,
        "delivering": False,
    }
    with ui.dialog() as dialog, ui.card().classes("w-[820px] max-w-[96vw] an-card"):
        ui.label("从电脑选择导入来源文件夹").classes("text-xl font-semibold")
        ui.label(
            "点击磁盘或常用位置，进入目标文件夹后，点击“选择当前文件夹”。"
        ).classes("an-muted text-sm")
        with ui.row().classes("an-toolbar w-full flex-wrap"):
            for location in import_folder_locations():
                ui.button(
                    location["label"],
                    icon="folder_open",
                    on_click=guard(lambda p=location["path"]: load(p)),
                ).props("outline dense")
        current = ui.label("正在定位来源文件夹…").classes("text-sm break-all")
        status = ui.label("").classes("an-info w-full text-sm whitespace-pre-wrap")
        with ui.row().classes("an-toolbar"):
            parent = ui.button(
                "上一级文件夹",
                icon="arrow_upward",
                on_click=guard(lambda: load(parent_path())),
            ).props("outline")
            previous = ui.button(
                "上一页",
                icon="chevron_left",
                on_click=guard(
                    lambda: load(
                        state["path"], state["history"][-1], state["history"][:-1]
                    )
                ),
            ).props("flat")
            following = ui.button(
                "更多文件夹",
                icon="chevron_right",
                on_click=guard(
                    lambda: load(
                        state["path"],
                        state["report"]["next_offset"],
                        [*state["history"], state["report"]["offset"]],
                    )
                ),
            ).props("flat")
        folders = ui.column().classes("w-full max-h-80 overflow-auto gap-1")

        def parent_path():
            if state["report"] is not None:
                return state["report"]["parent"]
            if state["path"]:
                path = Path(state["path"])
                return str(path.parent) if path.parent != path else None
            return None

        def controls():
            ready = (
                state["report"] is not None
                and not state["busy"]
                and not state["closed"]
            )
            select.set_enabled(ready and not state["delivering"])
            parent.set_enabled(
                not state["busy"] and not state["closed"] and parent_path() is not None
            )
            previous.set_enabled(ready and bool(state["history"]))
            following.set_enabled(ready and state["report"]["has_more"])

        async def load(path, offset=0, history=None):
            if state["closed"] or not path:
                return
            state["revision"] += 1
            revision = state["revision"]
            state.update(
                busy=True, report=None, path=str(path), history=list(history or [])
            )
            controls()
            current.set_text(f"来源位置：{path}")
            status.set_text("正在读取当前层级的文件夹…")
            folders.clear()
            try:
                report = await run.io_bound(list_import_folders, path, offset=offset)
                if state["closed"] or revision != state["revision"]:
                    return
                state.update(report=report, path=report["path"])
                current.set_text(f"来源位置：{report['path']}")
                status.set_text(
                    f"本页显示 {len(report['items'])} 个文件夹。"
                    + (
                        "还有后续目录项，可点击“更多文件夹”。"
                        if report["has_more"]
                        else ""
                    )
                    + (
                        f"已跳过 {report['skipped']} 个链接或不可读取目录。"
                        if report["skipped"]
                        else ""
                    )
                )
                with folders:
                    if not report["items"]:
                        ui.label(
                            "本页没有子文件夹；可以选择当前文件夹。"
                            if not report["has_more"]
                            else "本页没有子文件夹，可继续查看后续目录项。"
                        ).classes("an-muted")
                    for item in report["items"]:
                        ui.button(
                            item["name"],
                            icon="folder",
                            on_click=guard(lambda p=item["path"]: load(p)),
                        ).props("flat align=left").classes("w-full justify-start")
            except ValueError as exc:
                if not state["closed"] and revision == state["revision"]:
                    status.set_text(str(exc))
            finally:
                if revision == state["revision"]:
                    state["busy"] = False
                    controls()

        async def choose():
            if (
                state["busy"]
                or state["closed"]
                or state["delivering"]
                or state["report"] is None
            ):
                return
            state["delivering"] = True
            revision = state["revision"]
            controls()
            try:
                checked = await run.io_bound(resolve_import_folder, state["path"])
                if state["closed"] or revision != state["revision"]:
                    return
                result = on_select(str(checked))
                if inspect.isawaitable(result):
                    await result
                close()
            finally:
                state["delivering"] = False
                controls()

        def invalidate():
            state["closed"] = True
            state["revision"] += 1
            controls()

        def close():
            invalidate()
            dialog.close()

        with ui.row().classes("an-toolbar w-full justify-end"):
            ui.button("取消", on_click=close).props("flat")
            select = ui.button("选择当前文件夹", icon="check", on_click=guard(choose))
        controls()

        async def start():
            revision = state["revision"]
            info = await run.io_bound(initial_import_folder, initial)
            if state["closed"] or revision != state["revision"]:
                return
            await load(info["path"])
            if (
                info["warning"]
                and not state["closed"]
                and state["revision"] == revision + 1
            ):
                status.set_text(info["warning"] + "\n" + status.text)

        ui.timer(0.01, guard(start), once=True)
        dialog.on("hide", lambda _: invalidate())
    dialog.open()
    return dialog
