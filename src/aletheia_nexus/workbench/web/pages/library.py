"""Benchmark page 2: /library compact workbench with filter tree and AG Grid."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import quote

from aletheia_nexus.workbench.defaults import resolve_browser_profile_selector
from aletheia_nexus.workbench.file_delivery import split_tags
from aletheia_nexus.workbench.web.components.action_guard import (
    action_guard,
    read_upload_event,
    remove_staged_dir_safely,
    stage_upload_bytes,
)
from aletheia_nexus.workbench.web.components.ag_table import (
    SELECTION_COLUMN,
    create_ag_table,
    read_edited_grid,
)
from aletheia_nexus.workbench.web.components.organization_drawer import (
    open_organization_dialog,
)
from aletheia_nexus.workbench.web.components.parse_dialog import open_parse_dialog
from aletheia_nexus.workbench.web.components.rename_drawer import open_rename_dialog
from aletheia_nexus.workbench.web.components.si_inventory_panel import (
    render_si_inventory_panel,
)
from aletheia_nexus.workbench.web.components.status_chip import status_chip
from aletheia_nexus.workbench.web.components.translation_dialog import (
    open_translation_dialog,
)
from aletheia_nexus.workbench.web.copy import LIBRARY_COPY
from aletheia_nexus.workbench.web.presenters.library_presenter import (
    LibraryPresenter,
    marked_library_ids,
    prune_scoped_selection_for_keys,
    resolve_selected_member_ids,
    resolve_selected_rows,
)

MAX_ATTACHMENT_UPLOAD_BYTES = 200 * 1024 * 1024


def resolve_library_reacquire_si_policy(acq_params: dict | None) -> dict:
    """Resolve explicit browser permission, policy notice, and profile options for /library SI re-fetch."""
    params = dict(acq_params) if isinstance(acq_params, dict) else {}
    public_only = bool(params.get("public_only", False))
    browser_enabled = bool(params.get("browser_enabled", False))
    profile_info = resolve_browser_profile_selector(params)
    browser_allowed = bool(profile_info.get("browser_allowed"))
    valid = bool(profile_info.get("valid", True))
    saved_profile = profile_info.get("saved_profile")
    warnings = [str(w) for w in (profile_info.get("warnings") or []) if w]

    if not browser_allowed:
        if public_only:
            policy_notice = (
                "当前策略为「仅使用公开来源」：受控浏览器已禁用，"
                "本次补抓仅使用公开 OA 与公开补充材料通道，不会启动任何浏览器会话。"
            )
        else:
            policy_notice = (
                "当前策略未开启「允许使用 AN 受控浏览器」："
                "本次补抓仅使用公开 OA 与公开补充材料通道，不会启动任何浏览器会话。"
            )
        saved_profile_notice = (
            f"已保存的默认会话名称「{saved_profile.strip()}」仅作配置保留，当前策略下不会启用。"
            if isinstance(saved_profile, str) and saved_profile.strip()
            else None
        )
        return {
            "public_only": public_only,
            "browser_enabled": browser_enabled,
            "browser_allowed": False,
            "valid": valid,
            "profiles": {},
            "available_profiles": dict(profile_info.get("available_profiles") or {}),
            "selected": None,
            "saved_profile": saved_profile,
            "warnings": warnings,
            "policy_notice": policy_notice,
            "saved_profile_notice": saved_profile_notice,
        }

    profiles = dict(profile_info.get("profiles") or {})
    selected = profile_info.get("selected")
    if valid:
        policy_notice = (
            "当前策略允许受控浏览器回退：优先使用公开 OA/SI 通道，"
            "仅在遇到机构登录或挑战验证时使用所选浏览器会话。"
        )
    else:
        policy_notice = (
            "当前策略允许受控浏览器回退，但已配置的浏览器会话无效或不可用，"
            "不会静默回退到其他会话；请重新选择有效会话或修正配置。"
        )
        if not warnings:
            warnings.append(
                "当前配置的浏览器会话无效或不可用，不会静默回退到其他会话，请检查或重新选择。"
            )
    return {
        "public_only": public_only,
        "browser_enabled": browser_enabled,
        "browser_allowed": True,
        "valid": valid,
        "profiles": profiles,
        "available_profiles": dict(profile_info.get("available_profiles") or {}),
        "selected": selected,
        "saved_profile": saved_profile,
        "warnings": warnings,
        "policy_notice": policy_notice,
        "saved_profile_notice": None,
    }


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
        "expanded_folders": (
            {
                "/".join(parts[:depth])
                for parts in (
                    [
                        p.strip()
                        for p in str(initial["folder"] or "")
                        .replace("\\", "/")
                        .split("/")
                        if p.strip()
                    ],
                )
                for depth in range(1, len(parts))
            }
            if initial["folder"]
            else set()
        ),
        "inspected_id": None,
        "pending_paper_id": initial.get("paper"),
        "paper_cleared_once": False,
        "locate_row_key": None,
        "selected_rows": [],
        "scoped_member_ids_by_row_key": {},
        "applying_scoped_selection": False,
        "result": None,
        "grid": None,
        "grid_rows": [],
        "visible_groups": [],
    }

    header_row = ui.element("div").classes("an-page-header w-full")
    shell_container = ui.element("div").classes("an-library-shell w-full")
    dock_container = ui.element("div").classes("an-selection-dock")
    dock_container.set_visibility(False)
    inspector_holder: dict[str, object] = {"el": None}

    def sync_url():
        qs = presenter.serialize_query_params(
            state["filters"],
            view=state["view_name"],
            source_view=state["source_view"],
            paper=state["inspected_id"],
        )
        ui.run_javascript(f"history.replaceState(null, '', '/library{qs}');")

    def open_details_drawer(paper_id: str):
        details = presenter.paper_details(paper_id)
        if not details:
            raise ValueError("未找到该文献记录，请刷新文献库后重试。")
        with (
            ui.dialog() as dialog,
            ui.card().classes("an-modal-card w-[760px] max-w-[96vw] p-5 gap-3"),
        ):
            with ui.row().classes("w-full items-start justify-between gap-2"):
                ui.label(details["display_title"]).classes(
                    "text-lg font-bold an-serif grow min-w-0 leading-snug"
                )
                ui.button(icon="close", on_click=dialog.close).props(
                    "flat round dense size=sm"
                ).classes("shrink-0")
            with ui.row().classes("gap-2 flex-wrap"):
                status_chip("source", details["source_spec"].code)
                status_chip("parse", details["parse_spec"].code)
                status_chip(
                    "supplement",
                    details["si_spec"].code,
                    custom_label=details.get("si_custom_label")
                    or details["si_spec"].label,
                )
            if details.get("si_completeness_notice"):
                banner_cls = (
                    "an-warn-banner w-full text-xs"
                    if details.get("si_status_code")
                    in {"NEEDS_REVIEW", "FAILED", "PARTIAL"}
                    else "an-info-banner w-full text-xs"
                )
                ui.label(str(details["si_completeness_notice"])).classes(banner_cls)
            with ui.element("div").classes("an-inset-panel w-full flex flex-col gap-1"):
                ui.label(f"原题：{details.get('title_original') or '—'}").classes(
                    "text-xs an-muted"
                )
                ui.label(f"磁盘路径：{details.get('pdf_path')}").classes(
                    "text-xs an-muted break-all an-mono"
                )
                ui.label(
                    f"分类：{details.get('folder') or '文库根目录'} · 标签：{', '.join(details.get('tags', [])) or '无'}"
                ).classes("text-xs font-medium")

            with ui.expansion(
                "编辑名称、人工译名、标签与阅读状态", icon="edit"
            ).classes("an-advanced-panel w-full"):
                custom_in = (
                    ui.input(
                        "自定义显示名", value=str(details.get("custom_name") or "")
                    )
                    .props("outlined dense")
                    .classes("w-full")
                )
                zh_in = (
                    ui.input("中文标题", value=str(details.get("title_zh") or ""))
                    .props("outlined dense")
                    .classes("w-full")
                )
                zh_confirm = ui.checkbox(
                    "标记中文译名为“人工已确认”",
                    value=bool(
                        (details.get("translation") or {}).get("confirmed", False)
                    ),
                ).props("dense")
                tags_in = (
                    ui.input(
                        "标签（逗号分隔）", value=", ".join(details.get("tags") or [])
                    )
                    .props("outlined dense")
                    .classes("w-full")
                )
                raw_reading = str(details.get("reading_status") or "未读").strip()
                reading_alias = {
                    "unread": "未读",
                    "reading": "在读",
                    "read": "已精读",
                    "skipped": "略读",
                }
                reading_val = reading_alias.get(raw_reading, raw_reading or "未读")
                reading_options = ["未读", "在读", "已精读", "略读"]
                if reading_val not in reading_options:
                    reading_options.append(reading_val)
                reading_sel = (
                    ui.select(
                        reading_options,
                        value=reading_val,
                        label="阅读状态",
                    )
                    .props("outlined dense")
                    .classes("w-48")
                )

                def save_meta():
                    app_ctx.lease.library.update_metadata(
                        paper_id,
                        custom_name=custom_in.value or "",
                        reading_status=reading_sel.value,
                    )
                    old_zh = str(details.get("title_zh") or "").strip()
                    old_confirmed = bool(
                        (details.get("translation") or {}).get("confirmed", False)
                    )
                    new_zh = (zh_in.value or "").strip()
                    new_confirmed = bool(zh_confirm.value)
                    if not new_zh:
                        if old_zh or old_confirmed:
                            app_ctx.lease.translation.clear(paper_id)
                    elif new_zh != old_zh or new_confirmed != old_confirmed:
                        app_ctx.lease.translation.edit(
                            paper_id,
                            new_zh,
                            confirmed=new_confirmed,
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
                    ui.timer(
                        0.01,
                        action_guard(lambda: refresh_data(update_url=False)),
                        once=True,
                    )

                ui.button(
                    "保存详情修改", icon="save", on_click=action_guard(save_meta)
                ).props("color=primary dense")

            with ui.expansion(
                "导入关联 SI / 附件（存入同分类共享 SI/）", icon="attach_file"
            ).classes("an-advanced-panel w-full"):
                att_role = (
                    ui.select(
                        {
                            "SUPPLEMENT": "补充材料（SUPPLEMENT）",
                            "DATA": "配套数据（DATA）",
                            "CODE": "脚本与代码（CODE）",
                            "CORRECTION": "勘误（CORRECTION）",
                            "OTHER": "其他附件（OTHER）",
                        },
                        value="SUPPLEMENT",
                        label="附件角色",
                    )
                    .props("outlined dense")
                    .classes("w-60")
                )
                att_title = (
                    ui.input("附件备注名称（可选）")
                    .props("outlined dense")
                    .classes("w-full")
                )

                async def on_att_upload(e):
                    staging: Path | None = None
                    try:
                        safe_name, raw_bytes = await read_upload_event(
                            e,
                            default_name="supplement.bin",
                            max_bytes=MAX_ATTACHMENT_UPLOAD_BYTES,
                        )
                        staging, dest = stage_upload_bytes(
                            app_ctx.raw_context.workspace, safe_name, raw_bytes
                        )
                        app_ctx.lease.library.import_attachment(
                            paper_id,
                            dest,
                            role=att_role.value or "SUPPLEMENT",
                            title=(att_title.value or "").strip() or None,
                        )
                        ui.notify("已校验并关联附件至共享 SI/ 目录", type="positive")
                        dialog.close()
                        ui.timer(
                            0.01,
                            action_guard(lambda: refresh_data(update_url=False)),
                            once=True,
                        )
                    finally:
                        if staging is not None:
                            remove_staged_dir_safely(
                                app_ctx.raw_context.workspace, staging
                            )
                        att_uploader.reset()

                att_uploader = ui.upload(
                    label="选择附件（支持 .pdf/.zip/.tar.gz/.csv 等）",
                    auto_upload=True,
                    max_file_size=MAX_ATTACHMENT_UPLOAD_BYTES,
                    on_upload=action_guard(on_att_upload),
                ).classes("w-full")

            if details.get("attachments"):
                ui.label("关联 SI / 附件（同分类共享 SI/）").classes(
                    "font-semibold text-sm mt-2"
                )
                for att in details["attachments"]:
                    att_degraded = (
                        att.get("exists") is False
                        or att.get("valid") is False
                        or (
                            att.get("source_status") is not None
                            and att.get("source_status") != "PRESENT"
                        )
                        or (
                            att.get("integrity_status") is not None
                            and att.get("integrity_status") != "VERIFIED"
                        )
                    )
                    with ui.row().classes(
                        "w-full items-center justify-between gap-2 py-1"
                    ):
                        ui.label(
                            f"{att.get('role')} · {att.get('filename') or att.get('path')}"
                        ).classes("text-xs truncate grow")
                        if att_degraded:
                            issue_code = str(
                                att.get("integrity_status")
                                or (
                                    "MISSING_FILE"
                                    if att.get("exists") is False
                                    else "MISSING_RECEIPT"
                                )
                            )
                            status_chip("supplement", issue_code)
                        try:
                            href = app_ctx.files.register(att["path"])
                            ui.link("打开文件", href, new_tab=True).classes(
                                "text-xs shrink-0"
                            )
                        except ValueError:
                            ui.label("文件待核对").classes("text-xs an-muted shrink-0")
            if details.get("si_inventory"):
                render_si_inventory_panel(details["si_inventory"])
            with ui.row().classes(
                "w-full justify-between items-center mt-2 flex-wrap gap-2"
            ):
                with ui.row().classes("gap-2 flex-wrap"):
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
                    ui.button(
                        "联网补抓 SI",
                        icon="attachment",
                        on_click=action_guard(
                            lambda: _open_reacquire_si_dialog(
                                [paper_id],
                                on_done=lambda: (
                                    dialog.close(),
                                    ui.timer(
                                        0.01,
                                        action_guard(
                                            lambda: refresh_data(update_url=False)
                                        ),
                                        once=True,
                                    ),
                                ),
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
        state["selected_rows"] = []
        state["scoped_member_ids_by_row_key"] = {}
        render_selection_dock()

        # Handle /library?paper=<paper_id> single-paper deep-link positioning
        pending_pid = state.get("pending_paper_id")
        if pending_pid:
            loc = presenter.locate_paper_in_result(pending_pid, result)
            if loc["found"] and loc["in_current_filter"]:
                state["pending_paper_id"] = None
                state["inspected_id"] = pending_pid
                state["locate_row_key"] = loc.get("row_key")
                ui.notify("已定位目标文献并在右侧展开速览", type="positive")
            elif loc["found"] and not loc["in_current_filter"]:
                if not state["paper_cleared_once"]:
                    state["paper_cleared_once"] = True
                    state["filters"] = {
                        "query": "",
                        "folder": None,
                        "tags": [],
                        "tag_mode": "AND",
                        "collection": None,
                        "parsed": None,
                        "untranslated": False,
                    }
                    ui.notify(
                        "目标文献不在当前筛选范围内，已自动清空冲突筛选并定位",
                        type="info",
                    )
                    ui.timer(
                        0.01,
                        action_guard(lambda: refresh_data(update_url=True)),
                        once=True,
                    )
                    return
                state["pending_paper_id"] = None
                state["inspected_id"] = pending_pid
                open_details_drawer(pending_pid)
            else:
                state["pending_paper_id"] = None
                if presenter.paper_details(pending_pid):
                    state["inspected_id"] = pending_pid
                    open_details_drawer(pending_pid)
                else:
                    ui.notify(
                        "未在当前文献库找到指定文献（可能已被移除或不在当前文库）",
                        type="warning",
                    )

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
        return resolve_selected_member_ids(
            rows,
            state["visible_groups"],
            scoped_member_ids_by_row_key=state["scoped_member_ids_by_row_key"],
        )

    async def add_checked_to_basket():
        ids = await selected_member_ids()
        summary = app_ctx.basket.set_ids(ids, mode="add")
        ui.notify(
            f"已将勾选的 {len(ids)} 条来源加入选材篮（当前共 {len(summary)} 条）",
            type="positive",
        )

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
        if state["grid"] is None:
            return
        grid_id = state["grid"].id
        state["applying_scoped_selection"] = True
        try:
            page_keys = await ui.run_javascript(
                f"""(() => {{
                    const el = getElement({grid_id});
                    if (!el || !el.api) return [];
                    const page = el.api.paginationGetCurrentPage() || 0;
                    const pageSize = el.api.paginationGetPageSize() || 50;
                    const total = el.api.getDisplayedRowCount() || 0;
                    const start = page * pageSize;
                    const end = Math.min(start + pageSize, total);
                    const keys = [];
                    for (let i = start; i < end; i++) {{
                        const node = el.api.getDisplayedRowAtIndex(i);
                        if (node && node.id != null) keys.push(String(node.id));
                    }}
                    el.api.selectAll('currentPage');
                    return keys;
                }})();"""
            )
            if isinstance(page_keys, list) and page_keys:
                state["scoped_member_ids_by_row_key"] = prune_scoped_selection_for_keys(
                    state["scoped_member_ids_by_row_key"], page_keys
                )
        finally:
            state["applying_scoped_selection"] = False
        await sync_selection_dock()

    async def deselect_all():
        state["scoped_member_ids_by_row_key"] = {}
        if state["grid"] is not None:
            await state["grid"].run_grid_method("deselectAll")
        state["selected_rows"] = []
        render_selection_dock()

    async def select_untranslated_rows(*, open_dialog: bool):
        result = state.get("result")
        if not result:
            raise ValueError("当前文献表格尚未就绪。")
        cand = result.get("untranslated_candidates") or {
            "paper_count": 0,
            "source_count": 0,
            "groups": [],
            "row_keys": [],
            "member_ids": [],
            "member_ids_by_row_key": {},
        }
        if cand["paper_count"] == 0:
            ui.notify(
                "当前筛选范围内暂无待补中文标题的文献（中文原题与受保护人工译名已排除）",
                type="info",
            )
            return
        row_keys = list(cand["row_keys"])
        row_key_set = set(row_keys)
        scoped_map = {
            rk: list(mids)
            for rk, mids in (cand.get("member_ids_by_row_key") or {}).items()
        }
        state["applying_scoped_selection"] = True
        state["scoped_member_ids_by_row_key"] = dict(scoped_map)
        try:
            if state["grid"] is not None:
                grid_id = state["grid"].id
                keys_js = json.dumps(row_keys, ensure_ascii=False)
                await ui.run_javascript(
                    f"""(() => {{
                        const el = getElement({grid_id});
                        if (!el || !el.api) return;
                        const wanted = new Set({keys_js});
                        const toSelect = [];
                        const toDeselect = [];
                        el.api.forEachNode((node) => {{
                            if (wanted.has(node.id)) {{
                                if (!node.isSelected()) toSelect.push(node);
                            }} else if (node.isSelected()) {{
                                toDeselect.push(node);
                            }}
                        }});
                        if (toDeselect.length) el.api.setNodesSelected({{ nodes: toDeselect, newValue: false }});
                        if (toSelect.length) el.api.setNodesSelected({{ nodes: toSelect, newValue: true }});
                    }})();"""
                )
        finally:
            state["scoped_member_ids_by_row_key"] = dict(scoped_map)
            state["applying_scoped_selection"] = False
        state["selected_rows"] = [
            row for row in state["grid_rows"] if row.get("_view_row_key") in row_key_set
        ]
        render_selection_dock()
        scope_text = (
            f"{cand['paper_count']} 篇（共 {cand['source_count']} 条来源）"
            if cand["source_count"] != cand["paper_count"]
            else f"{cand['paper_count']} 篇"
        )
        ui.notify(f"已跨页勾选 {scope_text}待补中文标题", type="positive")
        if open_dialog:
            target_ids = resolve_selected_member_ids(
                state["selected_rows"],
                state["visible_groups"],
                scoped_member_ids_by_row_key=state["scoped_member_ids_by_row_key"],
            )
            open_translation_dialog(
                app_ctx.lease,
                target_ids,
                selected_paper_count=cand["paper_count"],
                on_done=lambda: ui.timer(
                    0.01,
                    action_guard(lambda: refresh_data(update_url=False)),
                    once=True,
                ),
            )

    def render_selection_dock():
        if getattr(dock_container, "is_deleted", False):
            return
        rows = state["selected_rows"]
        dock_container.clear()
        if not rows:
            dock_container.set_visibility(False)
            return
        dock_container.set_visibility(True)
        dock_label = f"已勾选 {len(rows)} 篇"
        scoped_map = state.get("scoped_member_ids_by_row_key") or {}
        if scoped_map:
            try:
                scoped_ids = resolve_selected_member_ids(
                    rows,
                    state["visible_groups"],
                    scoped_member_ids_by_row_key=scoped_map,
                )
                full_ids = marked_library_ids(rows, state["visible_groups"])
                if len(scoped_ids) < len(full_ids):
                    all_rows_scoped = all(
                        row.get("_view_row_key") in scoped_map for row in rows
                    )
                    dock_label = (
                        f"已勾选 {len(rows)} 篇（{len(scoped_ids)} 条待译来源）"
                        if all_rows_scoped
                        else f"已勾选 {len(rows)} 篇（已限定 {len(scoped_ids)} 条来源）"
                    )
            except ValueError:
                pass
        with dock_container:
            ui.label(dock_label).classes(
                "text-xs font-semibold px-1.5 tabular-nums whitespace-nowrap"
            )
            ui.button(
                "加入选材篮",
                icon="playlist_add",
                on_click=action_guard(add_checked_to_basket),
            ).props("color=primary dense")
            ui.element("span").classes("an-dock-sep")
            ui.button(
                "检索",
                icon="manage_search",
                on_click=action_guard(lambda: _send_to_search(selected_member_ids)),
            ).props("flat dense")
            ui.button(
                "中文标题",
                icon="translate",
                on_click=action_guard(_open_batch_translation),
            ).props("flat dense")
            ui.button(
                "改名/目录",
                icon="drive_file_move",
                on_click=action_guard(_open_batch_rename),
            ).props("flat dense")
            ui.button(
                "本地解析",
                icon="article",
                on_click=action_guard(_open_batch_parse),
            ).props("flat dense")
            ui.button(
                "补抓 SI",
                icon="attachment",
                on_click=action_guard(_open_batch_reacquire_si),
            ).props("flat dense")
            ui.button(
                "整理集合",
                icon="bookmarks",
                on_click=action_guard(_open_org_manager),
            ).props("flat dense")
            ui.element("span").classes("an-dock-sep")
            ui.button(
                icon="close",
                on_click=action_guard(deselect_all),
            ).props("flat round dense size=sm").tooltip("取消选择")

    async def sync_selection_dock():
        if state["grid"] is None:
            return
        rows = await state["grid"].get_selected_rows()
        state["selected_rows"] = rows
        if not state.get("applying_scoped_selection"):
            active_keys = {
                r.get("_view_row_key") for r in rows if r.get("_view_row_key")
            }
            scoped = state.get("scoped_member_ids_by_row_key") or {}
            if scoped:
                state["scoped_member_ids_by_row_key"] = {
                    rk: mids for rk, mids in scoped.items() if rk in active_keys
                }
        render_selection_dock()

    def render_inspector():
        insp_el = inspector_holder.get("el")
        if insp_el is None or getattr(insp_el, "is_deleted", False):
            return
        pid = state["inspected_id"]
        insp_el.clear()
        if not pid:
            shell_container.classes(remove="has-inspector")
            insp_el.set_visibility(False)
            return
        details = presenter.paper_details(pid)
        if not details:
            shell_container.classes(remove="has-inspector")
            insp_el.set_visibility(False)
            return
        shell_container.classes(add="has-inspector")
        insp_el.set_visibility(True)
        in_basket = str(pid) in set(app_ctx.basket.ids())
        with insp_el:
            with ui.row().classes(
                "w-full items-center justify-between gap-2 pb-1 border-b border-[var(--an-border-hairline)]"
            ):
                ui.label("文献速览").classes("an-tree-heading pt-0")
                ui.button(
                    icon="close",
                    on_click=lambda: (
                        state.update(inspected_id=None),
                        sync_url(),
                        render_inspector(),
                    ),
                ).props("flat round dense size=xs")

            ui.label(details["display_title"]).classes(
                "text-[15px] font-bold leading-snug an-serif"
            )
            if (
                details.get("title_original")
                and details["title_original"] != details["display_title"]
            ):
                ui.label(details["title_original"]).classes(
                    "text-xs an-muted leading-snug"
                )

            with ui.row().classes("gap-1.5 flex-wrap"):
                status_chip("source", details["source_spec"].code, show_dimension=False)
                status_chip(
                    "supplement",
                    details["si_spec"].code,
                    custom_label=details.get("si_custom_label")
                    or details["si_spec"].label,
                )
                status_chip("parse", details["parse_spec"].code, show_dimension=False)
            if details.get("si_completeness_notice"):
                ui.label(str(details["si_completeness_notice"])).classes(
                    "text-[11px] an-muted leading-snug"
                )

            with ui.column().classes(
                "w-full gap-1.5 text-xs pt-1 p-3 rounded-xl bg-[var(--an-bg-subtle)] border border-[var(--an-border-hairline)]"
            ):
                journal = details.get("journal") or "未登记期刊"
                year = details.get("year") or "—"
                ui.label(f"{journal} · {year}").classes(
                    "font-semibold text-[var(--an-text-primary)]"
                )
                if details.get("doi"):
                    with (
                        ui.element("button")
                        .props("type=button")
                        .classes("an-id-badge self-start")
                        .tooltip("点击复制 DOI")
                        .on(
                            "click",
                            lambda d=str(details["doi"]): (
                                ui.run_javascript(
                                    f"navigator.clipboard?.writeText({d!r});"
                                ),
                                ui.notify("已复制 DOI", type="positive"),
                            ),
                        )
                    ):
                        ui.icon("content_copy", size="12px").props("aria-hidden=true")
                        ui.label(str(details["doi"])).classes("truncate max-w-[230px]")
                ui.label(f"物理分类：{details.get('folder') or '文库根目录'}").classes(
                    "an-muted"
                )
                if details.get("tags"):
                    with ui.row().classes("gap-1 flex-wrap pt-0.5"):
                        for t in details["tags"]:
                            ui.label(str(t)).classes("an-count-pill")

            if details.get("attachments"):
                ui.label(f"关联 SI / 附件（{len(details['attachments'])}）").classes(
                    "text-xs font-semibold pt-1"
                )
                for att in details["attachments"]:
                    att_path = str(att.get("path") or "")
                    att_name = Path(str(att.get("filename") or att_path or "附件")).name
                    with ui.row().classes(
                        "w-full items-center justify-between gap-2 text-xs"
                    ):
                        ui.label(att_name).classes(
                            "truncate grow min-w-0 font-medium"
                        ).tooltip(att_path or att_name)
                        try:
                            href = app_ctx.files.register(att["path"])
                            ui.link("打开", href, new_tab=True).classes(
                                "text-xs shrink-0"
                            )
                        except ValueError:
                            pass

            if details.get("si_inventory"):
                render_si_inventory_panel(details["si_inventory"])

            with ui.column().classes(
                "w-full gap-2 pt-2 border-t border-[var(--an-border-hairline)]"
            ):
                ui.button(
                    "已加入选材篮" if in_basket else "加入选材篮",
                    icon="check" if in_basket else "playlist_add",
                    on_click=action_guard(
                        lambda: (
                            app_ctx.basket.set_ids(
                                [pid],
                                mode="remove" if in_basket else "add",
                            ),
                            render_inspector(),
                            ui.notify(
                                "已移出选材篮" if in_basket else "已加入选材篮",
                                type="info" if in_basket else "positive",
                            ),
                        )
                    ),
                ).props("outline dense").classes("an-btn-soft-primary w-full")
                if details.get("doi") and details["source_spec"].code not in {
                    "missing",
                    "hash_mismatch",
                }:

                    def _launch_inspector_si_repair(target_pid: str = str(pid)) -> None:
                        job = presenter.submit_bound_si_reacquire(target_pid)
                        ui.notify(
                            f"已提交仅核对 / 补取 SI 任务（不重下正文）：{job.get('label', job.get('id'))}",
                            type="positive",
                        )
                        ui.navigate.to(f"/tasks?job={quote(str(job.get('id') or ''))}")

                    ui.button(
                        "核对 / 补取 SI（仅 SI）",
                        icon="fact_check",
                        on_click=action_guard(_launch_inspector_si_repair),
                    ).props(
                        "outline dense color=warning"
                        if details.get("si_status_code")
                        in {"NEEDS_REVIEW", "FAILED", "PARTIAL", "SI_INCOMPLETE"}
                        else "outline dense"
                    ).classes("w-full").tooltip(
                        "基于已验证正文核对并补齐共享 SI/ 附件，绝不重新下载正文 PDF"
                    )
                with ui.row().classes("w-full gap-2"):
                    ui.button(
                        "编辑详情 / 传 SI",
                        icon="edit",
                        on_click=action_guard(lambda: open_details_drawer(pid)),
                    ).props("outline dense").classes("grow")
                    ui.button(
                        "联网补抓 SI",
                        icon="attachment",
                        on_click=action_guard(
                            lambda target_pid=pid: _open_reacquire_si_dialog(
                                [target_pid],
                                on_done=lambda: render_inspector(),
                            )
                        ),
                    ).props("outline dense")
                    try:
                        pdf_href = app_ctx.files.register(details["pdf_path"])
                        ui.link("正文 PDF", pdf_href, new_tab=True).classes(
                            "text-xs self-center px-2"
                        )
                    except ValueError:
                        pass

    async def persist_grid_columns():
        if state["grid"] is None:
            return
        col_state = await state["grid"].run_grid_method("getColumnState")
        if col_state:
            presenter.save_view_columns(state["result"]["view_name"], col_state)

    def toggle_folder(value: str):
        expanded = state["expanded_folders"]
        if value in expanded:
            expanded.remove(value)
        else:
            expanded.add(value)
        render_shell()

    def render_folder(folder):
        value = folder["value"]
        selected = state["filters"]["folder"] == value and value != ""
        expanded = value in state["expanded_folders"]
        with ui.element("div").classes("an-folder-node"):
            with ui.element("div").classes("an-folder-row"):
                if folder["children"]:
                    safe_name = str(folder["name"]).replace('"', "'")
                    with (
                        ui.element("button")
                        .props(
                            f'type=button aria-label="{"收起" if expanded else "展开"}分类：{safe_name}" '
                            f"aria-expanded={str(expanded).lower()}"
                        )
                        .classes("an-folder-toggle")
                        .on("click", action_guard(lambda v=value: toggle_folder(v)))
                    ):
                        ui.icon(
                            "expand_more" if expanded else "chevron_right", size="16px"
                        )
                else:
                    ui.element("span").classes("an-folder-toggle-spacer")
                cls = "an-filter-item an-folder-item" + (
                    " is-selected" if selected else ""
                )
                with (
                    ui.element("button")
                    .props("type=button")
                    .classes(cls)
                    .on(
                        "click",
                        action_guard(
                            lambda v=value: apply_filter(
                                folder=v or None, collection=None
                            )
                        ),
                    )
                ):
                    ui.label(folder["name"]).classes("an-folder-name")
                    ui.label(str(folder["count"])).classes("an-count-pill shrink-0")
            if expanded and folder["children"]:
                with ui.element("div").classes("an-folder-children"):
                    for child in folder["children"]:
                        render_folder(child)

    def render_shell():
        result = state["result"]
        if result is None:
            return
        tree = result["tree"]
        counts = result["counts"]
        header_row.clear()
        with header_row:
            with ui.row().classes("items-center gap-2.5 flex-wrap"):
                ui.button(
                    icon="filter_list",
                    on_click=lambda: (
                        state.update(tree_open=not state["tree_open"]),
                        render_shell(),
                    ),
                ).props("outline dense").tooltip("展开/收起筛选树")
                with ui.column().classes("gap-0"):
                    ui.label("文献索引工作台").classes("an-page-title")
                ui.label(
                    f"命中 {counts['matched_papers']} 篇 · {counts['matched_sources']} 来源（总 {counts['total_sources']}）"
                ).classes("an-count-pill")
            ui.button(
                "获取 / 导入",
                icon="cloud_download",
                on_click=lambda: ui.navigate.to("/acquire"),
            ).props("color=primary dense")

        shell_container.clear()
        if state["tree_open"]:
            shell_container.classes(remove="is-tree-collapsed")
        else:
            shell_container.classes("is-tree-collapsed")

        with shell_container:
            if state["tree_open"]:
                with ui.element("aside").classes("an-filter-tree"):
                    with ui.row().classes(
                        "an-tree-top-row w-full items-center justify-between pb-1"
                    ):
                        ui.label("索引目录").classes("an-tree-heading pt-0")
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
                    with (
                        ui.element("button")
                        .classes(all_cls)
                        .on("click", action_guard(clear_filters))
                    ):
                        ui.label(LIBRARY_COPY["tree_all"])
                        ui.label(str(tree["all_count"])).classes("an-count-pill")

                    ui.label(LIBRARY_COPY["tree_folders"]).classes("an-tree-heading")
                    for folder in tree["folders"]:
                        render_folder(folder)

                    if tree["collections"]:
                        ui.label(LIBRARY_COPY["tree_collections"]).classes(
                            "an-tree-heading"
                        )
                        for col in tree["collections"]:
                            sel = state["filters"]["collection"] == col["name"]
                            cls = "an-filter-item" + (" is-selected" if sel else "")
                            with (
                                ui.element("button")
                                .classes(cls)
                                .on(
                                    "click",
                                    action_guard(
                                        lambda n=col["name"]: apply_filter(
                                            collection=None
                                            if state["filters"]["collection"] == n
                                            else n
                                        )
                                    ),
                                )
                            ):
                                ui.label(col["name"]).classes("truncate")
                                ui.label(str(col["count"])).classes("an-count-pill")

                    if tree["tag_groups"]:
                        ui.label(LIBRARY_COPY["tree_tag_groups"]).classes(
                            "an-tree-heading"
                        )
                        for grp in tree["tag_groups"]:
                            with (
                                ui.element("button")
                                .classes("an-filter-item")
                                .on(
                                    "click",
                                    action_guard(
                                        lambda tags=grp["tags"]: apply_filter(
                                            tags=list(tags), tag_mode="OR"
                                        )
                                    ),
                                )
                            ):
                                ui.label(grp["name"]).classes("truncate")
                                ui.label(str(len(grp["tags"]))).classes("an-count-pill")

                    if tree["saved_filters"]:
                        ui.label(LIBRARY_COPY["tree_saved_filters"]).classes(
                            "an-tree-heading"
                        )
                        for sf in tree["saved_filters"]:
                            with (
                                ui.element("button")
                                .classes("an-filter-item")
                                .on(
                                    "click",
                                    action_guard(
                                        lambda rules=sf["rules"]: apply_filter(
                                            query=rules.get("query") or "",
                                            folder=rules.get("folder"),
                                            tags=list(rules.get("tags") or ()),
                                            tag_mode=rules.get("tag_mode") or "AND",
                                            collection=rules.get("collection"),
                                            parsed=rules.get("parsed"),
                                            untranslated=bool(
                                                rules.get("untranslated")
                                            ),
                                        )
                                    ),
                                )
                            ):
                                ui.label(sf["name"]).classes("truncate")

            # Main right workbench: toolbar + active filter chips + grid + inline inspector
            with ui.column().classes("w-full min-w-0 gap-3"):
                # Calm single-row toolbar surface (secondary bulk actions tucked in overflow menu)
                with ui.element("div").classes("an-toolbar-surface w-full"):
                    with ui.row().classes("w-full items-center gap-2 flex-nowrap"):
                        q_input = (
                            ui.input(
                                placeholder="搜索题名、DOI、作者、期刊…",
                                value=state["filters"]["query"],
                            )
                            .props("outlined dense clearable")
                            .classes("flex-1 min-w-[170px]")
                        )
                        q_input.on(
                            "keydown",
                            action_guard(
                                lambda: apply_filter(query=q_input.value or "")
                            ),
                            js_handler="""(e) => {
                                if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) {
                                    e.preventDefault();
                                    emit(e);
                                }
                            }""",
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
                            .classes("w-36 shrink-0")
                        )
                        view_options = list(
                            dict.fromkeys(["默认视图", *result["views"].keys()])
                        )
                        ui.select(
                            view_options,
                            value=result["view_name"]
                            if result["view_name"] in view_options
                            else "默认视图",
                            label="视图",
                            on_change=action_guard(
                                lambda e: (
                                    state.update(view_name=e.value),
                                    app_ctx.lease.settings.set("active_view", e.value),
                                    ui.timer(
                                        0.01, action_guard(refresh_data), once=True
                                    ),
                                )
                            ),
                        ).props("outlined dense").classes("w-32 shrink-0")
                        ui.checkbox(
                            "按来源",
                            value=state["source_view"],
                            on_change=action_guard(
                                lambda e: (
                                    state.update(source_view=bool(e.value)),
                                    ui.timer(
                                        0.01, action_guard(refresh_data), once=True
                                    ),
                                )
                            ),
                        ).props("dense").classes("shrink-0").tooltip(
                            "按物理来源逐条显示"
                        )
                        cand = result.get("untranslated_candidates") or {
                            "paper_count": 0,
                            "source_count": 0,
                        }
                        untrans_label = (
                            f"待补中文标题 ({cand['paper_count']})"
                            if cand["paper_count"] > 0
                            else "检测待补中文标题"
                        )
                        untrans_tip = (
                            f"当前筛选范围内有 {cand['paper_count']} 篇待补中文标题"
                            + (
                                f"（合并视图下共 {cand['source_count']} 条来源）"
                                if cand["source_count"] != cand["paper_count"]
                                else ""
                            )
                            + "；点击跨页勾选并直接打开批译弹窗"
                            if cand["paper_count"] > 0
                            else "检测当前筛选范围内待补中文标题的文献（自动排除中文原题与受保护人工译名）"
                        )
                        ui.button(
                            untrans_label,
                            icon="translate",
                            on_click=action_guard(
                                lambda: select_untranslated_rows(open_dialog=True)
                            ),
                        ).props(
                            "outline dense color=primary"
                            if cand["paper_count"] > 0
                            else "outline dense"
                        ).classes("shrink-0").tooltip(untrans_tip)
                        with (
                            ui.button("更多", icon="more_horiz")
                            .props("outline dense")
                            .classes("shrink-0")
                        ):
                            with ui.menu():
                                ui.menu_item(
                                    "仅勾选待补中文标题",
                                    on_click=action_guard(
                                        lambda: select_untranslated_rows(
                                            open_dialog=False
                                        )
                                    ),
                                )
                                ui.menu_item(
                                    "仅筛选待补中文标题",
                                    on_click=action_guard(
                                        lambda: apply_filter(untranslated=True)
                                    ),
                                )
                                ui.separator()
                                ui.menu_item(
                                    "全选当前页",
                                    on_click=action_guard(select_current_page),
                                )
                                ui.menu_item(
                                    "将全部筛选结果加入选材篮",
                                    on_click=action_guard(add_all_filtered_to_basket),
                                )
                                ui.menu_item(
                                    "管理分类目录、集合与标签",
                                    on_click=action_guard(_open_org_manager),
                                )
                                ui.separator()
                                ui.label(LIBRARY_COPY["selection_note"]).classes(
                                    "text-[11px] an-muted px-3 py-1.5 max-w-[260px]"
                                )

                # Active filter chips (shown only when a filter is active)
                f = state["filters"]
                active_chips = []
                if f["folder"]:
                    active_chips.append(
                        ("目录：" + str(f["folder"]), lambda: apply_filter(folder=None))
                    )
                if f["collection"]:
                    active_chips.append(
                        (
                            "集合：" + str(f["collection"]),
                            lambda: apply_filter(collection=None),
                        )
                    )
                if f["tags"]:
                    active_chips.append(
                        ("标签：" + ",".join(f["tags"]), lambda: apply_filter(tags=[]))
                    )
                if f["parsed"]:
                    active_chips.append(
                        ("解析：" + str(f["parsed"]), lambda: apply_filter(parsed=None))
                    )
                if f["query"]:
                    active_chips.append(
                        ("检索：" + str(f["query"]), lambda: apply_filter(query=""))
                    )
                if f["untranslated"]:
                    active_chips.append(
                        ("仅未译中文", lambda: apply_filter(untranslated=False))
                    )

                if active_chips:
                    with ui.element("div").classes("an-active-chips w-full"):
                        for chip_label, on_clear in active_chips:
                            with (
                                ui.element("button")
                                .props("type=button")
                                .classes("an-filter-chip")
                                .on("click", action_guard(on_clear))
                            ):
                                ui.label(chip_label)
                                ui.icon("close", size="13px").props("aria-hidden=true")
                        ui.button(
                            "清空全部", on_click=action_guard(clear_filters)
                        ).props("flat dense size=xs")

                if result["warnings"]:
                    ui.label(f"索引提示：{result['warnings'][0]}").classes(
                        "an-warn-banner w-full"
                    )

                with ui.element("div").classes("an-library-workbench"):
                    with ui.column().classes("w-full min-w-0 flex-1 gap-3"):
                        if not result["grid_rows"]:
                            with ui.card().classes(
                                "an-card w-full p-8 items-center text-center gap-2"
                            ):
                                ui.label(LIBRARY_COPY["empty_title"]).classes(
                                    "text-base font-semibold"
                                )
                                ui.label(LIBRARY_COPY["empty_hint"]).classes(
                                    "an-muted text-sm"
                                )
                                with ui.row().classes("gap-2 mt-2"):
                                    ui.button(
                                        "清空筛选", on_click=action_guard(clear_filters)
                                    ).props("outline")
                                    ui.button(
                                        "前往获取论文",
                                        on_click=lambda: ui.navigate.to("/acquire"),
                                    ).props("color=primary")
                        else:
                            compact_rows = len(result["grid_rows"]) <= 8
                            grid_options = {
                                "columnDefs": result["column_defs"],
                                "tooltipShowDelay": 300,
                                "tooltipTrigger": "focus",
                                "rowData": result["grid_rows"],
                                "rowSelection": "multiple",
                                "suppressRowClickSelection": True,
                                "pagination": True,
                                "paginationPageSize": 50,
                                ":getRowId": "(params) => params.data._view_row_key",
                            }
                            if compact_rows:
                                grid_options["domLayout"] = "autoHeight"
                            grid = create_ag_table(
                                grid_options,
                                classes="an-ag-grid an-library-grid-auto"
                                if compact_rows
                                else "an-ag-grid an-library-grid",
                            )
                            state["grid"] = grid

                            def on_cell_click(e):
                                args = e.args or {}
                                col_id = (
                                    args.get("colId")
                                    or (args.get("colDef") or {}).get("colId")
                                    or (args.get("column") or {}).get("colId")
                                )
                                if col_id == SELECTION_COLUMN:
                                    return
                                data = args.get("data")
                                if data and data.get("id"):
                                    state["inspected_id"] = str(data["id"])
                                    sync_url()
                                    render_inspector()

                            async def on_grid_ready(_e=None):
                                row_key = state.get("locate_row_key")
                                if not row_key or state["grid"] is None:
                                    return
                                state["locate_row_key"] = None
                                grid_id = state["grid"].id
                                key_js = json.dumps(row_key, ensure_ascii=False)
                                await ui.run_javascript(
                                    f"""(() => {{
                                        const el = getElement({grid_id});
                                        if (!el || !el.api) return;
                                        const node = el.api.getRowNode({key_js});
                                        if (!node) return;
                                        const pageSize = el.api.paginationGetPageSize() || 50;
                                        if (typeof node.rowIndex === 'number' && node.rowIndex >= 0) {{
                                            el.api.paginationGoToPage(Math.floor(node.rowIndex / pageSize));
                                        }}
                                        el.api.ensureNodeVisible(node, 'middle');
                                        el.api.flashCells({{ rowNodes: [node] }});
                                    }})();"""
                                )

                            grid.on("gridReady", action_guard(on_grid_ready))
                            grid.on("cellClicked", action_guard(on_cell_click))
                            grid.on(
                                "selectionChanged", action_guard(sync_selection_dock)
                            )
                            grid.on(
                                "cellDoubleClicked",
                                action_guard(
                                    lambda e: (
                                        open_details_drawer(e.args["data"]["id"])
                                        if e.args and e.args.get("data")
                                        else None
                                    )
                                ),
                            )
                            for ev in ("columnResized", "columnMoved", "sortChanged"):
                                grid.on(ev, action_guard(persist_grid_columns))

                    insp_card = ui.card().classes("an-inspector-pane")
                    inspector_holder["el"] = insp_card
                    render_inspector()

                # Keep unused import referenced cleanly for Phase 4 grid edits
                _ = read_edited_grid

    async def _send_to_search(get_ids):
        ids = await get_ids()
        app_ctx.drafts.save("search_handoff", {"ids": ids})
        ui.navigate.to("/search?scope=handoff&ids=" + quote(",".join(ids)))

    async def _open_batch_translation():
        if state["grid"] is None:
            raise ValueError("当前文献表格尚未就绪。")
        rows = await state["grid"].get_selected_rows()
        ids = resolve_selected_member_ids(
            rows,
            state["visible_groups"],
            scoped_member_ids_by_row_key=state["scoped_member_ids_by_row_key"],
        )
        open_translation_dialog(
            app_ctx.lease,
            ids,
            selected_paper_count=len(rows),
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
        scoped_rows = resolve_selected_rows(
            rows,
            state["visible_groups"],
            scoped_member_ids_by_row_key=state["scoped_member_ids_by_row_key"],
        )
        open_parse_dialog(
            app_ctx.lease,
            scoped_rows,
            on_submitted=lambda _: ui.navigate.to("/tasks"),
        )

    def _open_reacquire_si_dialog(paper_ids: list[str], *, on_done=None):
        clean_ids = list(
            dict.fromkeys(str(p).strip() for p in paper_ids if str(p or "").strip())
        )
        if not clean_ids:
            raise ValueError("请先选择至少一篇论文。")
        policy_state = resolve_library_reacquire_si_policy(
            app_ctx.lease.settings.get("acquisition")
        )
        with (
            ui.dialog() as si_dlg,
            ui.card().classes("an-modal-card w-[520px] max-w-[95vw] p-5 gap-3"),
        ):
            ui.label("联网补抓补充材料 (SI)").classes("text-lg font-bold")
            ui.label(
                f"将为选定的 {len(clean_ids)} 篇论文联网核查并补抓配套 SI，仅存入同分类共享 SI/ 目录，不会覆盖已有正文 PDF。"
            ).classes("an-info-banner w-full text-xs")
            policy_cls = (
                "an-warn-banner w-full text-xs"
                if policy_state["browser_allowed"] and not policy_state["valid"]
                else "an-info-banner w-full text-xs"
            )
            ui.label(policy_state["policy_notice"]).classes(policy_cls)
            if policy_state["saved_profile_notice"]:
                ui.label(policy_state["saved_profile_notice"]).classes(
                    "an-field-hint w-full"
                )
            for warn in policy_state["warnings"]:
                ui.label(warn).classes("an-warn-banner w-full text-xs")
            if policy_state["browser_allowed"]:
                if policy_state["profiles"]:
                    sel_label = (
                        "浏览器会话（仅在允许回退时使用）"
                        if policy_state["valid"]
                        else "浏览器会话（原会话无效，请重新选择有效会话）"
                    )
                    profile_sel = (
                        ui.select(
                            policy_state["profiles"],
                            value=policy_state["selected"],
                            label=sel_label,
                        )
                        .props("outlined dense")
                        .classes("w-full")
                    )
                else:
                    profile_sel = (
                        ui.select(
                            {},
                            value=None,
                            label="浏览器会话（暂无可用有效会话）",
                        )
                        .props("outlined dense")
                        .classes("w-full")
                    )
                    profile_sel.disable()
            else:
                profile_sel = (
                    ui.select(
                        {},
                        value=None,
                        label="浏览器会话（当前策略已禁用）",
                    )
                    .props("outlined dense")
                    .classes("w-full")
                )
                profile_sel.disable()
            peer_cb = ui.checkbox("同时获取审稿材料 (Peer Review)", value=False).props(
                "dense"
            )

            def _submit():
                if not policy_state["browser_allowed"]:
                    chosen_profile = None
                else:
                    chosen_profile = (
                        profile_sel.value
                        if profile_sel is not None
                        else policy_state["selected"]
                    )
                    if not chosen_profile and not policy_state["valid"]:
                        raise ValueError(
                            policy_state["warnings"][0]
                            if policy_state["warnings"]
                            else policy_state["policy_notice"]
                        )
                presenter.submit_reacquire_si(
                    clean_ids,
                    include_peer_review=bool(peer_cb.value),
                    browser_profile=chosen_profile,
                    public_only=policy_state["public_only"],
                    browser_enabled=policy_state["browser_enabled"],
                )
                si_dlg.close()
                ui.notify("已提交补抓 SI 任务，请在任务中心查看进度", type="positive")
                if on_done is not None:
                    on_done()

            with ui.row().classes("w-full justify-end gap-2 pt-1"):
                ui.button("取消", on_click=si_dlg.close).props("flat")
                ui.button(
                    "开始补抓 SI",
                    icon="attachment",
                    on_click=action_guard(_submit),
                ).props("color=primary")
        si_dlg.open()

    async def _open_batch_reacquire_si():
        ids = await selected_member_ids()
        _open_reacquire_si_dialog(
            ids,
            on_done=lambda: ui.timer(
                0.01, action_guard(lambda: refresh_data(update_url=False)), once=True
            ),
        )

    async def _open_org_manager():
        ids: list[str] = []
        if state["grid"] is not None:
            rows = await state["grid"].get_selected_rows()
            if rows:
                ids = resolve_selected_member_ids(
                    rows,
                    state["visible_groups"],
                    scoped_member_ids_by_row_key=state["scoped_member_ids_by_row_key"],
                )
        open_organization_dialog(
            app_ctx.lease,
            selected_ids=ids,
            current_filters=state["filters"],
            on_changed=lambda: ui.timer(
                0.01, action_guard(lambda: refresh_data(update_url=False)), once=True
            ),
        )

    ui.timer(0.01, action_guard(lambda: refresh_data(update_url=False)), once=True)
