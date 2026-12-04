"""Compact dual-pane /tasks center with 4-stage progress, human console, and rollback."""

from __future__ import annotations

import json
from typing import Any

from aletheia_nexus.workbench.web.components.action_guard import action_guard, json_view
from aletheia_nexus.workbench.web.components.browser_diagnostic_card import (
    render_browser_diagnostic_cards,
)
from aletheia_nexus.workbench.web.components.interaction_console import (
    render_interaction_console,
)
from aletheia_nexus.workbench.web.components.si_inventory_panel import (
    render_si_inventory_panel,
)
from aletheia_nexus.workbench.web.components.stage_progress import render_stage_progress
from aletheia_nexus.workbench.web.components.status_chip import status_chip
from aletheia_nexus.workbench.web.presenters.tasks_presenter import TasksPresenter


def render_tasks_page(app_ctx, query_params=None) -> None:
    """Render live task monitoring, safe controls, SI inventories, and rollback history."""
    from nicegui import ui

    ctx = app_ctx.lease
    presenter = TasksPresenter(ctx)
    qp = query_params or {}
    init_filter = str(qp.get("filter") or "all")
    if init_filter == "interaction":
        init_filter = "attention"
    if init_filter not in {"all", "running", "attention", "done"}:
        init_filter = "all"

    state: dict[str, Any] = {
        "filter": init_filter,
        "query": str(qp.get("q") or ""),
        "selected_id": str(qp.get("job") or "") or None,
        "jobs": list(app_ctx.hub.latest_snapshot().get("jobs") or ctx.jobs.list()),
    }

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

        attention_count = sum(
            1
            for j in jobs
            if j.get("status")
            in {"INTERACTION_REQUIRED", "FAILED", "PARTIAL", "INTERRUPTED"}
        )

        container.clear()
        with container:
            # Canvas-native editorial header + segmented status pills
            with ui.element("div").classes("an-page-header w-full"):
                with ui.row().classes("items-center gap-2.5 flex-wrap"):
                    with ui.column().classes("gap-0"):
                        ui.label("03 · PROCESS LOG & CONTINUATION").classes("an-section-kicker")
                        ui.label("任务执行与续取监控").classes("an-page-title")
                    ui.label(f"共 {len(jobs)} 项 · 显示 {len(filtered)} 项").classes(
                        "an-count-pill"
                    )
                with ui.row().classes("items-center gap-2.5 flex-wrap"):
                    with ui.element("div").classes("an-segmented"):
                        for key, label in (
                            ("all", "全部"),
                            ("running", "运行中"),
                            ("attention", "需处理"),
                            ("done", "历史"),
                        ):
                            seg_cls = "an-seg-btn" + (" is-active" if state["filter"] == key else "")
                            with (
                                ui.element("button")
                                .props("type=button")
                                .classes(seg_cls)
                                .on("click", lambda k=key: (state.update(filter=k), render_body()))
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
                        lambda: (state.update(query=q_input.value or ""), render_body()),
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
                    ui.label("任务队列 · QUEUE").classes("an-tree-heading pt-0")
                    if not filtered:
                        ui.label("当前筛选下无任务。").classes("an-muted text-xs py-2")
                    else:
                        for j in filtered:
                            card = presenter.job_summary_card(j)
                            sel = card["id"] == state["selected_id"]
                            cls = "an-filter-item" + (" is-selected" if sel else "")
                            with ui.element("button").classes(
                                f"{cls} flex-col items-start gap-1.5 py-2.5"
                            ).on(
                                "click",
                                lambda jid=card["id"]: (
                                    state.update(selected_id=jid),
                                    render_body(),
                                ),
                            ):
                                ui.label(card["label"]).classes(
                                    "text-[13px] font-semibold leading-snug text-left line-clamp-2 w-full an-serif"
                                )
                                status_chip(
                                    "human"
                                    if card["status"] == "INTERACTION_REQUIRED"
                                    else "acquisition",
                                    card["status"],
                                )
                                ui.label(card["stage_text"]).classes(
                                    "an-muted text-[11px] line-clamp-2 leading-snug w-full text-left"
                                )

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
                            with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                                with ui.column().classes("gap-1"):
                                    ui.label(
                                        job_obj.get("label") or job_obj.get("kind") or jid
                                    ).classes("text-base font-bold an-serif")
                                    with ui.row().classes("items-center gap-2 flex-wrap"):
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
                                                    ui.notify("已复制完整任务 ID", type="positive"),
                                                ),
                                            )
                                        ):
                                            ui.icon("content_copy", size="12px").props("aria-hidden=true")
                                            ui.label(f"#{jid[:8]}")
                                        ui.label(details["stage_text"]).classes("an-muted text-xs")
                                status_chip(
                                    "human"
                                    if job_obj.get("status") == "INTERACTION_REQUIRED"
                                    else "acquisition",
                                    job_obj.get("status"),
                                )

                            render_stage_progress(job_obj)

                            # Safe control actions
                            def run_control(act: str):
                                presenter.validate_and_control(jid, act)
                                state["jobs"] = ctx.jobs.list()
                                render_body()

                            with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                                if controls["pause"]:
                                    ui.button(
                                        "安全暂停",
                                        icon="pause",
                                        on_click=action_guard(lambda: run_control("pause")),
                                    ).props("outline dense")
                                if controls["resume"]:
                                    ui.button(
                                        "恢复执行",
                                        icon="play_arrow",
                                        on_click=action_guard(lambda: run_control("resume")),
                                    ).props("color=primary dense")
                                if controls["cancel"]:
                                    ui.button(
                                        "安全取消",
                                        icon="cancel",
                                        on_click=action_guard(lambda: run_control("cancel")),
                                    ).props("flat dense color=negative")
                                if controls["retry_acq"]:
                                    ui.button(
                                        "前往获取页恢复重试 / 补 SI",
                                        icon="replay",
                                        on_click=lambda r=jid: ui.navigate.to(
                                            f"/acquire?retry={r}"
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
                            on_control=lambda _: (
                                state.update(jobs=ctx.jobs.list()),
                                render_body(),
                            ),
                        )

                        # Closed-code browser diagnostics
                        render_browser_diagnostic_cards(
                            job_obj,
                            on_retry_open=lambda r=jid: ui.navigate.to(f"/acquire?retry={r}"),
                        )

                        # Supplement inventory reconciliation panels
                        for inv in details["inventories"]:
                            render_si_inventory_panel(inv)

                        # Per-paper & per-attachment rows + cost summary
                        if details["rows"]:
                            with ui.card().classes("an-card w-full p-4 gap-2"):
                                ui.label(f"逐文献处理明细（{len(details['rows'])} 条）").classes(
                                    "font-bold text-sm"
                                )
                                for row in details["rows"][:30]:
                                    with ui.row().classes(
                                        "w-full items-center justify-between gap-2 py-1.5 border-b border-[var(--an-border-subtle)] text-xs"
                                    ):
                                        with ui.column().classes("gap-0 min-w-0 flex-1"):
                                            ui.label(row["title"]).classes("font-semibold truncate")
                                            if row.get("reason"):
                                                ui.label(row["reason"]).classes("an-muted text-[11px]")
                                        with ui.row().classes("gap-1 shrink-0"):
                                            status_chip("acquisition", row["status"])
                                            if row.get("si_status") and row["si_status"] != "NOT_REQUESTED":
                                                status_chip("supplement", row["si_status"])

                        if details["attachment_rows"]:
                            with ui.card().classes("an-card w-full p-4 gap-2"):
                                ui.label(
                                    f"附件与 SI 明细（{len(details['attachment_rows'])} 条）"
                                ).classes("font-bold text-sm")
                                for att in details["attachment_rows"][:30]:
                                    with ui.row().classes(
                                        "w-full items-center justify-between gap-2 py-1 border-b border-[var(--an-border-subtle)] text-xs"
                                    ):
                                        ui.label(
                                            f"{att['title']} · {att['filename']}"
                                        ).classes("truncate grow min-w-0")
                                        status_chip("supplement", att["status"])

                        if details["costs"]:
                            with ui.card().classes("an-card w-full p-4 gap-1"):
                                ui.label("模型与调用费用记录").classes("font-bold text-sm")
                                for c in details["costs"]:
                                    ui.label(str(c)).classes("text-xs an-muted")

                        json_view(job_obj, label="原始任务回执（专家）")

                    # Rollback history & native CLI/MCP research runs
                    ops = presenter.file_operations()
                    active_tx = presenter.active_rename_transaction(jobs)
                    if ops:
                        with ui.card().classes("an-card w-full p-4 gap-2"):
                            ui.label("文库文件改名与回滚事务历史").classes("font-bold text-sm")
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
                                                ui.notify("已执行事务回滚并核验文件还原", type="positive"),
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
