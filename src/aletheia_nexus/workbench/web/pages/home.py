"""Benchmark page 1: / Home research desk spread (onboarding & live scholarly workspace)."""

from __future__ import annotations

from urllib.parse import quote

from aletheia_nexus.workbench.web.components.action_guard import action_guard
from aletheia_nexus.workbench.web.components.stage_progress import (
    render_stage_progress,
    render_stages,
)
from aletheia_nexus.workbench.web.components.stat_card import stat_card
from aletheia_nexus.workbench.web.components.status_chip import status_chip
from aletheia_nexus.workbench.web.copy import HERO_COPY, HOME_COPY, ONBOARDING_STEPS
from aletheia_nexus.workbench.web.presenters.home_presenter import (
    HomePresenter,
    summarize_tasks_for_home,
)


def render_home_page(app_ctx) -> None:
    """Render the Precision Observatory (v5) 3-band + 2-column workbench home on /."""
    from nicegui import ui

    presenter = HomePresenter(app_ctx.lease)
    snap = presenter.snapshot()
    stats = snap["stats"]

    def go_acquire_with_example():
        app_ctx.drafts.save(
            "acquire_input",
            {"text": HERO_COPY["example_doi"], "example_prefilled": True},
        )
        ui.navigate.to("/acquire")

    def _submit_quick(inp) -> None:
        raw = (inp.value or "").strip()
        if not raw:
            ui.navigate.to("/acquire")
            return
        if raw.startswith("10.") or "doi.org/" in raw.lower():
            app_ctx.drafts.save("acquire_input", {"text": raw})
            ui.navigate.to("/acquire")
        else:
            ui.navigate.to(f"/library?q={quote(raw)}")

    def _render_command_bar(placeholder: str = "粘贴 DOI 快速获取，或输入题名关键词检索全库…"):
        with ui.element("div").classes("an-command-bar-slot w-full"):
            ui.icon("search", size="18px").classes("an-muted shrink-0")
            q_in = (
                ui.input(placeholder=placeholder)
                .props("borderless dense clearable")
                .classes("grow min-w-0")
            )
            q_in.on(
                "keydown",
                action_guard(lambda: _submit_quick(q_in)),
                js_handler="""(e) => {
                    if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) {
                        e.preventDefault();
                        emit(e);
                    }
                }""",
            )
            ui.button(
                "直达",
                icon="arrow_forward",
                on_click=action_guard(lambda: _submit_quick(q_in)),
            ).props("outline dense").classes("shrink-0")
            ui.button(
                "示例 DOI",
                icon="auto_fix_high",
                on_click=action_guard(go_acquire_with_example),
            ).props("flat dense").classes("shrink-0")
        return q_in

    if snap["is_empty"]:
        with ui.element("div").classes("an-home-header-open w-full"):
            ui.label("00 · LOCAL SCHOLAR WORKBENCH · 127.0.0.1").classes(
                "an-section-kicker"
            )
            ui.label(HERO_COPY["title"]).classes("an-page-title text-[28px]")
            ui.label(HERO_COPY["subtitle"]).classes("text-sm an-muted")
            with ui.element("div").classes("w-full max-w-3xl pt-1"):
                _render_command_bar()
            with ui.row().classes("gap-2.5 flex-wrap items-center pt-1"):
                ui.button(
                    "获取论文",
                    icon="cloud_download",
                    on_click=lambda: ui.navigate.to("/acquire"),
                ).props("color=primary")
                ui.button(
                    "打开文献库",
                    icon="local_library",
                    on_click=lambda: ui.navigate.to("/library"),
                ).props("outline")
                ui.button(
                    "操作指南",
                    icon="menu_book",
                    on_click=lambda: ui.navigate.to("/guide"),
                ).props("flat")

        ui.label(HOME_COPY["empty_banner"]).classes("an-info-banner w-full")
        with ui.column().classes("w-full gap-2.5 pt-1"):
            with ui.row().classes("w-full items-center justify-between"):
                ui.label("十分钟五步科研闭环 · WORKFLOW").classes("an-section-kicker")
                if stats["active_jobs"] > 0:
                    ui.button(
                        f"查看进行中的 {stats['active_jobs']} 个任务",
                        icon="pending_actions",
                        on_click=lambda: ui.navigate.to("/tasks"),
                    ).props("outline dense").classes("an-btn-soft-primary")
            with ui.element("div").classes("an-onboarding-grid w-full"):
                for step in ONBOARDING_STEPS:
                    with ui.element("div").classes("an-step-tile"):
                        ui.label(f"STEP {step['step']}").classes("an-step-num")
                        ui.label(step["title"]).classes("font-bold text-sm")
                        ui.label(step["detail"]).classes("an-muted text-xs grow leading-relaxed")
                        ui.button(
                            step["action"],
                            icon="arrow_forward",
                            on_click=lambda r=step["route"]: ui.navigate.to(r),
                        ).props("flat dense align=left").classes("an-btn-brand-link self-start")
        return

    # Populated workspace: Swiss Editorial Lab (Open Canvas Telemetry + Floating White Focal Stages)
    with ui.column().classes("w-full gap-4"):
        # Band 1: Open Micro-Dot Canvas Header + Elevated White Command Bar Slot
        with ui.element("div").classes("an-home-header-open w-full"):
            with ui.row().classes("w-full items-end justify-between gap-3 flex-wrap"):
                with ui.column().classes("gap-0.5"):
                    ui.label("00 · WORKSPACE OVERVIEW").classes("an-section-kicker")
                    with ui.row().classes("items-center gap-2.5 flex-wrap"):
                        ui.label("溯光工作台").classes("an-page-title text-[26px]")
                        ui.label(
                            f"已索引 {stats['papers']} 篇文献 · {stats['supplements']} 份补充材料"
                        ).classes("an-count-pill")
                        ui.label("?").classes("an-help-dot").tooltip(HOME_COPY["snapshot_notice"])
                with ui.row().classes("items-center gap-2 flex-wrap"):
                    ui.button(
                        "刷新",
                        icon="refresh",
                        on_click=action_guard(lambda: ui.navigate.to("/")),
                    ).props("flat dense")
                    ui.button(
                        "打开文献库",
                        icon="local_library",
                        on_click=lambda: ui.navigate.to("/library"),
                    ).props("outline dense")
                    ui.button(
                        "获取论文",
                        icon="cloud_download",
                        on_click=lambda: ui.navigate.to("/acquire"),
                    ).props("color=primary dense")

            _render_command_bar()

        # Band 2: Open Canvas Architectural 32px Telemetry Strip
        with ui.element("div").classes("an-pulse-strip w-full"):
            stat_card(
                "文献",
                stats["papers"],
                index="01",
                subtitle=f"已登记来源 {stats['sources']} 份",
                tone="acquisition",
                on_click=lambda: ui.navigate.to("/library"),
            )
            stat_card(
                "补充材料 SI",
                stats["supplements"],
                index="02",
                subtitle="共享分类 SI/ 独立计数",
                tone="supplement",
                on_click=lambda: ui.navigate.to("/acquire"),
            )
            stat_card(
                "已解析",
                stats["parsed"],
                index="03",
                ratio=(stats["parsed"], stats["papers"]),
                subtitle="含 PARSED 与部分完成",
                tone="parse",
                on_click=lambda: ui.navigate.to("/library?parsed=ANY_PARSED"),
            )
            stat_card(
                "活跃任务",
                stats["active_jobs"],
                index="04",
                subtitle=f"选材篮 {stats['selected_papers']} 篇 / 成果 {stats['results']} 份",
                tone="human" if stats["interaction_jobs"] > 0 else "source",
                on_click=lambda: ui.navigate.to("/tasks"),
            )

        # Band 3 (conditional): Single Horizontal Attention Alert Bar
        if stats["interaction_jobs"] > 0:
            with ui.row().classes(
                "an-warn-banner w-full items-center justify-between gap-3 flex-wrap"
            ):
                ui.label(HOME_COPY["interaction_alert"]).classes("text-xs font-medium")
                ui.button(
                    "前往处理人工验证",
                    icon="pan_tool",
                    on_click=lambda: ui.navigate.to("/tasks?filter=interaction"),
                ).props("color=primary dense").classes("shrink-0")

        # Band 4: Balanced Two-Column Elevated White Cards
        with ui.element("div").classes("an-home-deck w-full"):
            # Left Column: Recent Literature + Recent Monograph Results
            with ui.column().classes("w-full min-w-0 gap-4"):
                with ui.card().classes("an-card w-full p-5 flex flex-col gap-1"):
                    with ui.row().classes(
                        "w-full items-center justify-between pb-2 border-b border-[var(--an-border-hairline)]"
                    ):
                        ui.label("继续研究 · RECENT LITERATURE").classes("an-section-kicker")
                        ui.button(
                            "进入文献库",
                            icon="arrow_forward",
                            on_click=lambda: ui.navigate.to("/library"),
                        ).props("flat dense").classes("an-btn-brand-link")
                    if not snap["recent_papers"]:
                        ui.label(HOME_COPY["empty_recent_papers"]).classes("an-muted text-sm py-3")
                    else:
                        for paper in snap["recent_papers"]:
                            with (
                                ui.row()
                                .classes(
                                    "an-list-row is-interactive w-full items-center justify-between gap-3 flex-nowrap"
                                )
                                .on(
                                    "click",
                                    lambda t=paper["title"]: ui.navigate.to(f"/library?q={quote(t)}"),
                                )
                            ):
                                with ui.column().classes("gap-0.5 min-w-0 flex-1 overflow-hidden"):
                                    ui.label(paper["title"]).classes(
                                        "text-[14px] font-semibold line-clamp-2 leading-snug w-full"
                                    ).tooltip(paper["title"])
                                    ui.label(paper["subtitle"]).classes(
                                        "an-muted text-xs truncate w-full"
                                    )
                                with ui.row().classes("an-row-actions shrink-0"):
                                    ui.button(
                                        icon="playlist_add",
                                        on_click=action_guard(
                                            lambda pid=paper["id"]: (
                                                app_ctx.basket.set_ids([pid], mode="add"),
                                                ui.notify("已加入选材篮", type="positive"),
                                            )
                                        ),
                                    ).props("flat round dense size=xs").on(
                                        "click.stop", lambda: None
                                    ).tooltip("加入选材篮")
                                with ui.row().classes("gap-2 items-center shrink-0"):
                                    status_chip(
                                        "source",
                                        paper["source_spec"].code,
                                        show_dimension=False,
                                    )
                                    status_chip(
                                        "supplement",
                                        paper["si_spec"].code,
                                        custom_label=paper["si_label"],
                                        show_dimension=False,
                                    )
                                    status_chip(
                                        "parse",
                                        paper["parse_spec"].code,
                                        show_dimension=False,
                                    )

                with ui.card().classes("an-card w-full p-5 flex flex-col gap-1"):
                    with ui.row().classes(
                        "w-full items-center justify-between pb-2 border-b border-[var(--an-border-hairline)]"
                    ):
                        ui.label("近期研究成果 · MONOGRAPH RESULTS").classes("an-section-kicker")
                        ui.button(
                            "全部成果",
                            icon="fact_check",
                            on_click=lambda: ui.navigate.to("/results"),
                        ).props("flat dense").classes("an-btn-brand-link")
                    if not snap["recent_results"]:
                        ui.label(HOME_COPY["empty_recent_results"]).classes("an-muted text-xs py-2.5")
                    else:
                        for item in snap["recent_results"]:
                            with ui.row().classes(
                                "an-list-row is-interactive w-full items-center justify-between gap-3 flex-nowrap"
                            ).on("click", lambda r=item["id"]: ui.navigate.to(f"/results/{r}")):
                                with ui.column().classes("gap-0.5 min-w-0 flex-1 overflow-hidden"):
                                    ui.label(item["title"]).classes(
                                        "text-[14px] font-semibold line-clamp-2 leading-snug w-full"
                                    )
                                    ui.label(item["summary"]).classes(
                                        "an-muted text-xs truncate w-full"
                                    )
                                ui.button(
                                    "核对",
                                    icon="open_in_new",
                                    on_click=lambda r=item["id"]: ui.navigate.to(f"/results/{r}"),
                                ).props("outline dense").classes("shrink-0")

            # Right Column: Active Tasks White Panel (Flat Hairline Track) + Quick Links
            with ui.column().classes("w-full min-w-0 gap-4"):
                with ui.card().classes("an-card w-full p-5 flex flex-col gap-2"):
                    with ui.row().classes(
                        "w-full items-center justify-between pb-2 border-b border-[var(--an-border-hairline)]"
                    ):
                        ui.label("进行中的任务 · ACTIVE TASKS").classes("an-section-kicker")
                        ui.button(
                            "任务中心",
                            icon="pending_actions",
                            on_click=lambda: ui.navigate.to("/tasks"),
                        ).props("flat dense").classes("an-btn-brand-link")

                    tasks_container = ui.column().classes("w-full gap-0")

                    def render_tasks(tasks_summary: dict):
                        tasks_container.clear()
                        with tasks_container:
                            cards = tasks_summary.get("cards") or []
                            if not cards:
                                with ui.column().classes("w-full py-5 items-center text-center gap-1"):
                                    ui.icon("task_alt", size="22px").classes("an-muted opacity-50")
                                    ui.label(HOME_COPY["no_active_tasks"]).classes("an-muted text-xs")
                                return
                            for idx, task in enumerate(cards):
                                row_cls = (
                                    "w-full flex flex-col gap-2 py-3 cursor-pointer "
                                    "hover:bg-[var(--an-bg-subtle)] rounded px-2 -mx-2 transition-colors"
                                )
                                if idx > 0:
                                    row_cls += " border-t border-[var(--an-border-hairline)]"
                                with ui.element("div").classes(row_cls).on(
                                    "click", lambda tid=task["id"]: ui.navigate.to(f"/tasks?job={tid}")
                                ):
                                    with ui.row().classes("w-full items-start justify-between gap-2 flex-nowrap"):
                                        ui.label(task["label"]).classes(
                                            "text-[13px] font-semibold line-clamp-2 leading-snug"
                                        )
                                        status_chip(
                                            task["status_spec"].dimension,
                                            task["status_spec"].code,
                                        )
                                    ui.label(task["stage_text"]).classes("an-muted text-xs")
                                    (
                                        render_stage_progress(
                                            {
                                                "status": task["status"],
                                                "kind": task["kind"],
                                                "stage": task["stage_text"],
                                            },
                                            compact=True,
                                        )
                                        if not task.get("stages")
                                        else render_stages(task["stages"], compact=True)
                                    )

                    render_tasks(snap["tasks"])
                    app_ctx.hub.subscribe_page(
                        "home_tasks",
                        lambda live_snap: render_tasks(
                            summarize_tasks_for_home(live_snap["jobs"])
                        ),
                    )

                with ui.column().classes("w-full gap-1 px-1 pt-1"):
                    ui.label("快捷入口 · WORKBENCH").classes(
                        "an-section-kicker pb-1.5 border-b border-[var(--an-border-subtle)]"
                    )
                    for label, route, desc in (
                        ("科研检索与原文直读", "/search", "本地零费用关键词索引与高清页对照"),
                        ("AI 研究方案编排", "/research", "从选材篮锁定材料范围与提取策略"),
                        ("操作指南手册", "/guide", "安全边界、SI 目录规则与事务回滚"),
                    ):
                        with (
                            ui.row()
                            .classes("an-list-row is-interactive w-full items-center justify-between gap-2")
                            .on("click", lambda r=route: ui.navigate.to(r))
                        ):
                            with ui.column().classes("gap-0 min-w-0"):
                                ui.label(label).classes("text-xs font-semibold")
                                ui.label(desc).classes("text-[11px] an-muted truncate")
                            ui.icon("arrow_forward", size="14px").classes("an-muted shrink-0")
