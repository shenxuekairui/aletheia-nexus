"""Benchmark page 1: / Home dashboard (empty onboarding & live workspace)."""

from __future__ import annotations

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
    """Render the comfortable-density Home dashboard."""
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

    # Editorial Hero band
    with ui.element("div").classes("an-hero w-full"):
        with ui.element("div").classes("an-hero-pill"):
            ui.icon("verified_user", size="14px").props("aria-hidden=true")
            ui.label("本地 127.0.0.1 · 离线优先 · 来源可溯")
        ui.label(HERO_COPY["title"]).classes("an-hero-title")
        ui.label(HERO_COPY["subtitle"]).classes("an-hero-subtitle")
        ui.element("div").classes("an-hero-ray")
        with ui.row().classes("gap-2.5 flex-wrap items-center"):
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
                "填入示例 DOI",
                icon="auto_fix_high",
                on_click=action_guard(go_acquire_with_example),
            ).props("flat")
            ui.button(
                "操作指南",
                icon="menu_book",
                on_click=lambda: ui.navigate.to("/guide"),
            ).props("flat")

    if snap["is_empty"]:
        ui.label(HOME_COPY["empty_banner"]).classes("an-info-banner w-full")
        with ui.column().classes("w-full gap-3"):
            with ui.row().classes("w-full items-center justify-between"):
                ui.label("十分钟五步闭环指南").classes("text-base font-bold")
                if stats["active_jobs"] > 0:
                    ui.button(
                        f"查看进行中的 {stats['active_jobs']} 个任务",
                        icon="pending_actions",
                        on_click=lambda: ui.navigate.to("/tasks"),
                    ).props("outline").classes("an-btn-soft-primary")
            with ui.element("div").classes("an-onboarding-grid w-full"):
                for step in ONBOARDING_STEPS:
                    with ui.element("div").classes("an-step-tile"):
                        ui.label(f"STEP {step['step']}").classes("an-step-num")
                        ui.label(step["title"]).classes("font-bold text-sm")
                        ui.label(step["detail"]).classes("an-muted text-xs grow")
                        ui.button(
                            step["action"],
                            icon="arrow_forward",
                            on_click=lambda r=step["route"]: ui.navigate.to(r),
                        ).props("flat dense align=left").classes("an-btn-brand-link self-start")
        return

    # Populated library state: 4 KPI stat cards with semantic icon badges
    with ui.element("div").classes("an-stat-grid w-full"):
        stat_card(
            "文献",
            stats["papers"],
            subtitle=f"已登记来源 {stats['sources']} 份",
            icon="library_books",
            tone="acquisition",
        )
        stat_card(
            "补充材料 SI",
            stats["supplements"],
            subtitle="共享分类 SI/ 独立计数",
            icon="attachment",
            tone="supplement",
        )
        stat_card(
            "已解析",
            stats["parsed"],
            subtitle="含 PARSED 与部分完成",
            icon="article",
            tone="parse",
        )
        stat_card(
            "活跃任务",
            stats["active_jobs"],
            subtitle=f"选材篮 {stats['selected_papers']} 篇 / 成果 {stats['results']} 份",
            icon="pending_actions",
            tone="human" if stats["interaction_jobs"] > 0 else "source",
        )

    with ui.row().classes("w-full items-center justify-between gap-2 px-0.5"):
        ui.label(HOME_COPY["snapshot_notice"]).classes("an-muted text-xs")
        ui.button(
            "刷新统计",
            icon="refresh",
            on_click=action_guard(lambda: ui.navigate.to("/")),
        ).props("flat dense")

    if stats["interaction_jobs"] > 0:
        with ui.row().classes("an-warn-banner w-full items-center justify-between"):
            ui.label(HOME_COPY["interaction_alert"]).classes("font-medium")
            ui.button(
                "前往处理人工验证",
                icon="pan_tool",
                on_click=lambda: ui.navigate.to("/tasks?filter=interaction"),
            ).props("color=primary dense")

    # 2-column overview: Continue working (papers + results) | Live tasks
    with ui.element("div").classes("an-dashboard-grid w-full"):
        with ui.column().classes("w-full gap-4"):
            with ui.card().classes("an-card w-full p-5 gap-2"):
                with ui.row().classes("w-full items-center justify-between pb-1"):
                    ui.label(HOME_COPY["continue_title"]).classes("text-[15px] font-bold")
                    ui.button(
                        "进入文献库",
                        icon="arrow_forward",
                        on_click=lambda: ui.navigate.to("/library"),
                    ).props("flat dense").classes("an-btn-brand-link")
                if not snap["recent_papers"]:
                    ui.label(HOME_COPY["empty_recent_papers"]).classes("an-muted text-sm py-2")
                else:
                    for paper in snap["recent_papers"]:
                        with ui.row().classes(
                            "an-list-row w-full items-center justify-between gap-3 flex-nowrap"
                        ):
                            with ui.column().classes("gap-0.5 min-w-0 flex-1 overflow-hidden"):
                                ui.label(paper["title"]).classes(
                                    "text-sm font-semibold truncate w-full"
                                ).tooltip(paper["title"])
                                ui.label(paper["subtitle"]).classes(
                                    "an-muted text-xs truncate w-full"
                                )
                            with ui.row().classes("gap-1.5 items-center shrink-0"):
                                status_chip(
                                    "source",
                                    paper["source_spec"].code,
                                    show_dimension=False,
                                )
                                status_chip(
                                    "supplement",
                                    paper["si_spec"].code,
                                    custom_label=paper["si_label"].replace("SI · ", ""),
                                )
                                status_chip(
                                    "parse",
                                    paper["parse_spec"].code,
                                    show_dimension=False,
                                )

            with ui.card().classes("an-card w-full p-5 gap-2"):
                with ui.row().classes("w-full items-center justify-between pb-1"):
                    ui.label(HOME_COPY["recent_results_title"]).classes("text-[15px] font-bold")
                    ui.button(
                        "全部成果",
                        icon="fact_check",
                        on_click=lambda: ui.navigate.to("/results"),
                    ).props("flat dense").classes("an-btn-brand-link")
                if not snap["recent_results"]:
                    ui.label(HOME_COPY["empty_recent_results"]).classes("an-muted text-sm py-2")
                else:
                    for item in snap["recent_results"]:
                        with ui.row().classes(
                            "an-list-row w-full items-center justify-between gap-3 flex-nowrap"
                        ):
                            with ui.column().classes("gap-0.5 min-w-0 flex-1 overflow-hidden"):
                                ui.label(item["title"]).classes(
                                    "text-sm font-semibold truncate w-full"
                                )
                                ui.label(item["summary"]).classes(
                                    "an-muted text-xs truncate w-full"
                                )
                            ui.button(
                                "继续核对",
                                icon="open_in_new",
                                on_click=lambda r=item["id"]: ui.navigate.to(f"/results/{r}"),
                            ).props("outline dense")

        with ui.card().classes("an-card w-full p-5 gap-3"):
            with ui.row().classes("w-full items-center justify-between pb-1"):
                ui.label(HOME_COPY["live_tasks_title"]).classes("text-[15px] font-bold")
                ui.button(
                    "任务中心",
                    icon="pending_actions",
                    on_click=lambda: ui.navigate.to("/tasks"),
                ).props("flat dense").classes("an-btn-brand-link")

            tasks_container = ui.column().classes("w-full gap-3")

            def render_tasks(tasks_summary: dict):
                tasks_container.clear()
                with tasks_container:
                    cards = tasks_summary.get("cards") or []
                    if not cards:
                        with ui.column().classes("w-full py-6 items-center text-center gap-1.5"):
                            ui.icon("task_alt", size="28px").classes("an-muted opacity-45")
                            ui.label(HOME_COPY["no_active_tasks"]).classes("an-muted text-xs")
                        return
                    for task in cards:
                        with ui.card().classes("an-card w-full p-3.5 gap-2.5 shadow-none"):
                            with ui.row().classes(
                                "w-full items-center justify-between gap-2 no-wrap"
                            ):
                                ui.label(task["label"]).classes(
                                    "text-sm font-semibold truncate"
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
