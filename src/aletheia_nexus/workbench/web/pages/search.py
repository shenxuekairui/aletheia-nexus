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

    handoff_raw = str(qp.get("ids") or "").strip()
    handoff_ids = (
        [s for s in handoff_raw.split(",") if s]
        if handoff_raw
        else list(
            (app_ctx.drafts.load("search_handoff") or {}).get("data", {}).get("ids")
            or []
        )
    )
    init_scope = str(
        qp.get("scope") or saved.get("scope") or ("handoff" if handoff_ids else "all")
    )

    state: dict[str, Any] = {
        "query": str(qp.get("q") or saved.get("query") or ""),
        "scope": init_scope
        if init_scope in {"handoff", "all", "basket", "collection"}
        else "all",
        "collection": saved.get("collection") or None,
        "include_si": bool(saved.get("include_si", True)),
        "mode": str(saved.get("mode") or "and"),
        "exact": bool(saved.get("exact", False)),
        "role": saved.get("role") or "",
        "section_type": saved.get("section_type") or "",
        "grouped_view": bool(saved.get("grouped_view", False)),
        "searching": False,
        "token": 0,
        "report": None,
        "active_hit": None,
    }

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
                ui.button(
                    "导出证据包",
                    icon="download",
                    on_click=action_guard(lambda: _export_pack()),
                ).props("outline dense")
                ui.button(
                    "命中加入选材篮",
                    icon="playlist_add",
                    on_click=action_guard(lambda: _add_hits_to_basket()),
                ).props("outline dense").classes("an-btn-soft-primary")
                ui.button(
                    "跳转 AI 研究",
                    icon="science",
                    on_click=action_guard(lambda: _go_research()),
                ).props("color=primary dense")

        with ui.element("div").classes("an-toolbar-surface w-full"):
            with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                q_input = (
                    ui.input(
                        placeholder="输入关键词或科学术语（Enter 检索）…",
                        value=state["query"],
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
                ui.select(
                    {
                        "all": "全库范围",
                        "basket": "当前选材篮",
                        "collection": "按固定集合",
                        **(
                            {"handoff": f"来自文献库交接 ({len(handoff_ids)} 篇)"}
                            if handoff_ids
                            else {}
                        ),
                    },
                    value=state["scope"],
                    label="检索范围",
                    on_change=lambda e: state.__setitem__("scope", e.value),
                ).props("outlined dense").classes("w-40 shrink-0")

                cols = presenter.collection_names()
                if cols:
                    ui.select(
                        cols,
                        value=state["collection"],
                        label="集合",
                        on_change=lambda e: state.__setitem__("collection", e.value),
                    ).props("outlined dense clearable").classes("w-36 shrink-0")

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
                    on_change=lambda e: state.__setitem__("mode", e.value),
                ).props("outlined dense").classes("w-32")
                ui.select(
                    {"": "正文 + SI", "ARTICLE": "仅正文", "SUPPLEMENT": "仅 SI"},
                    value=state["role"],
                    label="来源",
                    on_change=lambda e: state.__setitem__("role", e.value),
                ).props("outlined dense").classes("w-32")
                ui.checkbox(
                    "含 SI",
                    value=state["include_si"],
                    on_change=lambda e: state.__setitem__("include_si", bool(e.value)),
                ).props("dense")
                ui.checkbox(
                    "精确短语",
                    value=state["exact"],
                    on_change=lambda e: state.__setitem__("exact", bool(e.value)),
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
            report = state["report"]
            if report is None:
                ui.label("输入关键词后点击“检索”或按 Enter 开始本地全文搜索。").classes(
                    "an-muted text-xs py-4 border-t border-[var(--an-border-hairline)] w-full"
                )
                return
            hits = report.get("hits") or []
            with ui.row().classes(
                "w-full items-center justify-between gap-2 pb-1.5 border-b border-[var(--an-border-hairline)]"
            ):
                ui.label(
                    f"命中 {report.get('returned_hits', len(hits))} 段证据 · 覆盖 {report.get('paper_count', 0)} 篇"
                ).classes("text-xs font-semibold an-tabular")
                if report.get("interpretation"):
                    ui.label("?").classes("an-help-dot").tooltip(
                        str(report.get("interpretation"))
                    )

            if not hits:
                with ui.column().classes("w-full py-5 gap-1"):
                    ui.label("未命中匹配段落。").classes("font-semibold text-sm")
                    ui.label(
                        "可尝试切换 OR 逻辑、取消精确短语，或在文献库运行“本地解析”。"
                    ).classes("an-muted text-xs")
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
                        for h in grp["hits"][:5]:
                            _render_hit_button(h)
            else:
                for h in hits:
                    _render_hit_button(h)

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

    async def _run_search(query_val: str):
        if state["searching"]:
            return
        state["query"] = query_val
        state["token"] += 1
        req_token = state["token"]
        expected_root = str(ctx.library.root)
        presenter.save_draft(
            {
                "query": query_val,
                "scope": state["scope"],
                "collection": state["collection"],
                "include_si": state["include_si"],
                "mode": state["mode"],
                "exact": state["exact"],
                "role": state["role"],
                "grouped_view": state["grouped_view"],
            }
        )
        ids = presenter.resolve_scope_ids(
            state["scope"],
            handoff_ids=handoff_ids,
            basket_ids=app_ctx.basket.ids(),
            collection_name=state["collection"],
        )
        state["searching"] = True
        try:
            report = await run.io_bound(
                lambda: presenter.run_search(
                    query_val,
                    ids=ids,
                    include_si=state["include_si"],
                    mode=state["mode"],
                    exact=state["exact"],
                    role=state["role"] or None,
                    section_type=state["section_type"] or None,
                )
            )
            if not presenter.is_response_current(
                expected_root=expected_root,
                expected_token=req_token,
                current_token=state["token"],
            ):
                return
            state["report"] = report
            state["active_hit"] = (report.get("hits") or [None])[0]
            render_hits()
            render_reader()
        finally:
            state["searching"] = False

    def _matched_paper_rows() -> list[dict[str, Any]]:
        hits = (state["report"] or {}).get("hits") or []
        pids = list(dict.fromkeys(h["paper_id"] for h in hits if h.get("paper_id")))
        rows = [ctx.library.get(pid) for pid in pids]
        return [r for r in rows if r]

    def _add_hits_to_basket():
        rows = _matched_paper_rows()
        submit_catalog_sources(
            ctx,
            rows,
            lambda resolved: (
                app_ctx.basket.set_ids(resolved, mode="add"),
                ui.notify(
                    f"已将 {len(resolved)} 篇命中论文加入选材篮", type="positive"
                ),
            ),
            action_label="确认来源并加入选材篮",
        )

    def _go_research():
        rows = _matched_paper_rows()
        if rows:
            submit_catalog_sources(
                ctx,
                rows,
                lambda resolved: (
                    app_ctx.basket.set_ids(resolved, mode="replace"),
                    ui.navigate.to("/research"),
                ),
                action_label="锁定来源并进入研究",
            )
        else:
            ui.navigate.to("/research")

    def _export_pack():
        prev_dlg = state.pop("export_dialog", None)
        if prev_dlg is not None:
            try:
                prev_dlg.close()
                prev_dlg.delete()
            except Exception:
                pass
        hits = (state["report"] or {}).get("hits") or []
        exported = presenter.export_hits_pack(hits, context_pages=1)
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
