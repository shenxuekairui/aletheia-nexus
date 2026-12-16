"""Compact dual-pane /tasks center with 4-stage progress, human console, and rollback."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aletheia_nexus.workbench.task_view import task_cost_text
from aletheia_nexus.workbench.web.components.action_guard import action_guard, json_view
from aletheia_nexus.workbench.web.components.browser_diagnostic_card import (
    render_browser_diagnostic_cards,
)
from aletheia_nexus.workbench.web.components.interaction_console import (
    render_interaction_console,
)
from aletheia_nexus.workbench.web.components.recovery_dialog import open_refresh_dialog
from aletheia_nexus.workbench.web.components.si_inventory_panel import (
    render_si_inventory_panel,
)
from aletheia_nexus.workbench.web.components.stage_progress import render_stage_progress
from aletheia_nexus.workbench.web.components.status_chip import (
    job_status_chip,
    status_chip,
)
from aletheia_nexus.workbench.web.presenters.acquire_presenter import AcquirePresenter
from aletheia_nexus.workbench.web.presenters.tasks_presenter import (
    ATTENTION_STATUSES,
    TasksPresenter,
    group_tasks_for_queue,
)


def render_tasks_page(app_ctx, query_params=None) -> None:
    """Render live task monitoring, safe controls, SI inventories, and rollback history."""
    from nicegui import ui

    ctx = app_ctx.lease
    presenter = TasksPresenter(ctx)
    qp = query_params or {}
    init_filter = str(qp.get("filter") or "all")
    if init_filter == "interaction":
        init_filter = "attention"
    if init_filter not in {
        "all",
        "running",
        "paused",
        "attention",
        "completed",
        "cancelled",
        "done",
    }:
        init_filter = "all"

    req_job_id = str(qp.get("job") or "")
    initial_jobs = list(app_ctx.hub.latest_snapshot().get("jobs") or [])
    if not initial_jobs or (
        req_job_id
        and not any(str(j.get("id") or "") == req_job_id for j in initial_jobs)
    ):
        initial_jobs = list(ctx.jobs.list())

    state: dict[str, Any] = {
        "filter": init_filter,
        "query": str(qp.get("q") or ""),
        "selected_id": req_job_id or None,
        "jobs": initial_jobs,
        "rows_page": 1,
        "rows_show_all": False,
        "att_page": 1,
        "att_show_all": False,
    }

    def download_materials(job_id: str) -> None:
        url = presenter.prepared_report_url(job_id, app_ctx.files)
        if url:
            ui.download.from_url(url, f"本地原文材料-{job_id[:8]}.md")
        else:
            ui.notify(
                "无法核对这次任务的材料报告。请检查研究工作区中的文件，或重新整理原文材料。",
                type="warning",
            )

    def open_row_detail_dialog(row: dict[str, Any], job_obj: dict[str, Any]) -> None:
        diag = presenter.summarize_item_diagnostics(row)
        cov = diag["coverage"]
        kind = str(job_obj.get("kind") or row.get("job_kind") or "")
        cat_labels = {
            "incomplete": ("覆盖残缺 / 阻断", "danger"),
            "review": ("局部待核对", "warn"),
            "process": ("过程记录", "neutral"),
        }
        with (
            ui.dialog() as dialog,
            ui.card().classes("an-modal-card w-[780px] max-w-[96vw] p-5 gap-3"),
        ):
            with ui.row().classes("w-full items-start justify-between gap-2"):
                with ui.column().classes("gap-1 min-w-0 flex-1"):
                    ui.label(row.get("title") or row.get("id") or "单篇详情").classes(
                        "text-base font-bold leading-snug break-words"
                    )
                    with ui.row().classes("items-center gap-1.5 flex-wrap"):
                        job_status_chip(
                            job_obj,
                            row.get("status_dimension") or "acquisition",
                            row.get("display_status") or row.get("status"),
                        )
                        if row.get("reused") and row.get("reused_label"):
                            with (
                                ui.element("span")
                                .classes("an-status-chip tone-source")
                                .tooltip(row.get("reused_tooltip") or "")
                            ):
                                ui.icon("recycling", size="12px").props(
                                    "aria-hidden=true"
                                )
                                ui.label(str(row["reused_label"]))
                        if row.get("si_status") and row["si_status"] != "NOT_REQUESTED":
                            status_chip("supplement", row["si_status"])
                ui.button(icon="close", on_click=dialog.close).props(
                    "flat round dense size=sm"
                ).classes("shrink-0")

            # Coverage / summary block
            with ui.element("div").classes(
                "an-inset-panel w-full flex flex-col gap-1.5 text-xs"
            ):
                if kind == "parse":
                    if (
                        cov["parsed_pages"] is not None
                        and cov["total_pages"] is not None
                    ):
                        cov_line = f"页面覆盖：处理 {cov['parsed_pages']}/{cov['total_pages']} 页"
                        if cov["no_text_pages"]:
                            cov_line += (
                                f"（其中 {cov['no_text_pages']} 页无可提取文本）"
                            )
                        ui.label(cov_line).classes("font-semibold")
                    metrics: list[str] = []
                    if cov["text_characters"] is not None:
                        metrics.append(f"字符数：{cov['text_characters']:,}")
                    if cov["anchor_ratio"] is not None:
                        metrics.append(f"锚点覆盖：{cov['anchor_ratio'] * 100:.1f}%")
                    if cov["ocr_blocks"] is not None:
                        metrics.append(f"OCR 块：{cov['ocr_blocks']}")
                    if cov["parser_version"]:
                        metrics.append(f"解析器：v{cov['parser_version']}")
                    if metrics:
                        ui.label(" · ".join(metrics)).classes("an-muted")
                    if cov["manual_review_required"] and row.get("status") == "PARSED":
                        ui.label(
                            "状态说明：已完成全部物理页解析，局部内容待核对（覆盖率不代表全文内容绝对完整）。"
                        ).classes("text-[var(--an-accent-amber)] font-medium")
                    if cov["artifact_path"]:
                        ui.label(f"解析工件：{cov['artifact_path']}").classes(
                            "an-muted break-all an-mono text-[11px]"
                        )
                elif diag["translation_info"] is not None:
                    ti = diag["translation_info"]
                    ui.label(f"原始标题：{ti['original'] or '—'}").classes(
                        "font-medium"
                    )
                    ui.label(
                        f"原中文译名：{ti['previous_title_zh'] or '（无）'}"
                        + (
                            f" · 来源：{ti['previous_source']}"
                            if ti["previous_source"]
                            else ""
                        )
                    ).classes("an-muted")
                    ui.label(
                        f"当前中文译名：{ti['new_title_zh'] or '（未写入）'}"
                    ).classes("font-semibold")
                    if isinstance(ti["override_policy"], dict):
                        pol = ti["override_policy"]
                        ui.label(
                            f"覆盖策略：忽略缓存重译={'是' if pol.get('force') else '否'} · "
                            f"允许覆盖人工译名={'是' if pol.get('override_manual') else '否'}"
                        ).classes("an-muted")
                    if ti["error"] == "untranslated_title_output":
                        ui.label(
                            ti["detail"]
                            or "模型返回结果未包含有效中文译名，已拒绝写入有效缓存；若为纯化学式/编号标题建议人工核对填写。"
                        ).classes("text-[var(--an-accent-amber)] font-medium")
                else:
                    if row.get("reason"):
                        ui.label(row["reason"]).classes("font-medium")
                    meta_bits = []
                    if kind == "si_acquisition":
                        if row.get("reused_count"):
                            meta_bits.append(f"已复用 {row['reused_count']} 份")
                        if row.get("inventory_rebuilt"):
                            meta_bits.append("已重建本地 SI 清单")
                        if row.get("needs_network"):
                            meta_bits.append("仍需联网核对")
                    if row.get("source"):
                        meta_bits.append(f"来源：{row['source']}")
                    if row.get("attempts") is not None:
                        meta_bits.append(f"尝试次数：{row['attempts']}")
                    if row.get("folder"):
                        meta_bits.append(f"目录：{row['folder']}")
                    if meta_bits:
                        ui.label(" · ".join(meta_bits)).classes("an-muted")
                if row.get("detail") and kind == "parse":
                    ui.label(f"说明：{row['detail']}").classes("an-muted break-words")

            # Errors (sanitized ordinary Chinese mapping; raw payloads live in expert JSON below)
            if diag["errors"]:
                with ui.element("div").classes(
                    "w-full p-3 rounded-lg border border-red-300 bg-red-50/60 flex flex-col gap-1 text-xs"
                ):
                    ui.label(f"错误诊断（{len(diag['errors'])} 项）").classes(
                        "font-semibold text-red-800"
                    )
                    for err in diag["errors"]:
                        page_txt = f"（第 {err['page']} 页）" if err.get("page") else ""
                        stage_prefix = "SI 阶段 · " if err.get("stage") == "si" else ""
                        label_txt = err.get("label") or err["code"]
                        ui.label(
                            f"• {stage_prefix}{label_txt}{page_txt}：{err['detail'] or '详见专家 JSON'}"
                        ).classes("text-red-900 break-words")

            if diag.get("historical_notes"):
                with ui.element("div").classes(
                    "w-full p-2.5 rounded-lg border border-[var(--an-border-hairline)] bg-[var(--an-bg-subtle)] flex flex-col gap-1 text-xs"
                ):
                    ui.label("历史过程提示（非当前失败）").classes(
                        "font-semibold an-muted"
                    )
                    for note in diag["historical_notes"]:
                        ui.label(f"• {note['detail']}").classes("an-muted break-words")

            # Grouped Chinese warning diagnostics
            if diag["warning_groups"]:
                with ui.column().classes("w-full gap-1.5 max-h-64 overflow-y-auto"):
                    ui.label(
                        f"结构化诊断与核对建议（共 {sum(g['count'] for g in diag['warning_groups'])} 条）"
                    ).classes("font-semibold text-xs")
                    for grp in diag["warning_groups"]:
                        cat_text, cat_tone = cat_labels.get(
                            grp["category"], ("提示", "neutral")
                        )
                        page_parts: list[str] = []
                        if grp["pages"]:
                            page_parts.append(
                                "第 " + "、".join(str(p) for p in grp["pages"]) + " 页"
                            )
                        if grp["has_unrecorded_page"]:
                            page_parts.append("页码未单独记录（见原始说明）")
                        page_summary = "；".join(page_parts) if page_parts else "整篇"
                        with ui.element("div").classes(
                            "w-full p-2.5 rounded-lg border border-[var(--an-border-hairline)] bg-[var(--an-bg-subtle)] flex flex-col gap-1 text-xs"
                        ):
                            with ui.row().classes(
                                "w-full items-center justify-between gap-2 flex-wrap"
                            ):
                                ui.label(
                                    f"{grp['label']}（{grp['count']} 处）"
                                ).classes("font-semibold")
                                with ui.element("span").classes(
                                    f"an-status-chip tone-{cat_tone}"
                                ):
                                    ui.label(cat_text)
                            ui.label(
                                f"涉及位置：{page_summary} · 警告码：{grp['code']}"
                            ).classes("an-muted text-[11px]")
                            ui.label(f"建议：{grp['advice']}").classes("text-[11px]")

                if diag["by_page"]:
                    with ui.expansion(
                        f"按页汇总查看（{len(diag['by_page'])} 组）", icon="menu_book"
                    ).classes("an-advanced-panel w-full"):
                        for bucket in diag["by_page"]:
                            ui.label(bucket["page_label"]).classes(
                                "font-semibold text-xs mt-1"
                            )
                            for entry in bucket["items"]:
                                ui.label(
                                    f"  - [{entry['code']}] {entry['label']}"
                                    + (
                                        f"：{entry['detail']}"
                                        if entry["detail"]
                                        else ""
                                    )
                                ).classes("text-[11px] an-muted break-words")

            raw_for_expert = row.get("raw_item")
            if raw_for_expert is None:
                res_items = (job_obj.get("result") or {}).get("items")
                if isinstance(res_items, list):
                    raw_for_expert = next(
                        (
                            it
                            for it in res_items
                            if isinstance(it, dict)
                            and str(it.get("id") or it.get("item_id") or "")
                            == str(row.get("id") or "")
                        ),
                        None,
                    )
            json_view(raw_for_expert or row, label="原始单篇诊断 JSON（专家）")

            with ui.row().classes("w-full justify-between items-center mt-1"):
                if diag["paper_id"]:
                    pid = str(diag["paper_id"])
                    ui.button(
                        "在文献库打开",
                        icon="open_in_new",
                        on_click=lambda target_pid=pid: (
                            dialog.close(),
                            ui.navigate.to(f"/library?paper={quote(target_pid)}"),
                        ),
                    ).props("color=primary outline dense")
                else:
                    ui.element("span")
                ui.button("关闭", on_click=dialog.close).props("flat")

        dialog.open()

    container = ui.element("div").classes("w-full flex flex-col gap-3")

    def render_body():
        if getattr(container, "is_deleted", False):
            return
        jobs = state["jobs"]
        filtered = presenter.filter_jobs(
            jobs,
            status_filter=state["filter"],
            query=state["query"],
        )
        selected_job = next(
            (j for j in filtered if str(j.get("id")) == state["selected_id"]), None
        )
        if selected_job is None and filtered:
            selected_job = next(
                (j for j in filtered if j.get("status") == "INTERACTION_REQUIRED"),
                next(
                    (j for j in filtered if j.get("status") == "RUNNING"),
                    filtered[0],
                ),
            )
            state["selected_id"] = str(selected_job.get("id"))

        attention_count = sum(1 for j in jobs if j.get("status") in ATTENTION_STATUSES)

        container.clear()
        with container:
            # Canvas-native editorial header + segmented status pills
            with ui.element("div").classes("an-page-header w-full"):
                with ui.row().classes("items-center gap-2.5 flex-wrap"):
                    with ui.column().classes("gap-0"):
                        ui.label("任务执行与续取监控").classes("an-page-title")
                    ui.label(f"共 {len(jobs)} 项 · 显示 {len(filtered)} 项").classes(
                        "an-count-pill"
                    )
                with ui.row().classes("items-center gap-2.5 flex-wrap"):
                    with ui.element("div").classes("an-segmented"):
                        for key, label in (
                            ("all", "全部"),
                            ("running", "运行中"),
                            ("paused", "已暂停"),
                            ("attention", "需处理"),
                            ("completed", "已完成"),
                            ("done", "历史"),
                        ):
                            seg_cls = "an-seg-btn" + (
                                " is-active" if state["filter"] == key else ""
                            )
                            with (
                                ui.element("button")
                                .props("type=button")
                                .classes(seg_cls)
                                .on(
                                    "click",
                                    lambda k=key: (
                                        state.update(filter=k),
                                        render_body(),
                                    ),
                                )
                            ):
                                if key == "attention" and attention_count > 0:
                                    ui.element("span").classes("an-seg-dot")
                                ui.label(label)
                    q_input = (
                        ui.input(
                            placeholder="搜索任务、DOI、阶段…",
                            value=state["query"],
                        )
                        .props("outlined dense clearable")
                        .classes("w-52")
                    )
                    q_input.on(
                        "keydown",
                        lambda: (
                            state.update(query=q_input.value or ""),
                            render_body(),
                        ),
                        js_handler="""(e) => {
                            if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) {
                                e.preventDefault();
                                emit(e);
                            }
                        }""",
                    )
                    ui.button(
                        icon="refresh",
                        on_click=action_guard(
                            lambda: (
                                state.update(jobs=ctx.jobs.list()),
                                render_body(),
                            )
                        ),
                    ).props("outline dense").tooltip("刷新任务状态")

            # Dual pane: left hairline-ruled task queue | right white detail sheet
            with ui.element("div").classes("an-tasks-shell w-full"):
                with ui.element("aside").classes("an-task-list"):
                    ui.label("任务队列").classes("an-tree-heading pt-0")
                    if not filtered:
                        ui.label("当前筛选下无任务。").classes("an-muted text-xs py-2")
                    else:
                        kind_labels = {
                            "acquisition": "获取",
                            "acquire": "获取",
                            "si_acquisition": "SI 获取",
                            "import": "导入",
                            "parse": "解析",
                            "translation": "标题翻译",
                            "translate": "标题翻译",
                            "research": "研究",
                            "research_plan": "规划",
                            "rename": "重命名",
                            "organization_rename": "重命名",
                            "organize": "整理",
                            "rollback": "回滚",
                            "input_normalization": "输入整理",
                        }
                        non_empty_buckets = group_tasks_for_queue(filtered)
                        show_group_headers = (
                            len(non_empty_buckets) > 1 or len(filtered) > 2
                        )
                        for group_title, group_rows in non_empty_buckets:
                            if show_group_headers:
                                with ui.element("div").classes("an-queue-group-label"):
                                    ui.label(group_title)
                                    ui.label(str(len(group_rows))).classes("an-tabular")
                            for j in group_rows:
                                card = presenter.job_summary_card(j)
                                sel = card["id"] == state["selected_id"]
                                cls = "an-queue-card" + (" is-selected" if sel else "")
                                st = str(card["status"] or "")
                                kind_lbl = kind_labels.get(
                                    str(j.get("kind") or ""), "任务"
                                )
                                prog = card["progress"]
                                pct = int(prog["pct"])
                                bar_cls = "an-queue-mini-bar" + (
                                    " is-human"
                                    if st
                                    in {
                                        "INTERACTION_REQUIRED",
                                        "PAUSED",
                                        "PAUSE_REQUESTED",
                                        "CANCEL_REQUESTED",
                                    }
                                    else (
                                        " is-done"
                                        if st in {"COMPLETED", "DONE"}
                                        else ""
                                    )
                                )
                                with (
                                    ui.element("button")
                                    .classes(cls)
                                    .on(
                                        "click",
                                        lambda jid=card["id"]: (
                                            state.update(
                                                selected_id=jid,
                                                rows_page=1,
                                                rows_show_all=False,
                                                att_page=1,
                                                att_show_all=False,
                                            ),
                                            render_body(),
                                        ),
                                    )
                                ):
                                    with ui.row().classes(
                                        "w-full items-center justify-between gap-1.5 flex-nowrap"
                                    ):
                                        ui.label(kind_lbl).classes(
                                            "an-queue-kind-pill shrink-0"
                                        )
                                        job_status_chip(
                                            j,
                                            card["status_spec"].dimension,
                                            card["status_spec"].code,
                                        )
                                    ui.label(card["label"]).classes(
                                        "text-[13px] font-semibold leading-snug text-left line-clamp-2 w-full"
                                    )
                                    with ui.row().classes(
                                        "w-full items-center justify-between gap-1.5 flex-nowrap"
                                    ):
                                        ui.label(card["stage_text"]).classes(
                                            "an-muted text-[11px] line-clamp-1 leading-snug grow min-w-0 text-left"
                                        )
                                        ui.label(f"{prog['text']} · {pct}%").classes(
                                            "an-muted text-[11px] an-tabular shrink-0"
                                        )
                                    if card.get("resume_of"):
                                        ui.label(
                                            f"恢复自 #{str(card['resume_of'])[:8]}"
                                        ).classes(
                                            "an-muted text-[10px] an-mono text-left w-full"
                                        )
                                    with ui.element("div").classes(bar_cls):
                                        ui.element("span").style(f"width: {pct}%")

                with ui.column().classes("w-full min-w-0 gap-3"):
                    if selected_job is None:
                        with ui.card().classes("an-card w-full p-6 items-center gap-2"):
                            ui.label("尚无后台任务记录").classes("font-semibold")
                            ui.label(
                                "当发起论文获取、独立 SI 获取、本地导入或 AI 研究后，此处实时展示进度与断点控制。"
                            ).classes("an-muted text-xs")
                            ui.button(
                                "前往获取论文",
                                icon="cloud_download",
                                on_click=lambda: ui.navigate.to("/acquire"),
                            ).props("color=primary dense")
                    else:
                        details = presenter.job_details(selected_job)
                        job_obj = details["job"]
                        controls = details["controls"]
                        jid = str(job_obj.get("id") or "")

                        with ui.card().classes("an-card w-full p-4 gap-3"):
                            with ui.row().classes(
                                "w-full items-center justify-between gap-2 flex-wrap"
                            ):
                                with ui.column().classes("gap-1"):
                                    ui.label(
                                        job_obj.get("label")
                                        or job_obj.get("kind")
                                        or jid
                                    ).classes("text-base font-bold")
                                    with ui.row().classes(
                                        "items-center gap-2 flex-wrap"
                                    ):
                                        with (
                                            ui.element("button")
                                            .props("type=button")
                                            .classes("an-id-badge")
                                            .tooltip(f"点击复制完整任务 ID：{jid}")
                                            .on(
                                                "click",
                                                lambda full_id=jid: (
                                                    ui.run_javascript(
                                                        f"navigator.clipboard?.writeText({json.dumps(full_id)});"
                                                    ),
                                                    ui.notify(
                                                        "已复制完整任务 ID",
                                                        type="positive",
                                                    ),
                                                ),
                                            )
                                        ):
                                            ui.icon("content_copy", size="12px").props(
                                                "aria-hidden=true"
                                            )
                                            ui.label(f"#{jid[:8]}")
                                        ui.label(
                                            details["progress"].get("summary_label")
                                            or f"进度 {details['progress']['text']}（{details['progress']['pct']}%）"
                                        ).classes("an-count-pill an-tabular")
                                        ui.label(details["stage_text"]).classes(
                                            "an-muted text-xs"
                                        )
                                job_status_chip(
                                    job_obj,
                                    details["status_spec"].dimension,
                                    details["status_spec"].code,
                                )

                            if details["status_spec"].code == "PREPARED":
                                ui.button(
                                    "下载原文材料（Markdown）",
                                    icon="download",
                                    on_click=action_guard(
                                        lambda task_id=jid: download_materials(task_id)
                                    ),
                                ).props("outline dense").tooltip(
                                    "报告包含原文片段和本机 PDF 路径，请谨慎分享。"
                                )

                            lineage = details["lineage"]
                            if lineage.get("has_lineage"):
                                with ui.element("div").classes(
                                    "an-inset-panel w-full flex flex-wrap items-center gap-2 text-xs"
                                ):
                                    ui.label("恢复谱系").classes(
                                        "font-semibold shrink-0"
                                    )
                                    if lineage.get("resume_of"):
                                        parent_id = str(lineage["resume_of"])
                                        has_parent = any(
                                            str(item.get("id") or "") == parent_id
                                            for item in jobs
                                        )
                                        if has_parent:
                                            ui.button(
                                                f"父任务 #{parent_id[:8]}",
                                                icon="call_split",
                                                on_click=lambda pid=parent_id: (
                                                    state.update(
                                                        selected_id=pid,
                                                        filter="all",
                                                        rows_page=1,
                                                        rows_show_all=False,
                                                        att_page=1,
                                                        att_show_all=False,
                                                    ),
                                                    render_body(),
                                                ),
                                            ).props(
                                                "flat dense size=sm color=primary"
                                            ).tooltip(f"点击跳转到父任务：{parent_id}")
                                        else:
                                            ui.label(
                                                f"父任务：#{parent_id[:8]}"
                                            ).classes("an-meta-pill an-mono").tooltip(
                                                parent_id
                                            )
                                    if lineage.get("lineage_root_id"):
                                        root_id = str(lineage["lineage_root_id"])
                                        ui.label(f"谱系根任务：#{root_id[:8]}").classes(
                                            "an-meta-pill an-mono"
                                        ).tooltip(root_id)
                                    if lineage.get("recovery_scope_label"):
                                        ui.label(
                                            f"恢复范围：{lineage['recovery_scope_label']}"
                                        ).classes("an-meta-pill").tooltip(
                                            str(lineage.get("recovery_scope") or "")
                                        )
                                    if lineage.get("checkpoint_source"):
                                        ckpt_src = str(lineage["checkpoint_source"])
                                        ui.label(
                                            f"检查点来源：{Path(ckpt_src).name}"
                                        ).classes("an-meta-pill an-mono").tooltip(
                                            ckpt_src
                                        )

                            render_stage_progress(job_obj)

                            if details.get("needs_review") or (
                                isinstance(details.get("live_evidence"), dict)
                                and details["live_evidence"].get("degraded")
                            ):
                                with ui.element("div").classes(
                                    "an-warn-banner w-full flex flex-col gap-1.5 text-xs"
                                ):
                                    with ui.row().classes(
                                        "items-center gap-2 flex-wrap"
                                    ):
                                        ui.icon("rate_review", size="18px").props(
                                            "aria-hidden=true"
                                        )
                                        ui.label(
                                            details.get("guidance")
                                            or details.get("needs_review_notice")
                                            or (
                                                "独立 SI 附件来源回执、提交冲突或归属证据需要人工核对；正文保持未请求。"
                                                if details.get("is_standalone_si")
                                                else (
                                                    "库内关联 SI 核对 / 补取（未重下正文）发现附件、来源回执或正文绑定证据需要人工核对；请核对文件或打开恢复预览。"
                                                    if details.get("is_bound_paper_ids")
                                                    else "正文或 SI 证据已发生变化，需要重新核对；请核对文件或打开恢复预览。"
                                                )
                                            )
                                        ).classes("font-medium")
                                    live_ev = details.get("live_evidence")
                                    if isinstance(live_ev, dict) and live_ev.get(
                                        "issue_codes"
                                    ):
                                        with ui.row().classes("gap-1 flex-wrap pl-6"):
                                            for code in live_ev["issue_codes"][:5]:
                                                status_chip("supplement", code)

                            elif details.get("coverage_update"):
                                ui.label(details["coverage_update"]).classes(
                                    "an-info-banner w-full text-xs"
                                )

                            if job_obj.get("kind") == "si_acquisition" and (
                                details.get("inventory_rebuilt")
                                or details.get("needs_network")
                                or details.get("reused_count")
                                or details.get("saved_count")
                                or details.get("conflict_count")
                            ):
                                si_bits: list[str] = []
                                if details.get("is_bound_paper_ids"):
                                    si_bits.append(
                                        "库内关联 SI 核对 / 补取（未重下正文）"
                                    )
                                if details.get("saved_count"):
                                    si_bits.append(
                                        f"新保存 {details['saved_count']} 份"
                                    )
                                if details.get("reused_count"):
                                    si_bits.append(
                                        f"已复用 {details['reused_count']} 份"
                                    )
                                if details.get("conflict_count"):
                                    si_bits.append(
                                        f"文件冲突 {details['conflict_count']} 项（已保留原件）"
                                    )
                                if details.get("inventory_rebuilt"):
                                    si_bits.append("已重建本地 SI 清单")
                                if details.get("needs_network"):
                                    si_bits.append(
                                        "存量已恢复、仍需联网核对"
                                        if (
                                            details.get("reused_count")
                                            or details.get("inventory_rebuilt")
                                        )
                                        else "仍需联网核对"
                                    )
                                if not details.get("is_bound_paper_ids"):
                                    si_bits.append("正文未请求（NOT_REQUESTED）")
                                ui.label(" · ".join(si_bits)).classes(
                                    (
                                        "an-warn-banner"
                                        if (
                                            details.get("needs_network")
                                            or details.get("conflict_count")
                                        )
                                        else "an-info-banner"
                                    )
                                    + " w-full text-xs"
                                )

                            if details.get("persistence_incomplete"):
                                with ui.element("div").classes(
                                    "an-warn-banner w-full flex items-center gap-2 text-xs"
                                ):
                                    ui.icon("save_as", size="18px").props(
                                        "aria-hidden=true"
                                    )
                                    ui.label(
                                        details.get("persistence_incomplete_notice")
                                        or "已交付 SI 附件与单件回执，但批次清单持久化未完成；恢复权限后可从恢复入口重建清单，无需重复下载。"
                                    ).classes("font-medium")

                            # Safe control actions
                            def run_control(act: str):
                                presenter.validate_and_control(jid, act)
                                state["jobs"] = ctx.jobs.list()
                                render_body()

                            with ui.row().classes(
                                "w-full items-center gap-2 flex-wrap"
                            ):
                                if controls["pause"]:
                                    ui.button(
                                        "安全暂停",
                                        icon="pause",
                                        on_click=action_guard(
                                            lambda: run_control("pause")
                                        ),
                                    ).props("outline dense")
                                if controls["resume"]:
                                    ui.button(
                                        "恢复执行",
                                        icon="play_arrow",
                                        on_click=action_guard(
                                            lambda: run_control("resume")
                                        ),
                                    ).props("color=primary dense")
                                if controls["cancel"]:
                                    ui.button(
                                        "安全取消",
                                        icon="cancel",
                                        on_click=action_guard(
                                            lambda: run_control("cancel")
                                        ),
                                    ).props("flat dense color=negative")
                                if controls["retry_acq"]:
                                    ui.button(
                                        "前往获取页恢复重试 / 补 SI",
                                        icon="replay",
                                        on_click=lambda r=jid: ui.navigate.to(
                                            f"/acquire?retry={r}"
                                        ),
                                    ).props("outline dense")
                                if (
                                    job_obj.get("kind")
                                    in {"acquisition", "acquire", "si_acquisition"}
                                    and job_obj.get("status") == "COMPLETED"
                                ):
                                    ui.button(
                                        "核对证据 / 检查 SI",
                                        icon="fact_check",
                                        on_click=lambda r=jid: ui.navigate.to(
                                            f"/acquire?retry={r}"
                                        ),
                                    ).props("outline dense").tooltip(
                                        "重新核对当前磁盘文件、来源回执与清单；仅补齐缺失或重查 SI，不重新下载已验证正文"
                                    )
                                if controls.get("refresh_acq"):
                                    ui.button(
                                        "重新获取（忽略缓存）",
                                        icon="refresh",
                                        on_click=action_guard(
                                            lambda target_job=job_obj: (
                                                open_refresh_dialog(
                                                    AcquirePresenter(ctx),
                                                    target_job,
                                                    on_submitted=lambda new_job: (
                                                        state.update(
                                                            jobs=ctx.jobs.list(),
                                                            selected_id=str(
                                                                new_job.get("id") or ""
                                                            ),
                                                        ),
                                                        render_body(),
                                                    ),
                                                )
                                            )
                                        ),
                                    ).props("outline dense")
                                if controls["is_atomic_rename"]:
                                    ui.label(
                                        "正在执行文件改名/回滚原子事务，运行期间禁止强行暂停或取消。"
                                    ).classes("an-muted text-xs")

                        # Human interaction continuation console
                        render_interaction_console(
                            ctx,
                            job_obj,
                            controls=controls,
                            on_control=lambda _: (
                                state.update(jobs=ctx.jobs.list()),
                                render_body(),
                            ),
                        )

                        # Closed-code browser diagnostics
                        render_browser_diagnostic_cards(
                            job_obj,
                            on_retry_open=lambda r=jid: ui.navigate.to(
                                f"/acquire?retry={r}"
                            ),
                        )

                        # Supplement inventory reconciliation panels
                        for inv in details["inventories"]:
                            render_si_inventory_panel(inv)

                        # Per-paper & per-attachment rows + cost summary
                        if details["rows"]:
                            paged = presenter.paginate_rows(
                                details["rows"],
                                page=state["rows_page"],
                                page_size=30,
                                show_all=state["rows_show_all"],
                            )
                            state["rows_page"] = paged["page"]
                            with ui.card().classes("an-card w-full p-4 gap-2"):
                                with ui.row().classes(
                                    "w-full items-center justify-between gap-2 flex-wrap"
                                ):
                                    ui.label(
                                        f"逐文献处理明细（{paged['total']} 条 · 点击任意行查看详情）"
                                    ).classes("font-bold text-sm")
                                    if details.get("reused_summary"):
                                        ui.label(
                                            str(details["reused_summary"])
                                        ).classes("an-muted text-xs")
                                for row in paged["items"]:
                                    with (
                                        ui.row()
                                        .classes(
                                            "an-task-detail-row w-full items-center justify-between gap-2 py-1.5 px-2 -mx-2 rounded-md border-b border-[var(--an-border-subtle)] text-xs cursor-pointer hover:bg-[var(--an-bg-subtle)]"
                                        )
                                        .on(
                                            "click",
                                            action_guard(
                                                lambda r=row, j=job_obj: (
                                                    open_row_detail_dialog(r, j)
                                                )
                                            ),
                                        )
                                    ):
                                        with ui.column().classes(
                                            "gap-0 min-w-0 flex-1"
                                        ):
                                            ui.label(row["title"]).classes(
                                                "font-semibold truncate"
                                            )
                                            if row.get("reason"):
                                                ui.label(row["reason"]).classes(
                                                    "an-muted text-[11px]"
                                                )
                                        with ui.row().classes(
                                            "gap-1 shrink-0 items-center"
                                        ):
                                            if row.get("reused") and row.get(
                                                "reused_label"
                                            ):
                                                with (
                                                    ui.element("span")
                                                    .classes(
                                                        "an-status-chip tone-source"
                                                    )
                                                    .tooltip(
                                                        row.get("reused_tooltip") or ""
                                                    )
                                                ):
                                                    ui.icon(
                                                        "recycling", size="12px"
                                                    ).props("aria-hidden=true")
                                                    ui.label(str(row["reused_label"]))
                                            job_status_chip(
                                                job_obj,
                                                row.get("status_dimension")
                                                or "acquisition",
                                                row.get("display_status")
                                                or row["status"],
                                            )
                                            if (
                                                row.get("si_status")
                                                and row["si_status"] != "NOT_REQUESTED"
                                            ):
                                                status_chip(
                                                    "supplement", row["si_status"]
                                                )
                                            ui.icon(
                                                "chevron_right", size="16px"
                                            ).classes("an-muted shrink-0").props(
                                                "aria-hidden=true"
                                            )

                                if paged["total"] > paged["page_size"]:
                                    with ui.row().classes(
                                        "w-full items-center justify-between gap-2 pt-2 text-xs flex-wrap"
                                    ):
                                        ui.label(
                                            f"当前显示第 {paged['start']}–{paged['end']} 条，共 {paged['total']} 条"
                                        ).classes("an-muted")
                                        with ui.row().classes("items-center gap-1.5"):
                                            if not paged["show_all"]:
                                                prev_btn = ui.button(
                                                    "上一页",
                                                    on_click=lambda p=paged["page"] - 1: (
                                                        state.update(
                                                            rows_page=max(1, p)
                                                        ),
                                                        render_body(),
                                                    ),
                                                ).props("outline dense size=sm")
                                                if paged["page"] <= 1:
                                                    prev_btn.disable()
                                                ui.label(
                                                    f"第 {paged['page']} / {paged['total_pages']} 页"
                                                ).classes("an-muted px-1 an-tabular")
                                                next_btn = ui.button(
                                                    "下一页",
                                                    on_click=lambda p=paged["page"] + 1, tp=paged["total_pages"]: (
                                                        state.update(
                                                            rows_page=min(tp, p)
                                                        ),
                                                        render_body(),
                                                    ),
                                                ).props("outline dense size=sm")
                                                if (
                                                    paged["page"]
                                                    >= paged["total_pages"]
                                                ):
                                                    next_btn.disable()
                                                ui.button(
                                                    f"显示全部（{paged['total']} 条）",
                                                    on_click=lambda: (
                                                        state.update(
                                                            rows_show_all=True
                                                        ),
                                                        render_body(),
                                                    ),
                                                ).props(
                                                    "flat dense size=sm color=primary"
                                                )
                                            else:
                                                ui.button(
                                                    "收起分页",
                                                    on_click=lambda: (
                                                        state.update(
                                                            rows_show_all=False,
                                                            rows_page=1,
                                                        ),
                                                        render_body(),
                                                    ),
                                                ).props("outline dense size=sm")

                        if details["attachment_rows"]:
                            att_paged = presenter.paginate_rows(
                                details["attachment_rows"],
                                page=state["att_page"],
                                page_size=30,
                                show_all=state["att_show_all"],
                            )
                            state["att_page"] = att_paged["page"]
                            with ui.card().classes("an-card w-full p-4 gap-2"):
                                ui.label(
                                    f"附件与 SI 明细（{att_paged['total']} 条）"
                                ).classes("font-bold text-sm")
                                for att in att_paged["items"]:
                                    with ui.row().classes(
                                        "w-full items-center justify-between gap-2 py-1 border-b border-[var(--an-border-subtle)] text-xs"
                                    ):
                                        with ui.column().classes(
                                            "gap-0 min-w-0 flex-1"
                                        ):
                                            ui.label(
                                                f"{att['title']} · {att['filename']}"
                                            ).classes("truncate")
                                            if att.get("reason"):
                                                ui.label(att["reason"]).classes(
                                                    "an-muted text-[11px]"
                                                )
                                            if att.get("resolved_path"):
                                                ui.label(
                                                    f"当前路径：{att['resolved_path']}"
                                                ).classes(
                                                    "an-muted text-[11px] break-all"
                                                )
                                            elif att.get("historical_path"):
                                                ui.label(
                                                    f"历史路径（当前位置未找到文件）：{att['historical_path']}"
                                                ).classes(
                                                    "an-muted text-[11px] break-all"
                                                )
                                            if (
                                                att.get("resolved_path")
                                                and att.get("historical_path")
                                                and att["historical_path"]
                                                != att["resolved_path"]
                                            ):
                                                ui.label(
                                                    f"历史路径：{att['historical_path']}"
                                                ).classes(
                                                    "an-muted text-[10px] break-all"
                                                )
                                        status_chip("supplement", att["status"])
                                if att_paged["total"] > att_paged["page_size"]:
                                    with ui.row().classes(
                                        "w-full items-center justify-between gap-2 pt-2 text-xs flex-wrap"
                                    ):
                                        ui.label(
                                            f"当前显示第 {att_paged['start']}–{att_paged['end']} 条，共 {att_paged['total']} 条"
                                        ).classes("an-muted")
                                        with ui.row().classes("items-center gap-1.5"):
                                            if not att_paged["show_all"]:
                                                p_btn = ui.button(
                                                    "上一页",
                                                    on_click=lambda p=att_paged["page"] - 1: (
                                                        state.update(
                                                            att_page=max(1, p)
                                                        ),
                                                        render_body(),
                                                    ),
                                                ).props("outline dense size=sm")
                                                if att_paged["page"] <= 1:
                                                    p_btn.disable()
                                                ui.label(
                                                    f"第 {att_paged['page']} / {att_paged['total_pages']} 页"
                                                ).classes("an-muted px-1 an-tabular")
                                                n_btn = ui.button(
                                                    "下一页",
                                                    on_click=lambda p=att_paged["page"] + 1, tp=att_paged["total_pages"]: (
                                                        state.update(
                                                            att_page=min(tp, p)
                                                        ),
                                                        render_body(),
                                                    ),
                                                ).props("outline dense size=sm")
                                                if (
                                                    att_paged["page"]
                                                    >= att_paged["total_pages"]
                                                ):
                                                    n_btn.disable()
                                                ui.button(
                                                    f"显示全部（{att_paged['total']} 条）",
                                                    on_click=lambda: (
                                                        state.update(att_show_all=True),
                                                        render_body(),
                                                    ),
                                                ).props(
                                                    "flat dense size=sm color=primary"
                                                )
                                            else:
                                                ui.button(
                                                    "收起分页",
                                                    on_click=lambda: (
                                                        state.update(
                                                            att_show_all=False,
                                                            att_page=1,
                                                        ),
                                                        render_body(),
                                                    ),
                                                ).props("outline dense size=sm")

                        if details["costs"]:
                            with ui.card().classes("an-card w-full p-4 gap-1"):
                                ui.label("模型与调用费用记录").classes(
                                    "font-bold text-sm"
                                )
                                for cost in details["costs"]:
                                    ui.label(task_cost_text(cost)).classes(
                                        "text-xs an-muted"
                                    )

                        json_view(job_obj, label="原始任务回执（专家）")

                    # Rollback history & native CLI/MCP research runs
                    ops = presenter.file_operations()
                    active_tx = presenter.active_rename_transaction(jobs)
                    if ops:
                        with ui.card().classes("an-card w-full p-4 gap-2"):
                            ui.label("文库文件改名与回滚事务历史").classes(
                                "font-bold text-sm"
                            )
                            for op in ops[:10]:
                                op_id = str(op.get("id") or "")
                                with ui.row().classes(
                                    "w-full items-center justify-between gap-2 py-1 border-b border-[var(--an-border-subtle)] text-xs"
                                ):
                                    ui.label(
                                        f"{op.get('created_at', '')} · {op.get('kind', 'rename')} · {len(op.get('moves') or [])} 个文件"
                                    ).classes("truncate grow")
                                    rb = ui.button(
                                        "回滚此次事务",
                                        icon="undo",
                                        on_click=action_guard(
                                            lambda oid=op_id: (
                                                ctx.library.rollback(oid),
                                                ui.notify(
                                                    "已执行事务回滚并核验文件还原",
                                                    type="positive",
                                                ),
                                                render_body(),
                                            )
                                        ),
                                    ).props("outline dense size=sm")
                                    if active_tx:
                                        rb.disable()

                    native_hist = presenter.native_research_history()
                    if native_hist:
                        with ui.expansion(
                            f"CLI / MCP 原生科研运行历史（{len(native_hist)} 项）",
                            icon="terminal",
                        ).classes("w-full"):
                            for run_item in native_hist[:15]:
                                ui.label(
                                    f"{run_item.get('artifact_id') or run_item.get('id', '')} · "
                                    f"{run_item.get('goal') or run_item.get('title', '')}"
                                ).classes("text-xs an-muted py-0.5")

    app_ctx.hub.subscribe_page(
        "tasks",
        lambda snap: (
            state.update(jobs=list(snap.get("jobs") or [])),
            render_body(),
        ),
    )
    render_body()
