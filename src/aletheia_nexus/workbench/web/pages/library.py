"""Benchmark page 2: /library compact workbench with filter tree and AG Grid."""

from __future__ import annotations

import uuid
from pathlib import Path
from urllib.parse import quote

from aletheia_nexus.workbench.file_delivery import split_tags
from aletheia_nexus.workbench.web.components.action_guard import action_guard
from aletheia_nexus.workbench.web.components.ag_table import (
    create_ag_table,
    read_edited_grid,
)
from aletheia_nexus.workbench.web.components.organization_drawer import (
    open_organization_dialog,
)
from aletheia_nexus.workbench.web.components.parse_dialog import open_parse_dialog
from aletheia_nexus.workbench.web.components.rename_drawer import open_rename_dialog
from aletheia_nexus.workbench.web.components.status_chip import status_chip
from aletheia_nexus.workbench.web.components.translation_dialog import (
    open_translation_dialog,
)
from aletheia_nexus.workbench.web.copy import LIBRARY_COPY
from aletheia_nexus.workbench.web.presenters.library_presenter import (
    LibraryPresenter,
    marked_library_ids,
)


def render_library_page(app_ctx, query_params=None) -> None:
    """Render the compact-density Library table, collapsible filter tree, and details drawer."""
    from nicegui import run, ui

    presenter = LibraryPresenter(app_ctx.lease)
    initial = presenter.parse_query_params(query_params or {})
    state = {
        "filters": {
            "query": initial["query"],
            "folder": initial["folder"],
            "tags": list(initial["tags"]),
            "tag_mode": initial["tag_mode"],
            "collection": initial["collection"],
            "parsed": initial["parsed"],
            "untranslated": initial["untranslated"],
        },
        "view_name": initial["view"],
        "source_view": initial["source_view"],
        "tree_open": True,
        "result": None,
        "grid": None,
        "grid_rows": [],
        "visible_groups": [],
    }

    shell_container = ui.element("div").classes("an-library-shell w-full")

    def sync_url():
        qs = presenter.serialize_query_params(
            state["filters"],
            view=state["view_name"],
            source_view=state["source_view"],
        )
        ui.run_javascript(f"history.replaceState(null, '', '/library{qs}');")

    def open_details_drawer(paper_id: str):
        details = presenter.paper_details(paper_id)
        if not details:
            raise ValueError("未找到该文献记录，请刷新文献库后重试。")
        with ui.dialog() as dialog, ui.card().classes("w-[760px] max-w-[96vw] an-card p-5 gap-3"):
            ui.label(details["display_title"]).classes("text-lg font-bold")
            with ui.row().classes("gap-2 flex-wrap"):
                status_chip("source", details["source_spec"].code)
                status_chip("parse", details["parse_spec"].code)
                status_chip(
                    "supplement",
                    details["si_spec"].code,
                    custom_label=f"{len(details.get('attachments', []))} 份"
                    if details.get("attachments")
                    else "暂无",
                )
            ui.label(f"原题：{details.get('title_original') or '—'}").classes("text-xs an-muted")
            ui.label(f"磁盘路径：{details.get('pdf_path')}").classes("text-xs an-muted break-all")
            ui.label(
                f"分类：{details.get('folder') or '文库根目录'} · 标签：{', '.join(details.get('tags', [])) or '无'}"
            ).classes("text-sm")

            with ui.expansion("编辑名称、人工译名、标签与阅读状态", icon="edit").classes("w-full"):
                custom_in = ui.input("自定义显示名", value=str(details.get("custom_name") or "")).props("outlined dense").classes("w-full")
                zh_in = ui.input("中文标题", value=str(details.get("title_zh") or "")).props("outlined dense").classes("w-full")
                zh_confirm = ui.checkbox("标记中文译名为“人工已确认”", value=bool((details.get("translation") or {}).get("confirmed", True))).props("dense")
                tags_in = ui.input("标签（逗号分隔）", value=", ".join(details.get("tags") or [])).props("outlined dense").classes("w-full")
                reading_sel = ui.select(
                    {"unread": "未读", "reading": "在读", "read": "已精读", "skipped": "略读"},
                    value=str(details.get("reading_status") or "unread"),
                    label="阅读状态",
                ).props("outlined dense").classes("w-48")

                def save_meta():
                    app_ctx.lease.library.update_metadata(
                        paper_id,
                        custom_name=custom_in.value or "",
                        reading_status=reading_sel.value,
                    )
                    if (zh_in.value or "").strip():
                        app_ctx.lease.translation.edit(
                            paper_id, zh_in.value.strip(), confirmed=bool(zh_confirm.value)
                        )
                    old_tags = set(details.get("tags") or [])
                    new_tags = set(split_tags(tags_in.value or ""))
                    if new_tags != old_tags:
                        app_ctx.lease.library.update_tags(
                            [paper_id],
                            add=sorted(new_tags - old_tags),
                            remove=sorted(old_tags - new_tags),
                        )
                    ui.notify("已保存文献元数据与人工译名", type="positive")
                    dialog.close()
                    ui.timer(0.01, action_guard(lambda: refresh_data(update_url=False)), once=True)

                ui.button("保存详情修改", icon="save", on_click=action_guard(save_meta)).props("color=primary dense")

            with ui.expansion("导入关联 SI / 附件（存入同分类共享 SI/）", icon="attach_file").classes("w-full"):
                att_role = ui.select(
                    {
                        "SUPPLEMENT": "补充材料（SUPPLEMENT）",
                        "DATA": "配套数据（DATA）",
                        "CODE": "脚本与代码（CODE）",
                        "CORRECTION": "勘误（CORRECTION）",
                        "OTHER": "其他附件（OTHER）",
                    },
                    value="SUPPLEMENT",
                    label="附件角色",
                ).props("outlined dense").classes("w-60")
                att_title = ui.input("附件备注名称（可选）").props("outlined dense").classes("w-full")

                def on_att_upload(e):
                    staging = Path(app_ctx.raw_context.workspace) / "uploads" / uuid.uuid4().hex
                    staging.mkdir(parents=True, exist_ok=True)
                    dest = staging / (Path(e.name).name or "supplement.bin")
                    e.content.seek(0)
                    dest.write_bytes(e.content.read())
                    app_ctx.lease.library.import_attachment(
                        paper_id,
                        dest,
                        role=att_role.value or "SUPPLEMENT",
                        title=(att_title.value or "").strip() or None,
                    )
                    ui.notify("已校验并关联附件至共享 SI/ 目录", type="positive")
                    dialog.close()
                    ui.timer(0.01, action_guard(lambda: refresh_data(update_url=False)), once=True)

                ui.upload(
                    label="选择附件（支持 .pdf/.zip/.tar.gz/.csv 等）",
                    auto_upload=True,
                    on_upload=action_guard(on_att_upload),
                ).classes("w-full")

            if details.get("attachments"):
                ui.label("关联 SI / 附件（同分类共享 SI/）").classes("font-semibold text-sm mt-2")
                for att in details["attachments"]:
                    with ui.row().classes("w-full items-center justify-between py-1"):
                        ui.label(f"{att.get('role')} · {att.get('filename') or att.get('path')}").classes(
                            "text-xs truncate grow"
                        )
                        try:
                            href = app_ctx.files.register(att["path"])
                            ui.link("打开文件", href, new_tab=True).classes("text-xs")
                        except ValueError:
                            ui.label("文件待核对").classes("text-xs an-muted")
            with ui.row().classes("w-full justify-between items-center mt-2"):
                with ui.row().classes("gap-2"):
                    ui.button(
                        "加入选材篮",
                        icon="playlist_add",
                        on_click=action_guard(
                            lambda: (
                                app_ctx.basket.set_ids([paper_id], mode="add"),
                                ui.notify("已加入选材篮", type="positive"),
                            )
                        ),
                    ).props("outline")
                    try:
                        pdf_href = app_ctx.files.register(details["pdf_path"])
                        ui.link("在新标签页打开正文 PDF", pdf_href, new_tab=True)
                    except ValueError:
                        pass
                ui.button("关闭", on_click=dialog.close).props("flat")
        dialog.open()

    async def refresh_data(*, update_url: bool = True):
        requested = {
            **state["filters"],
            "tags": list(state["filters"]["tags"]),
        }
        requested_view = state["view_name"]
        requested_source = state["source_view"]
        result = await run.io_bound(
            lambda: presenter.query(
                requested,
                source_view=requested_source,
                view_name=requested_view,
            )
        )
        if state["filters"] != requested or state["source_view"] != requested_source:
            return
        state["result"] = result
        state["grid_rows"] = result["grid_rows"]
        state["visible_groups"] = result["visible_groups"]
        if update_url:
            sync_url()
        render_shell()

    def apply_filter(**updates):
        state["filters"].update(updates)
        ui.timer(0.01, action_guard(refresh_data), once=True)

    def clear_filters():
        state["filters"] = {
            "query": "",
            "folder": None,
            "tags": [],
            "tag_mode": "AND",
            "collection": None,
            "parsed": None,
            "untranslated": False,
        }
        ui.timer(0.01, action_guard(refresh_data), once=True)

    async def selected_member_ids() -> list[str]:
        if state["grid"] is None:
            raise ValueError("当前文献表格尚未就绪。")
        rows = await state["grid"].get_selected_rows()
        return marked_library_ids(rows, state["visible_groups"])

    async def add_checked_to_basket():
        ids = await selected_member_ids()
        summary = app_ctx.basket.set_ids(ids, mode="add")
        ui.notify(f"已将勾选的 {len(ids)} 条来源加入选材篮（当前共 {len(summary)} 条）", type="positive")

    async def add_all_filtered_to_basket():
        all_ids = [
            member
            for grp in state["visible_groups"]
            for member in grp.get("member_ids", [grp["id"]])
        ]
        if not all_ids:
            raise ValueError("当前筛选结果为空，没有可加入的文献。")
        app_ctx.basket.set_ids(all_ids, mode="add")
        ui.notify(
            f"已将当前筛选全部 {len(all_ids)} 条来源（跨页）加入选材篮",
            type="positive",
        )

    async def select_current_page():
        if state["grid"] is not None:
            await state["grid"].run_grid_method("selectAll", "currentPage")

    async def persist_grid_columns():
        if state["grid"] is None:
            return
        col_state = await state["grid"].run_grid_method("getColumnState")
        if col_state:
            presenter.save_view_columns(
                state["result"]["view_name"], col_state
            )

    def render_shell():
        result = state["result"]
        if result is None:
            return
        tree = result["tree"]
        counts = result["counts"]
        shell_container.clear()
        if state["tree_open"]:
            shell_container.classes(remove="is-tree-collapsed")
        else:
            shell_container.classes("is-tree-collapsed")

        with shell_container:
            if state["tree_open"]:
                with ui.card().classes("an-card an-filter-tree"):
                    with ui.row().classes("w-full items-center justify-between"):
                        ui.label("筛选树").classes("text-sm font-bold")
                        ui.button(
                            "清空",
                            on_click=action_guard(clear_filters),
                        ).props("flat dense size=sm")
                    all_cls = "an-filter-item" + (
                        " is-selected"
                        if not state["filters"]["folder"]
                        and not state["filters"]["collection"]
                        and not state["filters"]["tags"]
                        and not state["filters"]["parsed"]
                        and not state["filters"]["query"]
                        and not state["filters"]["untranslated"]
                        else ""
                    )
                    with ui.element("button").classes(all_cls).on("click", action_guard(clear_filters)):
                        ui.label(LIBRARY_COPY["tree_all"])
                        ui.label(str(tree["all_count"])).classes("an-muted text-xs")

                    ui.label(LIBRARY_COPY["tree_folders"]).classes("an-muted text-xs font-semibold mt-2")
                    for folder in tree["folders"]:
                        sel = state["filters"]["folder"] == folder["value"] and folder["value"] != ""
                        cls = "an-filter-item" + (" is-selected" if sel else "")
                        with ui.element("button").classes(cls).on(
                            "click",
                            action_guard(
                                lambda v=folder["value"]: apply_filter(
                                    folder=None if not v else v, collection=None
                                )
                            ),
                        ):
                            ui.label(folder["name"]).classes("truncate")
                            ui.label(str(folder["count"])).classes("an-muted text-xs")

                    if tree["collections"]:
                        ui.label(LIBRARY_COPY["tree_collections"]).classes("an-muted text-xs font-semibold mt-2")
                        for col in tree["collections"]:
                            sel = state["filters"]["collection"] == col["name"]
                            cls = "an-filter-item" + (" is-selected" if sel else "")
                            with ui.element("button").classes(cls).on(
                                "click",
                                action_guard(
                                    lambda n=col["name"]: apply_filter(
                                        collection=None if state["filters"]["collection"] == n else n
                                    )
                                ),
                            ):
                                ui.label(col["name"]).classes("truncate")
                                ui.label(str(col["count"])).classes("an-muted text-xs")

                    if tree["tag_groups"]:
                        ui.label(LIBRARY_COPY["tree_tag_groups"]).classes("an-muted text-xs font-semibold mt-2")
                        for grp in tree["tag_groups"]:
                            with ui.element("button").classes("an-filter-item").on(
                                "click",
                                action_guard(
                                    lambda tags=grp["tags"]: apply_filter(tags=list(tags), tag_mode="OR")
                                ),
                            ):
                                ui.label(grp["name"]).classes("truncate")
                                ui.label(str(len(grp["tags"]))).classes("an-muted text-xs")

                    if tree["saved_filters"]:
                        ui.label(LIBRARY_COPY["tree_saved_filters"]).classes("an-muted text-xs font-semibold mt-2")
                        for sf in tree["saved_filters"]:
                            with ui.element("button").classes("an-filter-item").on(
                                "click",
                                action_guard(
                                    lambda rules=sf["rules"]: apply_filter(
                                        query=rules.get("query") or "",
                                        folder=rules.get("folder"),
                                        tags=list(rules.get("tags") or ()),
                                        tag_mode=rules.get("tag_mode") or "AND",
                                        collection=rules.get("collection"),
                                        parsed=rules.get("parsed"),
                                        untranslated=bool(rules.get("untranslated")),
                                    )
                                ),
                            ):
                                ui.label(sf["name"]).classes("truncate")

            # Main right workbench column
            with ui.column().classes("w-full min-w-0 gap-3"):
                # Header + quick search/filter toolbar
                with ui.card().classes("an-card w-full p-3 gap-2"):
                    with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                        with ui.row().classes("items-center gap-2"):
                            ui.button(
                                icon="filter_list",
                                on_click=lambda: (
                                    state.update(tree_open=not state["tree_open"]),
                                    render_shell(),
                                ),
                            ).props("flat dense").tooltip("展开/收起筛选树")
                            ui.label(LIBRARY_COPY["heading"]).classes("text-base font-bold")
                            ui.label(
                                f"命中 {counts['matched_papers']} 篇论文 / {counts['matched_sources']} 条来源（库总 {counts['total_sources']}）"
                            ).classes("an-muted text-xs")
                        with ui.row().classes("items-center gap-2"):
                            ui.button(
                                "获取 / 导入",
                                icon="cloud_download",
                                on_click=lambda: ui.navigate.to("/acquire"),
                            ).props("color=primary dense")
                    with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                            q_input = (
                                ui.input(
                                    placeholder="搜索题名、DOI、作者、期刊…",
                                    value=state["filters"]["query"],
                                )
                                .props("outlined dense clearable")
                                .classes("w-60")
                            )
                            q_input.on(
                                "keydown.enter",
                                action_guard(lambda: apply_filter(query=q_input.value or "")),
                            )
                            (
                                ui.select(
                                    {
                                        "": "全部解析状态",
                                        "ANY_PARSED": "已解析 / 部分完成",
                                        "PARSED": "仅已解析",
                                        "PARTIAL": "部分完成",
                                        "NOT_PARSED": "未解析 / 失败",
                                    },
                                    value=state["filters"]["parsed"] or "",
                                    label="解析状态",
                                    on_change=action_guard(
                                        lambda e: apply_filter(parsed=e.value or None)
                                    ),
                                )
                                .props("outlined dense")
                                .classes("w-40")
                            )
                            view_options = list(dict.fromkeys(["默认视图", *result["views"].keys()]))
                            ui.select(
                                view_options,
                                value=result["view_name"] if result["view_name"] in view_options else "默认视图",
                                label="视图",
                                on_change=action_guard(
                                    lambda e: (
                                        state.update(view_name=e.value),
                                        app_ctx.lease.settings.set("active_view", e.value),
                                        ui.timer(0.01, action_guard(refresh_data), once=True),
                                    )
                                ),
                            ).props("outlined dense").classes("w-36")
                            ui.checkbox(
                                "按来源逐条",
                                value=state["source_view"],
                                on_change=action_guard(
                                    lambda e: (
                                        state.update(source_view=bool(e.value)),
                                        ui.timer(0.01, action_guard(refresh_data), once=True),
                                    )
                                ),
                            ).props("dense")

                    # Selection & batch action bar
                    with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap pt-1 border-t border-[var(--an-border-subtle)]"):
                        with ui.row().classes("items-center gap-2 flex-wrap"):
                            ui.button(
                                "全选当前页",
                                icon="select_all",
                                on_click=action_guard(select_current_page),
                            ).props("flat dense")
                            ui.button(
                                "勾选加入选材篮",
                                icon="playlist_add",
                                on_click=action_guard(add_checked_to_basket),
                            ).props("outline dense color=primary")
                            ui.button(
                                "加入全部筛选结果",
                                icon="library_add_check",
                                on_click=action_guard(add_all_filtered_to_basket),
                            ).props("outline dense")
                            ui.button(
                                "检索已勾选",
                                icon="manage_search",
                                on_click=action_guard(
                                    lambda: _send_to_search(selected_member_ids)
                                ),
                            ).props("flat dense")
                            ui.button(
                                "中文标题",
                                icon="translate",
                                on_click=action_guard(_open_batch_translation),
                            ).props("flat dense")
                            ui.button(
                                "改名/移目录",
                                icon="drive_file_move",
                                on_click=action_guard(_open_batch_rename),
                            ).props("flat dense")
                            ui.button(
                                "本地解析/版本",
                                icon="article",
                                on_click=action_guard(_open_batch_parse),
                            ).props("flat dense")
                            ui.button(
                                "整理集合/标签",
                                icon="bookmarks",
                                on_click=action_guard(_open_org_manager),
                            ).props("flat dense")
                        with ui.row().classes("items-center gap-2"):
                            ui.label(LIBRARY_COPY["selection_note"]).classes("an-muted text-xs")

                if result["warnings"]:
                    ui.label(f"索引提示：{result['warnings'][0]}").classes("an-warn-banner w-full")

                if not result["grid_rows"]:
                    with ui.card().classes("an-card w-full p-8 items-center text-center gap-2"):
                        ui.label(LIBRARY_COPY["empty_title"]).classes("text-base font-semibold")
                        ui.label(LIBRARY_COPY["empty_hint"]).classes("an-muted text-sm")
                        with ui.row().classes("gap-2 mt-2"):
                            ui.button("清空筛选", on_click=action_guard(clear_filters)).props("outline")
                            ui.button(
                                "前往获取论文",
                                on_click=lambda: ui.navigate.to("/acquire"),
                            ).props("color=primary")
                else:
                    grid = create_ag_table(
                        {
                            "columnDefs": result["column_defs"],
                            "rowData": result["grid_rows"],
                            "rowSelection": "multiple",
                            "suppressRowClickSelection": True,
                            "pagination": True,
                            "paginationPageSize": 50,
                            ":getRowId": "(params) => params.data._view_row_key",
                        }
                    )
                    state["grid"] = grid
                    grid.on(
                        "cellDoubleClicked",
                        action_guard(
                            lambda e: open_details_drawer(e.args["data"]["id"])
                            if e.args and e.args.get("data")
                            else None
                        ),
                    )
                    for ev in ("columnResized", "columnMoved", "sortChanged"):
                        grid.on(ev, action_guard(persist_grid_columns))

                # Keep unused import referenced cleanly for Phase 4 grid edits
                _ = read_edited_grid

    async def _send_to_search(get_ids):
        ids = await get_ids()
        app_ctx.drafts.save("search_handoff", {"ids": ids})
        ui.navigate.to("/search?scope=handoff&ids=" + quote(",".join(ids)))

    async def _open_batch_translation():
        ids = await selected_member_ids()
        open_translation_dialog(
            app_ctx.lease,
            ids,
            on_done=lambda: ui.timer(
                0.01, action_guard(lambda: refresh_data(update_url=False)), once=True
            ),
        )

    async def _open_batch_rename():
        ids = await selected_member_ids()
        open_rename_dialog(
            app_ctx.lease,
            ids,
            on_submitted=lambda _: ui.navigate.to("/tasks"),
        )

    async def _open_batch_parse():
        if state["grid"] is None:
            raise ValueError("当前文献表格尚未就绪。")
        rows = await state["grid"].get_selected_rows()
        if not rows:
            raise ValueError("请先在文献列表左侧勾选要解析的论文。")
        open_parse_dialog(
            app_ctx.lease,
            rows,
            on_submitted=lambda _: ui.navigate.to("/tasks"),
        )

    async def _open_org_manager():
        ids: list[str] = []
        if state["grid"] is not None:
            rows = await state["grid"].get_selected_rows()
            if rows:
                ids = marked_library_ids(rows, state["visible_groups"])
        open_organization_dialog(
            app_ctx.lease,
            selected_ids=ids,
            current_filters=state["filters"],
            on_changed=lambda: ui.timer(
                0.01, action_guard(lambda: refresh_data(update_url=False)), once=True
            ),
        )

    ui.timer(0.01, action_guard(lambda: refresh_data(update_url=False)), once=True)
