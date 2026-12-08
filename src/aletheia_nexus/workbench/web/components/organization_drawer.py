"""Library organization manager: collections, saved filters, tag groups, and tag rename/delete."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aletheia_nexus.workbench.file_delivery import split_tags
from aletheia_nexus.workbench.web.presenters.organization_presenter import (
    OrganizationPresenter,
)

from .action_guard import action_guard


def open_organization_dialog(
    ctx,
    *,
    selected_ids: list[str] | None = None,
    current_filters: dict[str, Any] | None = None,
    on_changed: Callable[[], Any] | None = None,
) -> None:
    """Open modal for collections, saved filters, tag groups, and library-wide tag edits."""
    from nicegui import ui

    presenter = OrganizationPresenter(ctx)

    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[780px] max-w-[96vw] p-5 gap-3"),
    ):
        ui.label("整理固定研究集合、已保存筛选与标签体系").classes("text-lg font-bold")
        with (
            ui.tabs()
            .classes("an-mode-pills")
            .props("dense no-caps inline-label") as tabs
        ):
            t_col = ui.tab("研究集合", icon="bookmarks")
            t_flt = ui.tab("已保存筛选", icon="filter_alt")
            t_grp = ui.tab("标签分组", icon="sell")
            t_tag = ui.tab("全库标签维护", icon="label")

        body = ui.column().classes("w-full gap-3")

        def refresh_all():
            snap = presenter.snapshot()
            body.clear()
            with body:
                with ui.tab_panels(tabs, value=t_col).classes(
                    "w-full bg-transparent p-0"
                ):
                    # Tab 1: Collections
                    with ui.tab_panel(t_col).classes("p-0 flex flex-col gap-3"):
                        col_name = (
                            ui.input("研究集合名称")
                            .props("outlined dense")
                            .classes("w-full")
                        )
                        baseline: dict[str, Any] = {"ids": None}
                        confirm_cb = ui.checkbox(
                            "我已核对成员增减并确认保存修改", value=False
                        ).props("dense")

                        def pick_existing_col(name: str):
                            ids = list(snap["collections"].get(name) or [])
                            baseline["ids"] = list(ids)
                            col_name.set_value(name)
                            ui.notify(
                                f"已载入集合“{name}”（{len(ids)} 条）", type="info"
                            )

                        for cname, cids in sorted(snap["collections"].items()):
                            with ui.row().classes(
                                "w-full items-center justify-between py-1 border-b border-[var(--an-border-subtle)] text-xs"
                            ):
                                ui.label(f"{cname}（{len(cids)} 条来源）").classes(
                                    "font-semibold"
                                )
                                with ui.row().classes("gap-1"):
                                    ui.button(
                                        "载入",
                                        on_click=lambda n=cname: pick_existing_col(n),
                                    ).props("flat dense size=sm")
                                    ui.button(
                                        "删除",
                                        on_click=action_guard(
                                            lambda n=cname: (
                                                presenter.delete_named(
                                                    "collections", n
                                                ),
                                                ui.notify(
                                                    f"已删除集合：{n}", type="positive"
                                                ),
                                                refresh_all(),
                                                on_changed() if on_changed else None,
                                            )
                                        ),
                                    ).props("flat dense size=sm color=negative")

                        ui.label(
                            f"将使用当前传入/勾选的 {len(selected_ids or [])} 条来源保存到上方集合名称。"
                        ).classes("an-muted text-xs")
                        ui.button(
                            "保存研究集合",
                            icon="save",
                            on_click=action_guard(
                                lambda: (
                                    presenter.save_collection(
                                        col_name.value or "",
                                        list(selected_ids or []),
                                        baseline=baseline["ids"],
                                        confirm_changes=bool(confirm_cb.value),
                                    ),
                                    ui.notify("已保存固定研究集合", type="positive"),
                                    refresh_all(),
                                    on_changed() if on_changed else None,
                                )
                            ),
                        ).props("color=primary dense")

                    # Tab 2: Saved Filters
                    with ui.tab_panel(t_flt).classes("p-0 flex flex-col gap-3"):
                        flt_name = (
                            ui.input("筛选预设名称")
                            .props("outlined dense")
                            .classes("w-full")
                        )
                        ui.button(
                            "保存当前文献库筛选条件",
                            icon="bookmark_add",
                            on_click=action_guard(
                                lambda: (
                                    presenter.save_filter(
                                        flt_name.value or "", current_filters or {}
                                    ),
                                    ui.notify("已保存筛选条件", type="positive"),
                                    refresh_all(),
                                    on_changed() if on_changed else None,
                                )
                            ),
                        ).props("color=primary dense")
                        for fname in sorted(snap["filters"]):
                            with ui.row().classes(
                                "w-full items-center justify-between py-1 border-b border-[var(--an-border-subtle)] text-xs"
                            ):
                                ui.label(fname).classes("font-semibold")
                                ui.button(
                                    "删除",
                                    on_click=action_guard(
                                        lambda n=fname: (
                                            presenter.delete_named("filters", n),
                                            ui.notify(
                                                f"已删除筛选：{n}", type="positive"
                                            ),
                                            refresh_all(),
                                            on_changed() if on_changed else None,
                                        )
                                    ),
                                ).props("flat dense size=sm color=negative")

                    # Tab 3: Tag groups
                    with ui.tab_panel(t_grp).classes("p-0 flex flex-col gap-3"):
                        grp_name = (
                            ui.input("标签分组名称")
                            .props("outlined dense")
                            .classes("w-full")
                        )
                        grp_tags = (
                            ui.input("包含标签（逗号分隔）")
                            .props("outlined dense")
                            .classes("w-full")
                        )
                        ui.button(
                            "保存标签分组",
                            icon="save",
                            on_click=action_guard(
                                lambda: (
                                    presenter.save_tag_group(
                                        grp_name.value or "",
                                        split_tags(grp_tags.value or ""),
                                    ),
                                    ui.notify("已保存标签分组", type="positive"),
                                    refresh_all(),
                                    on_changed() if on_changed else None,
                                )
                            ),
                        ).props("color=primary dense")
                        for gname, gtags in sorted(snap["tag_groups"].items()):
                            with ui.row().classes(
                                "w-full items-center justify-between py-1 border-b border-[var(--an-border-subtle)] text-xs"
                            ):
                                ui.label(f"{gname} · {', '.join(gtags)}").classes(
                                    "font-semibold"
                                )
                                ui.button(
                                    "删除",
                                    on_click=action_guard(
                                        lambda n=gname: (
                                            presenter.delete_named("tag_groups", n),
                                            ui.notify(
                                                f"已删除标签分组：{n}", type="positive"
                                            ),
                                            refresh_all(),
                                            on_changed() if on_changed else None,
                                        )
                                    ),
                                ).props("flat dense size=sm color=negative")

                    # Tab 4: Library tag rename / delete
                    with ui.tab_panel(t_tag).classes("p-0 flex flex-col gap-3"):
                        old_tag = (
                            ui.select(
                                snap["all_tags"],
                                label="选择现有标签",
                            )
                            .props("outlined dense")
                            .classes("w-full")
                        )
                        new_tag = (
                            ui.input("重命名为")
                            .props("outlined dense")
                            .classes("w-full")
                        )
                        with ui.row().classes("gap-2"):
                            ui.button(
                                "文库级重命名标签",
                                icon="drive_file_rename_outline",
                                on_click=action_guard(
                                    lambda: (
                                        presenter.rename_tag(
                                            old_tag.value or "", new_tag.value or ""
                                        ),
                                        ui.notify(
                                            "已完成文库级标签重命名", type="positive"
                                        ),
                                        refresh_all(),
                                        on_changed() if on_changed else None,
                                    )
                                ),
                            ).props("outline dense color=primary")
                            ui.button(
                                "从全库移除此标签",
                                icon="delete",
                                on_click=action_guard(
                                    lambda: (
                                        presenter.delete_tag(old_tag.value or ""),
                                        ui.notify("已移除标签", type="positive"),
                                        refresh_all(),
                                        on_changed() if on_changed else None,
                                    )
                                ),
                            ).props("flat dense color=negative")

        refresh_all()
        with ui.row().classes("w-full justify-end mt-2"):
            ui.button("关闭", on_click=dialog.close).props("flat")

    dialog.open()
