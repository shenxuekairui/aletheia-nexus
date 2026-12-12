"""Compact split /results page: structured results, citation-synced SourceReader, revisions, export."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aletheia_nexus.workbench.web.components.action_guard import action_guard, json_view
from aletheia_nexus.workbench.web.components.revision_dialog import open_revision_dialog
from aletheia_nexus.workbench.web.components.source_reader import render_source_reader
from aletheia_nexus.workbench.web.components.status_chip import status_chip
from aletheia_nexus.workbench.web.presenters.results_presenter import (
    ResultsPresenter,
    format_citations_summary,
)


def render_results_page(
    app_ctx, query_params=None, artifact_id: str | None = None
) -> None:
    """Render left structured records/claims/issues/history paired with right SourceReader."""
    from nicegui import ui

    ctx = app_ctx.lease
    presenter = ResultsPresenter(ctx)
    qp = query_params or {}
    summaries = presenter.list_results()

    target_art = artifact_id or str(qp.get("artifact_id") or "")
    initial_path = ""
    if summaries:
        matched = next(
            (
                s
                for s in summaries
                if s.get("artifact_id") == target_art or s.get("id") == target_art
            ),
            summaries[0],
        )
        initial_path = str(matched.get("path") or "")

    state: dict[str, Any] = {
        "summaries": summaries,
        "selected_path": initial_path,
        "bundle": presenter.load_result(initial_path) if initial_path else None,
        "citation": None,
    }

    if qp.get("source") and state["bundle"]:
        state["citation"] = {
            "source_id": str(qp.get("source")),
            "page": int(qp.get("page") or 1),
            "quote": qp.get("quote") or None,
        }

    result_select: Any = None
    with ui.column().classes("w-full gap-4"):
        # Canvas-native Page Header
        with ui.element("div").classes("an-page-header w-full"):
            with ui.row().classes("items-center gap-3 grow min-w-0 flex-wrap"):
                with ui.column().classes("gap-0 shrink-0"):
                    ui.label("研究成果与分屏核对").classes("an-page-title")
                if summaries:
                    options = {s["path"]: s["display_label"] for s in summaries}
                    result_select = (
                        ui.select(
                            options,
                            value=state["selected_path"],
                            label="切换研究结果或修订版本",
                            on_change=action_guard(
                                lambda e: (
                                    _select_result(e.value)
                                    if e.value and e.value != state["selected_path"]
                                    else None
                                )
                            ),
                        )
                        .props("outlined dense")
                        .classes("min-w-[280px] grow max-w-xl")
                    )
                else:
                    ui.label("尚无已完成的研究成果。").classes("an-muted text-xs")
            if state["bundle"]:
                with ui.row().classes("gap-2 shrink-0"):
                    ui.button(
                        "导出结果包",
                        icon="download",
                        on_click=action_guard(lambda: _export_current()),
                    ).props("outline dense")
                    ui.button(
                        "基于此范围创建新任务",
                        icon="add_task",
                        on_click=action_guard(lambda: _clone_scope_to_research()),
                    ).props("color=primary dense")

        if not state["bundle"]:
            with ui.element("div").classes(
                "an-reading-sheet w-full p-8 flex flex-col items-center gap-2"
            ):
                ui.label("尚未生成研究结果文件").classes("text-base font-semibold")
                ui.label(
                    "可在科研检索或选材篮选定已解析论文后前往“研究任务”发起本地提取或模型分析。"
                ).classes("an-muted text-xs")
                ui.button(
                    "前往研究任务",
                    icon="science",
                    on_click=lambda: ui.navigate.to("/research"),
                ).props("color=primary dense")
            return

        with ui.element("div").classes("an-monograph-grid w-full"):
            left_col = ui.column().classes("w-full min-w-0 gap-3")
            right_col = ui.column().classes("w-full min-w-0 gap-3")

    def locate_citation(source_id: str, page: int = 1, quote: str | None = None):
        bundle = state["bundle"]
        if not bundle:
            return
        presenter.verify_citation_locator(bundle["path"], source_id)
        state["citation"] = {
            "source_id": source_id,
            "page": max(int(page or 1), 1),
            "quote": quote,
        }
        render_right()

    def render_right():
        right_col.clear()
        with right_col:
            bundle = state["bundle"]
            if not bundle:
                return
            cit = state["citation"]
            if cit is None and bundle["aliases"]:
                first_sid = next(iter(bundle["aliases"]))
                cit = {"source_id": first_sid, "page": 1, "quote": None}
                state["citation"] = cit
            if cit is None:
                with ui.element("div").classes("an-reading-sheet w-full p-5"):
                    ui.label("当前结果缺少可定位的来源文档。").classes(
                        "an-muted text-xs"
                    )
                return
            alias_info = bundle["aliases"].get(cit["source_id"])
            if alias_info is None:
                with ui.element("div").classes("an-reading-sheet w-full p-5"):
                    ui.label(f"未找到来源 ID：{cit['source_id']}").classes(
                        "an-warn-banner text-xs"
                    )
                return
            doc_cfg = presenter.verify_citation_locator(
                bundle["path"], cit["source_id"]
            )
            with ui.element("div").classes(
                "an-reading-sheet w-full p-5 flex flex-col gap-2 sticky top-[74px] max-lg:static"
            ):
                ui.label("原文核验").classes("an-tree-heading pt-0")
                embedded = ui.column().classes("w-full gap-2")
                render_source_reader(
                    ctx,
                    app_ctx.files,
                    doc_cfg,
                    page=int(cit["page"]),
                    title=f"{alias_info['alias']} · {alias_info['title']}",
                    container=embedded,
                    quote=cit.get("quote"),
                )

    def render_left():
        left_col.clear()
        with left_col:
            bundle = state["bundle"]
            if not bundle:
                return
            aliases = bundle["aliases"]
            field_types = {
                str(f["id"]): str(f.get("type") or "string")
                for f in bundle["raw"].get("task", {}).get("fields", [])
                if isinstance(f, dict) and f.get("id")
            }
            # Source alias legend strip inside clean monograph header
            with ui.element("div").classes(
                "an-reading-sheet w-full flex flex-col gap-3"
            ):
                with ui.element("div").classes(
                    "flex flex-col gap-2 bg-[var(--an-bg-subtle)] rounded-xl px-4 py-3 border border-[var(--an-border-hairline)]"
                ):
                    ui.label(
                        f"已锁定溯源材料 · 共 {len(aliases)} 份（点击定位右屏原页）"
                    ).classes("an-tree-heading pt-0")
                    with ui.row().classes("w-full gap-2 flex-wrap"):
                        for sid, info in aliases.items():
                            raw_t = str(info["title"])
                            short_t = (raw_t[:22] + "…") if len(raw_t) > 22 else raw_t
                            ui.button(
                                f"{info['alias']}：{short_t}",
                                on_click=action_guard(
                                    lambda s=sid: locate_citation(s, 1)
                                ),
                            ).props("outline dense size=sm no-caps").tooltip(
                                f"{raw_t} (source_id: {sid})"
                            )

                with (
                    ui.tabs()
                    .classes("an-mode-pills")
                    .props("dense no-caps inline-label") as rtabs
                ):
                    t_rec = ui.tab(f"结构化记录 ({len(bundle['records'])})")
                    t_clm = ui.tab(f"科学主张 ({len(bundle['claims'])})")
                    t_iss = ui.tab(
                        f"材料不足与诊断 ({len(bundle['requests']) + len(bundle['issues'])})",
                    )
                    t_his = ui.tab(f"修订历史 ({len(bundle['history_rows'])})")

                with ui.tab_panels(rtabs, value=t_rec).classes(
                    "w-full bg-transparent p-0"
                ):
                    # Records tab
                    with ui.tab_panel(t_rec).classes("p-0 flex flex-col"):
                        if not bundle["records"]:
                            ui.label("暂无结构化记录。").classes("an-muted text-xs p-5")
                        for rec in bundle["records"]:
                            rec_id = str(rec.get("id") or "")
                            with ui.element("div").classes(
                                "an-protocol-step flex flex-col gap-2"
                            ):
                                ui.label(f"结构化记录 · {rec_id}").classes(
                                    "an-tree-heading pt-0"
                                )
                                for fname, fobj in (rec.get("fields") or {}).items():
                                    if not isinstance(fobj, dict):
                                        continue
                                    f_status = str(fobj.get("status") or "unconfirmed")
                                    f_nature = fobj.get("nature")
                                    cits = fobj.get("citations") or []
                                    with ui.row().classes(
                                        "w-full items-start justify-between gap-2 py-2 border-t border-[var(--an-border-hairline)] text-xs"
                                    ):
                                        with ui.column().classes(
                                            "gap-0.5 min-w-0 flex-1"
                                        ):
                                            with ui.row().classes(
                                                "items-center gap-2 flex-wrap"
                                            ):
                                                ui.label(fname).classes("font-semibold")
                                                status_chip("science", f_status)
                                                if f_nature and str(f_nature) != str(
                                                    f_status
                                                ):
                                                    status_chip(
                                                        "science", str(f_nature)
                                                    )
                                            val_text = fobj.get("value")
                                            unit_text = (
                                                f" {fobj['unit']}"
                                                if fobj.get("unit")
                                                else ""
                                            )
                                            ui.label(
                                                f"值：{val_text}{unit_text}"
                                                if val_text is not None
                                                else "值：未报告 / 空"
                                            ).classes("font-medium")
                                            if fobj.get("raw_value"):
                                                ui.label(
                                                    f"原文拼写：{fobj['raw_value']}"
                                                ).classes("an-muted text-[11px]")
                                            if fobj.get("context"):
                                                ui.label(
                                                    f"说明：{fobj['context']}"
                                                ).classes("an-muted text-[11px]")
                                        with ui.row().classes(
                                            "gap-1 shrink-0 items-center"
                                        ):
                                            seen_cits: set[tuple[str, int]] = set()
                                            for c in cits:
                                                sid = str(c.get("source_id") or "")
                                                pg = int(c.get("page") or 1)
                                                if (sid, pg) in seen_cits:
                                                    continue
                                                seen_cits.add((sid, pg))
                                                if len(seen_cits) > 3:
                                                    break
                                                alias = (aliases.get(sid) or {}).get(
                                                    "alias"
                                                ) or sid[:8]
                                                ui.button(
                                                    f"{alias} P.{pg}",
                                                    on_click=action_guard(
                                                        lambda s=sid, p=pg, q=c.get("quote"): (
                                                            locate_citation(s, p, q)
                                                        )
                                                    ),
                                                ).props(
                                                    "flat dense size=sm color=primary"
                                                ).classes("an-tabular")
                                            ui.button(
                                                icon="edit",
                                                on_click=action_guard(
                                                    lambda r=rec, fn=fname, rid=rec_id, ft=field_types.get(fname, "string"): (
                                                        open_revision_dialog(
                                                            ctx,
                                                            bundle["path"],
                                                            target_kind="record",
                                                            target_key=rid,
                                                            original_item=r,
                                                            field_name=fn,
                                                            field_type=ft,
                                                            on_saved=lambda saved: (
                                                                _on_revision_saved(
                                                                    saved
                                                                )
                                                            ),
                                                        )
                                                    )
                                                ),
                                            ).props("flat round dense size=sm").tooltip(
                                                "创建不可变修订"
                                            )

                    # Claims tab
                    with ui.tab_panel(t_clm).classes("p-0 px-6 py-2 flex flex-col"):
                        if not bundle["claims"]:
                            ui.label("暂无独立主张条目。").classes(
                                "an-muted text-xs py-4"
                            )
                        for idx, claim in enumerate(bundle["claims"]):
                            cits = claim.get("citations") or []
                            with ui.element("div").classes(
                                "an-list-row w-full flex-col gap-1.5 text-xs"
                            ):
                                with ui.row().classes(
                                    "w-full items-start justify-between gap-2"
                                ):
                                    ui.label(
                                        f"主张 #{idx + 1} · {claim.get('text') or claim.get('statement') or ''}"
                                    ).classes(
                                        "an-serif text-[13.5px] font-semibold grow leading-relaxed"
                                    )
                                    ui.button(
                                        icon="edit",
                                        on_click=action_guard(
                                            lambda c=claim, i=idx: open_revision_dialog(
                                                ctx,
                                                bundle["path"],
                                                target_kind="claim",
                                                target_key=i,
                                                original_item=c,
                                                on_saved=lambda saved: (
                                                    _on_revision_saved(saved)
                                                ),
                                            )
                                        ),
                                    ).props("flat round dense size=sm")
                                ui.label(
                                    format_citations_summary(cits, aliases)
                                ).classes("an-muted text-[11px]")

                    # Requests & Issues tab
                    with ui.tab_panel(t_iss).classes("p-0 px-6 py-2 flex flex-col"):
                        if not bundle["requests"] and not bundle["issues"]:
                            ui.label("暂无材料不足请求或诊断条目。").classes(
                                "an-muted text-xs py-4"
                            )
                        if bundle["requests"]:
                            ui.label(
                                "材料不足请求（可触发补充研究计划，不自动调用模型）"
                            ).classes("an-section-kicker pt-2 pb-1")
                            for idx, req in enumerate(bundle["requests"]):
                                with ui.element("div").classes(
                                    "an-warn-banner w-full my-1.5 flex flex-col gap-1.5 text-xs"
                                ):
                                    ui.label(
                                        str(
                                            req.get("reason")
                                            or req.get("message")
                                            or req
                                        )
                                    ).classes("font-semibold")
                                    ui.button(
                                        "生成补充研究计划（不调用模型）",
                                        icon="playlist_add",
                                        on_click=action_guard(
                                            lambda i=idx: _trigger_supplement(i)
                                        ),
                                    ).props("outline dense color=primary")
                        for idx, issue in enumerate(bundle["issues"]):
                            with ui.element("div").classes(
                                "an-list-row w-full text-xs"
                            ):
                                with ui.row().classes(
                                    "w-full items-center justify-between"
                                ):
                                    ui.label(
                                        f"诊断 #{idx + 1} · {issue.get('detail') or issue.get('message') or issue.get('summary') or ''}"
                                    ).classes("grow")
                                    ui.button(
                                        icon="edit",
                                        on_click=action_guard(
                                            lambda iss=issue, i=idx: (
                                                open_revision_dialog(
                                                    ctx,
                                                    bundle["path"],
                                                    target_kind="issue",
                                                    target_key=i,
                                                    original_item=iss,
                                                    on_saved=lambda saved: (
                                                        _on_revision_saved(saved)
                                                    ),
                                                )
                                            )
                                        ),
                                    ).props("flat round dense size=sm")

                    # History tab
                    with ui.tab_panel(t_his).classes("p-0 px-6 py-2 flex flex-col"):
                        if not bundle["history_rows"]:
                            ui.label(
                                "当前为第 1 版原始结果，尚无派生修订记录。"
                            ).classes("an-muted text-xs py-4")
                        for h in bundle["history_rows"]:
                            with ui.element("div").classes(
                                "an-list-row w-full flex-col gap-1 text-xs"
                            ):
                                with ui.row().classes(
                                    "w-full items-center justify-between"
                                ):
                                    ui.label(
                                        f"{h['version']} · {h['target']} · {h['author']}"
                                    ).classes("font-semibold")
                                    status_chip(
                                        "human",
                                        "human_confirmed"
                                        if h["confirmed"] == "人工已确认"
                                        else "human_revised",
                                    )
                                ui.label(
                                    f"{h['authority']} · 原因：{h['reason']} · {h['at']}"
                                ).classes("an-muted")

            json_view(bundle["raw"], label="原始不可变结果 JSON（专家）")

    def _select_result(path: str):
        state["selected_path"] = path
        state["bundle"] = presenter.load_result(path)
        state["citation"] = None
        render_left()
        render_right()

    def _on_revision_saved(saved: dict[str, Any]):
        new_path = str(saved.get("result") or state["selected_path"])
        state["summaries"] = presenter.list_results()
        _select_result(new_path)
        if result_select is not None:
            result_select.options = {
                s["path"]: s["display_label"] for s in state["summaries"]
            }
            result_select.set_value(new_path)
            result_select.update()

    def _trigger_supplement(idx: int):
        envelope = presenter.create_supplement_task(state["selected_path"], idx)
        new_task = envelope["task"]
        paper_ids = presenter.material_paper_ids(state["selected_path"])
        app_ctx.basket.set_ids(paper_ids, mode="replace")
        app_ctx.drafts.save(
            "research_task_draft",
            {
                "task": new_task,
                "goal": new_task.get("objective") or "",
                "mode": new_task.get("mode") or "hybrid",
                "include_si": True,
                "document_ids": paper_ids,
            },
        )
        ui.notify("已生成未授权补充研究计划，正在跳转研究任务页", type="positive")
        ui.navigate.to("/research")

    def _clone_scope_to_research():
        task = state["bundle"]["raw"].get("task")
        paper_ids = presenter.material_paper_ids(state["selected_path"])
        app_ctx.basket.set_ids(paper_ids, mode="replace")
        if isinstance(task, dict):
            raw_mode = str(task.get("mode") or "local")
            mapped_mode = "parsed" if raw_mode == "deepseek" else raw_mode
            app_ctx.drafts.save(
                "research_task_draft",
                {
                    "task": task,
                    "goal": task.get("objective") or "",
                    "mode": mapped_mode,
                    "document_ids": paper_ids,
                },
            )
        ui.navigate.to("/research")

    def _export_current():
        with (
            ui.dialog() as dlg,
            ui.card().classes("an-modal-card w-[640px] max-w-[95vw] p-5 gap-3"),
        ):
            ui.label("导出研究成果与审计包").classes("text-lg font-bold")
            formats = (
                ui.select(
                    {
                        "markdown": "可读研究报告（Markdown）",
                        "csv": "结构化数据表（CSV）",
                        "jsonl": "逐行原生数据（JSONL）",
                        "html": "离线可视报告（HTML，可打印 PDF）",
                    },
                    value=["markdown", "csv", "jsonl"],
                    multiple=True,
                    label="导出格式",
                )
                .props("outlined use-chips")
                .classes("w-full")
            )
            ui.label(
                "选择 HTML 时嵌入本地原页，最多每份来源 6 页。无需模型调用。"
            ).classes("an-muted text-xs")
            output_area = ui.column().classes("w-full gap-2")

            def generate():
                if not formats.value:
                    ui.notify("请至少选择一种导出格式", type="warning")
                    return
                exported = presenter.export_bundle(
                    state["selected_path"], formats=list(formats.value)
                )
                links = [
                    (Path(p).name, app_ctx.files.register(p))
                    for p in exported.get("outputs", [])
                ]
                output_area.clear()
                with output_area:
                    ui.label("导出文件已生成").classes("font-semibold")
                    for name, href in links:
                        if name == "report.html":
                            ui.link(
                                "预览可视报告（可打印 / 保存 PDF）", href, new_tab=True
                            )
                        ui.link("下载 " + name, href + "?download=true").props(
                            "download"
                        )
                    for warning in exported.get("warnings", []):
                        ui.label(warning).classes("an-muted text-xs")
                    json_view(exported, label="导出汇总")

            ui.button(
                "生成导出文件", icon="download", on_click=action_guard(generate)
            ).props("color=primary")
            ui.button("关闭", on_click=dlg.close).props("flat")
        dlg.open()

    render_left()
    render_right()
