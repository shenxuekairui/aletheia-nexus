"""Compact split /search page: keyword corpus search + embedded context/page SourceReader."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.processing.native_table import (
    NativeTableLimitError,
    read_native_delimited,
    read_native_xlsx,
)
from aletheia_nexus.workbench.web.components.action_guard import action_guard, json_view
from aletheia_nexus.workbench.web.components.catalog_source_picker import (
    submit_catalog_sources,
)
from aletheia_nexus.workbench.web.components.source_reader import render_source_reader
from aletheia_nexus.workbench.web.components.status_chip import status_chip
from aletheia_nexus.workbench.web.components.tabular_reader import render_tabular_reader
from aletheia_nexus.workbench.web.presenters.search_presenter import (
    SearchPresenter,
    hit_display_title,
)


def render_search_page(app_ctx, query_params=None) -> None:
    """Render keyword search, paper/evidence views, and right-hand direct context reader."""
    from nicegui import run, ui

    ctx = app_ctx.lease
    presenter = SearchPresenter(ctx, app_ctx.drafts)
    qp = query_params or {}
    saved = presenter.load_draft()

    # An explicit handoff is a new selection, even when its IDs are missing.
    # Only ordinary navigation back to search may restore the last handoff.
    explicit_handoff = "ids" in qp or qp.get("scope") == "handoff"
    if explicit_handoff:
        handoff_ids = [
            value.strip()
            for value in str(qp.get("ids") or "").split(",")
            if value.strip()
        ]
    else:
        handoff_ids = list(
            (app_ctx.drafts.load("search_handoff") or {}).get("data", {}).get("ids")
            or []
        )
    init_scope = str(
        qp.get("scope")
        or ("handoff" if explicit_handoff else saved.get("scope") or "all")
    )
    scopes = {"all": "全库范围", "basket": "当前选材篮", "collection": "按固定集合"}
    if handoff_ids or init_scope == "handoff":
        scopes["handoff"] = f"来自文献库交接 ({len(handoff_ids)} 篇)"
    if init_scope not in scopes:
        scopes[init_scope] = "失效范围，请重新选择"
    cols = presenter.collection_names()
    selected: set[str] = set()

    state: dict[str, Any] = {
        "query": str(qp.get("q") or saved.get("query") or ""),
        "scope": init_scope,
        "collection": saved.get("collection")
        if saved.get("collection") in cols
        else None,
        "include_si": bool(saved.get("include_si", True)),
        "mode": str(saved.get("mode") or "and"),
        "exact": bool(saved.get("exact", False)),
        "role": saved.get("role") or "",
        "section_type": saved.get("section_type") or "",
        "grouped_view": bool(saved.get("grouped_view", False)),
        "searching": False,
        "dirty": False,
        "mode_of_use": "page",
        "request": None,
        "root": None,
        "busy": False,
        "token": 0,
        "report": None,
        "active_hit": None,
    }

    def _close_export():
        dlg = state.pop("export_dialog", None)
        if dlg is not None:
            dlg.close()
            dlg.delete()

    def _reset_results(*, dirty: bool):
        state["token"] += 1
        state.update(
            report=None,
            request=None,
            active_hit=None,
            searching=False,
            busy=False,
            dirty=dirty,
        )
        selected.clear()
        _close_export()
        render_hits()
        render_reader()

    def _changed(key, value):
        if state[key] == value:
            return
        state[key] = value
        if state["request"] is not None:
            _reset_results(dirty=True)

    def _use_mode(value):
        if value != state["mode_of_use"]:
            state["mode_of_use"] = value
            _close_export()
            _buttons()

    def _buttons():
        report = state["report"] or {}
        count = len(selected)
        selection_label.set_text(f"已勾选 {count} 条")
        can_use = (
            bool(report.get("hits")) and not state["busy"] and not state["searching"]
        )
        if state["mode_of_use"] == "selected" and not count:
            can_use = False
        for button in (export_button, basket_button, research_button):
            button.set_enabled(can_use)

    with ui.column().classes("w-full gap-3"):
        # Canvas-native serif header + single calm search band
        with ui.element("div").classes("an-page-header w-full"):
            with ui.column().classes("gap-0"):
                with ui.row().classes("items-center gap-2.5"):
                    ui.label("科研检索与原文直读").classes("an-page-title")
                    ui.label("?").classes("an-help-dot").tooltip(
                        "纯本地关键词索引（零模型费用）；点击任意命中即在右栏阅读前后多段上下文与原页图。"
                    )
            with ui.row().classes("gap-2 flex-wrap"):
                target = (
                    ui.select(
                        {
                            "page": "当前页",
                            "selected": "已勾选（跨页）",
                            "all": "全部命中",
                        },
                        value="page",
                        label="操作范围",
                        on_change=lambda e: _use_mode(e.value),
                    )
                    .props("outlined dense")
                    .classes("w-40")
                )
                selection_label = ui.label("已勾选 0 条").classes("text-xs an-muted")
                export_button = ui.button(
                    "导出证据包",
                    icon="download",
                    on_click=action_guard(lambda: _use_results("export")),
                ).props("outline dense")
                basket_button = (
                    ui.button(
                        "命中加入选材篮",
                        icon="playlist_add",
                        on_click=action_guard(lambda: _use_results("add")),
                    )
                    .props("outline dense")
                    .classes("an-btn-soft-primary")
                )
                research_button = ui.button(
                    "跳转 AI 研究",
                    icon="science",
                    on_click=action_guard(lambda: _use_results("research")),
                ).props("color=primary dense")

        with ui.element("div").classes("an-toolbar-surface w-full"):
            with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                q_input = (
                    ui.input(
                        placeholder="输入关键词或科学术语（Enter 检索）…",
                        value=state["query"],
                        on_change=lambda e: _changed("query", e.value or ""),
                    )
                    .props("outlined dense clearable")
                    .classes("grow min-w-[240px]")
                )
                q_input.on(
                    "keydown",
                    action_guard(lambda: _run_search(q_input.value or "")),
                    js_handler="""(e) => {
                        if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) {
                            e.preventDefault();
                            emit(e);
                        }
                    }""",
                )
                scope_picker = (
                    ui.select(
                        scopes,
                        value=state["scope"],
                        label="检索范围",
                        on_change=lambda e: _changed("scope", e.value),
                    )
                    .props("outlined dense")
                    .classes("w-40 shrink-0")
                )
                collection_picker = (
                    ui.select(
                        cols,
                        value=state["collection"],
                        label="集合" if cols else "暂无固定集合",
                        on_change=lambda e: _changed("collection", e.value),
                    )
                    .props("outlined dense clearable")
                    .classes("w-40 shrink-0")
                )
                collection_picker.bind_visibility_from(
                    scope_picker, "value", value="collection"
                )
                if not cols:
                    collection_picker.disable()
                ui.button(
                    "检索",
                    icon="search",
                    on_click=action_guard(lambda: _run_search(q_input.value or "")),
                ).props("color=primary dense").classes("shrink-0")

            with ui.row().classes(
                "w-full items-center gap-3 flex-wrap pt-1 border-t border-[var(--an-border-hairline)]"
            ):
                ui.select(
                    {"and": "AND 全词", "or": "OR 任一"},
                    value=state["mode"],
                    label="逻辑",
                    on_change=lambda e: _changed("mode", e.value),
                ).props("outlined dense").classes("w-32")
                ui.select(
                    {"": "正文 + SI", "ARTICLE": "仅正文", "SUPPLEMENT": "仅 SI"},
                    value=state["role"],
                    label="来源",
                    on_change=lambda e: _changed("role", e.value),
                ).props("outlined dense").classes("w-32")
                ui.checkbox(
                    "含 SI",
                    value=state["include_si"],
                    on_change=lambda e: _changed("include_si", bool(e.value)),
                ).props("dense")
                ui.checkbox(
                    "精确短语",
                    value=state["exact"],
                    on_change=lambda e: _changed("exact", bool(e.value)),
                ).props("dense")
                ui.checkbox(
                    "按论文归并",
                    value=state["grouped_view"],
                    on_change=lambda e: (
                        state.__setitem__("grouped_view", bool(e.value)),
                        render_hits(),
                    ),
                ).props("dense")

        # Split content: left evidence stream sheet | right sticky pure reading desk
        with ui.element("div").classes("an-search-studio w-full"):
            hits_col = ui.column().classes("an-evidence-stream w-full gap-1.5")
            reader_col = ui.column().classes(
                "w-full gap-2 sticky top-[74px] max-lg:static"
            )

    def render_reader():
        reader_col.clear()
        with reader_col:
            hit = state["active_hit"]
            if hit is None:
                with ui.element("div").classes(
                    "an-reading-sheet w-full items-center text-center py-10"
                ):
                    ui.label("原文上下文阅读纸页").classes("font-semibold text-base")
                    ui.label(
                        "在左侧执行检索并点击任意命中条目，此处直接展开物理页高清图像、前后多段上下文与完整 PDF。"
                    ).classes("an-muted text-xs mt-1")
                return
            with ui.element("div").classes(
                "an-reading-sheet w-full flex flex-col gap-2"
            ):
                embedded = ui.column().classes("w-full gap-2")
                if hit.get("tabular_si"):
                    tab = hit["tabular_si"]
                    att_path = Path(str(tab.get("path") or ""))
                    expected_sha = str(tab.get("sha256") or "").casefold()
                    view = None
                    status = "missing"
                    ok = False
                    if att_path.is_file():
                        try:
                            if sha256_file(att_path) == expected_sha:
                                view = (
                                    read_native_xlsx(att_path)
                                    if att_path.suffix.lower() == ".xlsx"
                                    else read_native_delimited(att_path)
                                )
                                ok = True
                                status = "verified"
                            else:
                                status = "sha256_mismatch"
                        except NativeTableLimitError:
                            status = "oversized"
                        except OSError:
                            status = "missing"
                    src_meta = (
                        hit.get("source") if isinstance(hit.get("source"), dict) else {}
                    )
                    coord = str(tab.get("coordinate") or "")
                    cell_part = coord.split("!", 1)[1] if "!" in coord else None
                    cit_stub = {
                        "source_id": str(tab.get("paper_id") or ""),
                        "source_kind": "tabular_cell",
                        "attachment_id": tab.get("attachment_id"),
                        "attachment_filename": tab.get("filename"),
                        "attachment_sha256": tab.get("sha256"),
                        "receipt_sha256": tab.get("receipt_sha256"),
                        "sheet": tab.get("sheet"),
                        "cell": cell_part,
                        "cell_ref": coord or None,
                        "reading": "tabular-cell-located"
                        if ok
                        else "tabular-cell-unverified",
                        "scientific_support": "not-verified",
                        "quote": hit.get("text") or "",
                    }
                    locator_info = {
                        "locator_kind": "tabular_cell",
                        "parent_title": hit_display_title(hit),
                        "parent_doi": hit.get("doi") or src_meta.get("doi"),
                        "parent_paper_id": tab.get("paper_id"),
                        "attachment_id": tab.get("attachment_id"),
                        "attachment_filename": tab.get("filename"),
                        "attachment_sha256": tab.get("sha256"),
                        "receipt_sha256": tab.get("receipt_sha256"),
                        "verification_status": status,
                        "ok": ok,
                        "view": view,
                        "sheets": (view or {}).get("sheets") or [],
                        "unselected_sheets": (view or {}).get("unselected_sheets")
                        or [],
                        "table_notices": [],
                        "warnings": (view or {}).get("warnings") or [],
                        "citation": cit_stub,
                        "scientific_support": "not-verified",
                    }
                    render_tabular_reader(
                        ctx,
                        locator_info,
                        citation=cit_stub,
                        title=hit_display_title(hit),
                        container=embedded,
                    )
                else:
                    render_source_reader(
                        ctx,
                        app_ctx.files,
                        hit["document"],
                        page=int(hit.get("page") or 1),
                        title=hit_display_title(hit),
                        container=embedded,
                        quote=hit.get("quote") or hit.get("snippet") or hit.get("text"),
                    )

    def render_hits():
        hits_col.clear()
        with hits_col:
            _buttons()
            report = state["report"]
            if state["searching"]:
                ui.label("正在检索，请稍候…").classes("an-muted text-sm")
                return
            if state["dirty"]:
                ui.label("检索条件或来源已变，请重新检索。").classes("an-warn-banner")
                return
            if report is None:
                ui.label("输入关键词后点击“检索”或按 Enter 开始本地全文搜索。").classes(
                    "an-muted text-xs py-4 border-t border-[var(--an-border-hairline)] w-full"
                )
                return
            hits = report["hits"]
            total = report["total_hits"]
            offset, limit = report["offset"], report["limit"]
            with ui.row().classes("items-center gap-2 w-full"):
                ui.label(
                    f"命中 {total} 段证据 · 覆盖 {report['total_paper_count']} 篇"
                ).classes("text-sm font-semibold an-tabular")
                ui.label("?").classes("an-help-dot").tooltip(report["interpretation"])
            if hits:
                ui.label(
                    f"本页 {offset + 1}–{offset + len(hits)} 条，来自 {report['paper_count']} 篇 · "
                    f"全部命中含 {report['tabular_hit_count']} 条表格证据"
                ).classes("text-xs an-muted")
            if total > limit:
                with ui.row().classes("items-center gap-2"):
                    ui.button(
                        "上一页",
                        on_click=action_guard(
                            lambda: _run_search(
                                state["query"], page_offset=offset - limit
                            )
                        ),
                    ).props("outline dense").set_enabled(offset > 0)
                    ui.label(
                        f"第 {offset // limit + 1} / {(total + limit - 1) // limit} 页"
                    ).classes("text-xs")
                    ui.button(
                        "下一页",
                        on_click=action_guard(
                            lambda: _run_search(
                                state["query"], page_offset=offset + limit
                            )
                        ),
                    ).props("outline dense").set_enabled(offset + len(hits) < total)
            coverage = report["coverage"]
            scope = report["search_scope"]
            notices = report.get("table_notices") or []
            incomplete = not coverage.get("complete") or bool(notices)
            ui.label(
                f"实际检索 {scope['searched_documents']} 份 PDF、{scope.get('searched_tabular_attachments', 0)} 个表格附件。"
                "加篮和研究按命中论文交接，发送材料需另行确认。"
            ).classes("text-xs an-muted")
            if incomplete:
                ui.label("检索范围未全部覆盖，未命中不代表文献中没有。").classes(
                    "an-warn-banner"
                )
            for notice in notices:
                reason = notice.get("reason", "")
                why = {
                    "max_cells_exceeded": "单元格数量超限",
                    "max_bytes_exceeded": "文件大小超限",
                }.get(reason, reason or "表格无法读取")
                sheets = "、".join(str(x) for x in notice.get("available_sheets") or [])
                ui.label(
                    f"未检索 {notice.get('filename') or '附件'} · {why}。"
                    + (f"工作表：{sheets}。" if sheets else "")
                    + "请核对原表，必要时分表后重新关联。"
                ).classes("an-warn-banner break-all")
            for label, entries in (
                ("未检索，请检查解析版本", coverage.get("unsearched")),
                ("仅部分解析", coverage.get("partial_documents")),
                ("重复来源", coverage.get("duplicates")),
                ("按条件排除", scope.get("excluded_documents")),
            ):
                if entries:
                    with ui.expansion(
                        f"{label}（{len(entries)}）", value=label.startswith("未检索")
                    ).classes("w-full text-xs"):
                        for item in entries:
                            if isinstance(item, dict):
                                name = (
                                    item.get("title")
                                    or item.get("pdf")
                                    or item.get("paper_id")
                                    or item.get("id")
                                )
                                reason = item.get("reason") or ""
                                if reason == "No usable parsed version":
                                    reason = "无可用解析版本，请前往文献库解析"
                                ui.label(f"{name or '文献'} {reason}").classes(
                                    "break-all"
                                )
                            else:
                                ui.label(str(item))
            if not hits:
                empty = report["scope"]["paper_ids"] == []
                ui.label(
                    "当前范围没有论文，请检查选材篮或集合。"
                    if empty
                    else (
                        "在已检索部分未命中匹配段落。"
                        if incomplete
                        else "未命中匹配段落。"
                    )
                ).classes("font-semibold text-sm")
                return

            if state["grouped_view"]:
                for grp in report.get("paper_groups") or []:
                    with ui.column().classes(
                        "w-full py-2 gap-1.5 border-b border-[var(--an-border-hairline)]"
                    ):
                        with ui.row().classes(
                            "w-full items-center justify-between gap-2"
                        ):
                            ui.label(grp["title"]).classes(
                                "font-semibold text-[13px] truncate grow an-serif"
                            )
                            status_chip(
                                "parse",
                                "PARSED",
                                custom_label=f"{len(grp['hits'])} 处命中",
                            )
                        for h in grp["hits"]:
                            _render_hit_button(h)
            else:
                for h in hits:
                    _render_hit_button(h)

    def _toggle_hit(hit_id, checked):
        if checked:
            selected.add(hit_id)
        else:
            selected.discard(hit_id)
        _close_export()
        target.value = "selected" if selected else "page"
        _buttons()

    def _render_hit_button(h: dict[str, Any]):
        snippet = str(h.get("quote") or h.get("snippet") or h.get("text") or "").strip()
        is_active = state["active_hit"] is h
        role_label = "SI" if h.get("role") == "SUPPLEMENT" else "正文"
        cls = "an-evidence-card w-full" + (" is-active" if is_active else "")
        with (
            ui.element("div")
            .classes(cls)
            .on(
                "click",
                action_guard(
                    lambda hit=h: (
                        state.update(active_hit=hit),
                        render_hits(),
                        render_reader(),
                    )
                ),
            )
        ):
            with ui.row().classes(
                "w-full items-start justify-between gap-2 flex-nowrap"
            ):
                with ui.element("div").on("click.stop", js_handler="() => {}"):
                    ui.checkbox(
                        value=h["id"] in selected,
                        on_change=lambda e: _toggle_hit(h["id"], e.value),
                    ).props(f'dense aria-label="选择第 {h["number"]} 条证据"')
                ui.label(hit_display_title(h)).classes(
                    "font-semibold text-[13px] line-clamp-2 grow an-serif leading-snug"
                )
                ui.label(
                    f"SI · {h['tabular_si'].get('coordinate') or '表格'}"
                    if h.get("tabular_si")
                    else f"{role_label} · P.{h.get('page', 1)}"
                ).classes("an-id-badge shrink-0")
            if h.get("doi"):
                ui.label(str(h["doi"])).classes("an-mono text-[11px] an-muted")
            if snippet:
                ui.label(snippet[:180]).classes(
                    "text-xs an-muted line-clamp-2 leading-relaxed"
                )

    def _parameters():
        return {
            **{
                key: state[key]
                for key in (
                    "scope",
                    "collection",
                    "include_si",
                    "mode",
                    "exact",
                    "role",
                    "section_type",
                )
            },
            "query": q_input.value or "",
            "handoff_ids": tuple(handoff_ids),
        }

    def _current(token):
        return state["request"] == _parameters() and presenter.is_response_current(
            expected_root=state["root"],
            expected_token=token,
            current_token=state["token"],
        )

    async def _run_search(query_val: str, *, page_offset=None):
        params = _parameters()
        if query_val != params["query"]:
            return
        snapshot = None
        if page_offset is not None:
            if not state["report"] or not _current(state["token"]):
                _reset_results(dirty=True)
                return
            snapshot = state["report"]["snapshot_id"]
        else:
            selected.clear()
            target.value = "page"
        _close_export()
        state.update(
            query=query_val,
            request=params,
            token=state["token"] + 1,
            dirty=False,
            root=str(ctx.library.root),
            searching=True,
            busy=False,
            active_hit=None,
            report=None,
        )
        req_token = state["token"]
        render_hits()
        render_reader()
        try:
            report = await run.io_bound(
                lambda: presenter.scoped_search(
                    params, offset=page_offset or 0, snapshot=snapshot
                )
            )
            if not _current(req_token):
                return
            state["report"] = report
            state["active_hit"] = (report["hits"] or [None])[0]
            presenter.save_draft(
                {
                    **{k: v for k, v in params.items() if k != "handoff_ids"},
                    "grouped_view": state["grouped_view"],
                }
            )
        except Exception:
            if req_token != state["token"]:
                return
            _reset_results(dirty=page_offset is not None)
            raise
        finally:
            if req_token == state["token"]:
                state["searching"] = False
                if not _current(req_token):
                    _reset_results(dirty=True)
                else:
                    render_hits()
                    render_reader()

    async def _use_results(action):
        token = state["token"]
        old = state["report"]
        if state["busy"] or not old or not old["hits"]:
            return
        if not _current(token):
            _reset_results(dirty=True)
            return
        params = state["request"]
        mode = state["mode_of_use"]
        chosen = tuple(sorted(selected))

        def current():
            return (
                _current(token)
                and mode == state["mode_of_use"]
                and chosen == tuple(sorted(selected))
            )

        def resolve():
            return presenter.scoped_search(
                params,
                offset=old["offset"],
                snapshot=old["snapshot_id"],
                export_mode=mode,
                selected=chosen,
            )

        _close_export()
        state["busy"] = True
        _buttons()
        try:
            # Never forward stale UI objects or trust a client-provided row.
            report = await run.io_bound(resolve)
            if not current():
                return
            hits = report["hits"]
            if not hits:
                raise ValueError("当前没有可用命中，请重新检索。")
            if action == "export":
                exported = await run.io_bound(
                    lambda: presenter.export_hits_pack(hits, search_report=report)
                )
                if current():
                    _show_export(exported)
                return
            ids = list(dict.fromkeys(h["paper_id"] for h in hits))
            rows = ctx.library.get_many(ids)
            if {r["id"] for r in rows} != set(ids):
                raise ValueError("命中论文已变化，请重新检索。")

            def confirmed(resolved):
                if not current() or not set(resolved) <= set(ids):
                    raise ValueError("检索条件已变，请重新检索。")
                if len(resolved) < len(rows):
                    # A source picker delayed confirmation. Revalidate the scope.
                    resolve()
                if action == "add":
                    app_ctx.basket.set_ids(resolved, mode="add")
                    ui.notify(
                        f"已将 {len(resolved)} 篇命中论文加入选材篮", type="positive"
                    )
                else:
                    app_ctx.basket.set_ids(resolved, mode="replace")
                    ui.navigate.to("/research")

            submit_catalog_sources(
                ctx,
                rows,
                confirmed,
                action_label="确认来源并加入选材篮"
                if action == "add"
                else "锁定来源并进入研究",
            )
        except Exception:
            if token != state["token"]:
                return
            _reset_results(dirty=True)
            raise
        finally:
            if token == state["token"]:
                state["busy"] = False
                _buttons()

    def _show_export(exported):
        outputs = list(exported.get("outputs") or [])
        if not outputs:
            raise ValueError("未生成有效的本地检索证据包文件，请刷新后重试。")
        size = exported.get("size") or {}
        artifact_id = exported.get("artifact_id") or ""
        included_count = int(exported.get("included_count") or 0)
        tabular_count = int(exported.get("tabular_count") or 0)
        with (
            ui.dialog() as dlg,
            ui.card().classes("an-modal-card w-[640px] max-w-[95vw] p-5 gap-3"),
        ):
            ui.label("已生成本地检索证据包").classes("text-lg font-bold")
            if artifact_id:
                ui.label(f"证据包编号：{artifact_id}").classes(
                    "an-mono text-xs an-muted break-all"
                )
            ui.label(
                f"正文来源 {included_count} 份 · 表格 SI 条目 {tabular_count} 条 · "
                f"{int(size.get('text_characters') or 0)} 字符 / 约 {int(size.get('approximate_tokens') or 0)} Tokens"
            ).classes("text-xs font-medium an-tabular")
            for out_path in outputs:
                try:
                    href = app_ctx.files.register(out_path)
                    name = Path(out_path).name
                    ui.link(f"下载 {name}", href + "?download=true").props("download")
                except ValueError:
                    pass
            json_view(exported, label="导出明细")
            ui.button("关闭", on_click=dlg.close).props("flat")
        state["export_dialog"] = dlg
        dlg.open()

    render_hits()
    render_reader()
    if state["query"].strip():
        ui.timer(0.05, action_guard(lambda: _run_search(state["query"])), once=True)
