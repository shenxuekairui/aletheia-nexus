"""Clerestory Gallery / Home workspace: daylight architectural hero, 4 KPI cards, deck & live flow."""

from __future__ import annotations

from urllib.parse import quote

from aletheia_nexus.workbench.web.components.action_guard import action_guard
from aletheia_nexus.workbench.web.components.stage_progress import (
    render_stage_progress,
    render_stages,
)
from aletheia_nexus.workbench.web.components.stat_card import stat_card
from aletheia_nexus.workbench.web.components.status_chip import (
    job_status_chip,
    status_chip,
)
from aletheia_nexus.workbench.web.copy import HERO_COPY, HOME_COPY, ONBOARDING_STEPS
from aletheia_nexus.workbench.web.presenters.home_presenter import (
    HomePresenter,
    summarize_tasks_for_home,
)


def render_home_page(app_ctx) -> None:
    """Render Clerestory Gallery home workspace (populated and empty states)."""
    from nicegui import ui

    presenter = HomePresenter(app_ctx.lease)
    snap = presenter.snapshot()
    stats = snap["stats"]
    parsed_pct = (
        round((stats["parsed"] / stats["papers"]) * 100) if stats["papers"] > 0 else 0
    )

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

    def _render_command_bar(
        placeholder: str = "粘贴 DOI 快速获取，或输入题名、关键词检索全库…",
    ):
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

    def _render_provenance_optics(*, is_empty: bool) -> None:
        # Integrated borderless architectural compass & workflow trace (non-duplicative of KPI strip)
        stages = (
            ("var(--an-primary)", "获取", "/acquire"),
            ("var(--an-accent-violet)", "整理", "/library"),
            ("var(--an-accent-teal)", "检索", "/search"),
            ("var(--an-dim-science-fg)", "核对", "/results"),
        )
        with ui.element("div").classes("an-hero-compass max-md:hidden"):
            ui.html(
                '<svg width="164" height="72" viewBox="0 0 164 72" fill="none" role="img" '
                'aria-label="溯光科研溯源坐标图形：从原始获取经过整理检索汇入可追溯核对">'
                "<defs>"
                '<linearGradient id="anBeamA" x1="28" y1="36" x2="156" y2="14" gradientUnits="userSpaceOnUse">'
                '<stop offset="0" stop-color="var(--an-primary)" stop-opacity="0.72"/>'
                '<stop offset="1" stop-color="var(--an-accent-teal)" stop-opacity="0.18"/>'
                "</linearGradient>"
                '<linearGradient id="anBeamB" x1="28" y1="36" x2="156" y2="58" gradientUnits="userSpaceOnUse">'
                '<stop offset="0" stop-color="var(--an-accent-violet)" stop-opacity="0.58"/>'
                '<stop offset="1" stop-color="var(--an-accent-amber)" stop-opacity="0.20"/>'
                "</linearGradient>"
                "</defs>"
                '<circle cx="32" cy="36" r="24" stroke="var(--an-primary)" stroke-opacity="0.12" stroke-width="1"/>'
                '<circle cx="32" cy="36" r="15" stroke="var(--an-accent-teal)" stroke-opacity="0.22" stroke-width="1" stroke-dasharray="2.5 2.5"/>'
                '<line x1="32" y1="6" x2="32" y2="66" stroke="var(--an-primary)" stroke-opacity="0.18" stroke-width="1"/>'
                '<line x1="8" y1="36" x2="158" y2="36" stroke="var(--an-primary)" stroke-opacity="0.10" stroke-width="1" stroke-dasharray="2 3"/>'
                '<path d="M36 35 C66 35, 92 14, 152 14" stroke="url(#anBeamA)" stroke-width="1.8" stroke-linecap="round"/>'
                '<path d="M36 36 C68 36, 98 28, 152 28" stroke="var(--an-accent-violet)" stroke-opacity="0.48" stroke-width="1.5" stroke-linecap="round"/>'
                '<path d="M36 37 C68 37, 98 44, 152 44" stroke="var(--an-accent-teal)" stroke-opacity="0.52" stroke-width="1.5" stroke-linecap="round"/>'
                '<path d="M36 38 C66 38, 92 58, 152 58" stroke="url(#anBeamB)" stroke-width="1.7" stroke-linecap="round"/>'
                '<circle cx="32" cy="36" r="4.5" fill="var(--an-primary)" fill-opacity="0.9"/>'
                '<circle cx="32" cy="36" r="1.8" fill="var(--an-text-on-primary)"/>'
                '<circle cx="152" cy="14" r="2.6" fill="var(--an-primary)" fill-opacity="0.72"/>'
                '<circle cx="152" cy="28" r="2.4" fill="var(--an-accent-violet)" fill-opacity="0.65"/>'
                '<circle cx="152" cy="44" r="2.4" fill="var(--an-accent-teal)" fill-opacity="0.68"/>'
                '<circle cx="152" cy="58" r="2.6" fill="var(--an-dim-science-fg)" fill-opacity="0.68"/>'
                "</svg>",
                sanitize=False,
            )
            with ui.element("div").classes("an-hero-stage-links"):
                for idx, (color, text_lbl, route) in enumerate(stages):
                    if idx > 0:
                        ui.label("·").classes("text-[11px] an-muted select-none")
                    with (
                        ui.element("button")
                        .props("type=button")
                        .classes("an-hero-stage-btn")
                        .on("click", lambda r=route: ui.navigate.to(r))
                    ):
                        ui.element("span").classes(
                            "w-1.5 h-1.5 rounded-full shrink-0"
                        ).style(f"background:{color}")
                        ui.label(text_lbl)

    if snap["is_empty"]:
        with ui.element("div").classes("an-clerestory-hero w-full"):
            with ui.row().classes(
                "w-full items-center justify-between gap-5 flex-nowrap"
            ):
                with ui.column().classes("gap-1.5 min-w-0 flex-1"):
                    ui.label("本地科研工作台 · 127.0.0.1 静默运行").classes(
                        "text-xs font-semibold text-[var(--an-accent-teal)]"
                    )
                    ui.label("欢迎来到溯光，让每份科研证据清晰可溯").classes(
                        "text-[23px] font-semibold tracking-tight text-[var(--an-text-primary)] leading-snug"
                    )
                    ui.label(
                        "从论文获取、分类整理、全文检索到分屏核对均在本地运行；不强制联网，不预设消耗外部费用。"
                    ).classes(
                        "text-[13.5px] text-[var(--an-text-secondary)] max-w-2xl leading-relaxed"
                    )
                _render_provenance_optics(is_empty=True)

            with ui.row().classes("w-full items-center gap-2.5 flex-wrap"):
                with ui.element("div").classes("grow min-w-[280px]"):
                    _render_command_bar("粘贴 DOI 发起获取，或输入关键词搜索…")
                ui.button(
                    "浏览文献库",
                    icon="local_library",
                    on_click=lambda: ui.navigate.to("/library"),
                ).props("outline dense")
                ui.button(
                    "获取或导入第一篇",
                    icon="cloud_download",
                    on_click=lambda: ui.navigate.to("/acquire"),
                ).props("color=primary dense")
                ui.button(
                    "操作指南",
                    icon="menu_book",
                    on_click=lambda: ui.navigate.to("/guide"),
                ).props("flat dense")

        ui.label(HOME_COPY["empty_banner"]).classes("an-info-banner w-full")

        with ui.card().classes("an-card w-full p-5 flex flex-col gap-3"):
            with ui.row().classes(
                "w-full items-center justify-between gap-2 flex-wrap"
            ):
                ui.label("五步构建本地科研文献库").classes("an-section-title")
                with ui.row().classes("items-center gap-2"):
                    ui.label(
                        "本地导入、分类与检索零模型费用，外发均需逐次授权"
                    ).classes("an-count-pill")
                    if stats["active_jobs"] > 0:
                        ui.button(
                            f"查看进行中的 {stats['active_jobs']} 个任务",
                            icon="pending_actions",
                            on_click=lambda: ui.navigate.to("/tasks"),
                        ).props("outline dense").classes("an-btn-soft-primary")
            with ui.element("div").classes("an-onboarding-grid w-full"):
                for idx, step in enumerate(ONBOARDING_STEPS, start=1):
                    with ui.element("div").classes("an-step-tile"):
                        ui.label(str(idx)).classes("an-step-badge")
                        ui.label(step["title"]).classes("font-semibold text-[13.5px]")
                        ui.label(step["detail"]).classes(
                            "an-muted text-xs grow leading-relaxed"
                        )
                        ui.button(
                            step["action"],
                            icon="arrow_forward",
                            on_click=lambda r=step["route"]: ui.navigate.to(r),
                        ).props("flat dense align=left").classes(
                            "an-btn-brand-link self-start"
                        )
        return

    # Populated Clerestory Workspace
    with ui.column().classes("w-full gap-3.5"):
        # Band 1: Clerestory Hero + Integrated Provenance Compass + Embedded Command Line
        with ui.element("div").classes("an-clerestory-hero w-full"):
            with ui.row().classes(
                "w-full items-center justify-between gap-5 flex-nowrap"
            ):
                with ui.column().classes("gap-1 min-w-0 flex-1"):
                    with ui.row().classes("items-center gap-2"):
                        ui.label("个人科研工作台 · 本地持续运行").classes(
                            "text-xs font-semibold text-[var(--an-accent-teal)]"
                        )
                        ui.label("?").classes("an-help-dot").tooltip(
                            HOME_COPY["snapshot_notice"]
                        )
                    ui.label("欢迎回到溯光科研工作台").classes(
                        "text-[23px] font-semibold tracking-tight text-[var(--an-text-primary)] leading-snug"
                    )
                    ui.label(
                        f"文库已收录 {stats['papers']} 篇文献与 {stats['supplements']} 份补充材料，"
                        f"本地已解析覆盖 {parsed_pct}%。"
                    ).classes(
                        "text-[13px] text-[var(--an-text-secondary)] leading-relaxed"
                    )
                _render_provenance_optics(is_empty=False)

            with ui.row().classes("w-full items-center gap-2.5 flex-wrap"):
                with ui.element("div").classes("grow min-w-[280px]"):
                    _render_command_bar(
                        "粘贴 DOI 快速获取，或输入题名、关键词检索全库…"
                    )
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

        # Band 2: Four Elevated KPI Cards with Chromatic Top Borders
        with ui.element("div").classes("an-kpi-grid w-full"):
            stat_card(
                "已收文献",
                stats["papers"],
                subtitle=f"已登记来源 {stats['sources']} 份",
                tone="acquisition",
                on_click=lambda: ui.navigate.to("/library"),
            )
            stat_card(
                "补充材料 SI",
                stats["supplements"],
                subtitle="共享分类 SI/ 独立计数",
                tone="supplement",
                on_click=lambda: ui.navigate.to("/acquire"),
            )
            stat_card(
                "本地已解析",
                stats["parsed"],
                ratio=(stats["parsed"], stats["papers"]),
                subtitle="支持上下文检索与原页对照",
                tone="parse",
                on_click=lambda: ui.navigate.to("/library?parsed=ANY_PARSED"),
            )
            stat_card(
                "活跃任务与选材",
                stats["active_jobs"],
                subtitle=f"选材篮 {stats['selected_papers']} 篇 · 成果 {stats['results']} 份",
                tone="human" if stats["interaction_jobs"] > 0 else "source",
                on_click=lambda: ui.navigate.to("/tasks"),
            )

        # Band 3: Conditional Single Horizontal Attention Banner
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

        # Band 4: Asymmetric Clerestory Two-Column Deck
        with ui.element("div").classes("an-home-deck w-full"):
            with ui.column().classes("w-full min-w-0 gap-3.5"):
                with ui.card().classes("an-card w-full p-5 flex flex-col gap-1"):
                    with ui.row().classes(
                        "w-full items-center justify-between pb-2 border-b border-[var(--an-border-hairline)]"
                    ):
                        ui.label("继续研究").classes("an-section-title")
                        ui.button(
                            "进入文献库",
                            icon="arrow_forward",
                            on_click=lambda: ui.navigate.to("/library"),
                        ).props("flat dense").classes("an-btn-brand-link")
                    if not snap["recent_papers"]:
                        ui.label(HOME_COPY["empty_recent_papers"]).classes(
                            "an-muted text-sm py-3"
                        )
                    else:
                        for paper in snap["recent_papers"]:
                            with (
                                ui.row()
                                .classes(
                                    "an-list-row is-interactive w-full items-center justify-between gap-3 flex-nowrap"
                                )
                                .on(
                                    "click",
                                    lambda t=paper["title"]: ui.navigate.to(
                                        f"/library?q={quote(t)}"
                                    ),
                                )
                            ):
                                with ui.column().classes(
                                    "gap-0.5 min-w-0 flex-1 overflow-hidden"
                                ):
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
                                                app_ctx.basket.set_ids(
                                                    [pid], mode="add"
                                                ),
                                                ui.notify(
                                                    "已加入选材篮", type="positive"
                                                ),
                                            )
                                        ),
                                    ).props("flat round dense size=xs").on(
                                        "click.stop", lambda: None
                                    ).tooltip("加入选材篮")
                                with ui.row().classes("gap-1.5 items-center shrink-0"):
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
                        ui.label("近期研究成果").classes("an-section-title")
                        ui.button(
                            "全部成果",
                            icon="fact_check",
                            on_click=lambda: ui.navigate.to("/results"),
                        ).props("flat dense").classes("an-btn-brand-link")
                    if not snap["recent_results"]:
                        ui.label(HOME_COPY["empty_recent_results"]).classes(
                            "an-muted text-xs py-2.5"
                        )
                    else:
                        for item in snap["recent_results"]:
                            with (
                                ui.row()
                                .classes(
                                    "an-list-row is-interactive w-full items-center justify-between gap-3 flex-nowrap"
                                )
                                .on(
                                    "click",
                                    lambda r=item["id"]: ui.navigate.to(
                                        f"/results/{r}"
                                    ),
                                )
                            ):
                                with ui.column().classes(
                                    "gap-0.5 min-w-0 flex-1 overflow-hidden"
                                ):
                                    ui.label(item["title"]).classes(
                                        "text-[14px] font-semibold line-clamp-2 leading-snug w-full"
                                    )
                                    ui.label(item["summary"]).classes(
                                        "an-muted text-xs truncate w-full"
                                    )
                                ui.button(
                                    "分屏核对",
                                    icon="open_in_new",
                                    on_click=lambda r=item["id"]: ui.navigate.to(
                                        f"/results/{r}"
                                    ),
                                ).props("outline dense").classes("shrink-0")

            with ui.column().classes("w-full min-w-0 gap-3.5"):
                with ui.card().classes("an-card w-full p-5 flex flex-col gap-2"):
                    with ui.row().classes(
                        "w-full items-center justify-between pb-2 border-b border-[var(--an-border-hairline)]"
                    ):
                        ui.label("进行中的任务").classes("an-section-title")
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
                                with ui.column().classes(
                                    "w-full py-5 items-center text-center gap-1"
                                ):
                                    ui.icon("task_alt", size="22px").classes(
                                        "an-muted opacity-50"
                                    )
                                    ui.label(HOME_COPY["no_active_tasks"]).classes(
                                        "an-muted text-xs"
                                    )
                                return
                            for idx, task in enumerate(cards):
                                row_cls = (
                                    "w-full flex flex-col gap-2 py-3 cursor-pointer "
                                    "hover:bg-[var(--an-bg-subtle)] rounded-lg px-2 -mx-2 transition-colors"
                                )
                                if idx > 0:
                                    row_cls += (
                                        " border-t border-[var(--an-border-hairline)]"
                                    )
                                with (
                                    ui.element("div")
                                    .classes(row_cls)
                                    .on(
                                        "click",
                                        lambda tid=task["id"]: ui.navigate.to(
                                            f"/tasks?job={tid}"
                                        ),
                                    )
                                ):
                                    with ui.row().classes(
                                        "w-full items-start justify-between gap-2.5 flex-nowrap"
                                    ):
                                        ui.label(task["label"]).classes(
                                            "text-[13px] font-semibold line-clamp-2 leading-snug grow min-w-0"
                                        )
                                        with ui.element("div").classes("shrink-0"):
                                            job_status_chip(
                                                task,
                                                task["status_spec"].dimension,
                                                task["status_spec"].code,
                                            )
                                    ui.label(task["stage_text"]).classes(
                                        "an-muted text-xs"
                                    )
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

                with ui.card().classes("an-card w-full p-5 flex flex-col gap-1"):
                    ui.label("常用科研入口").classes(
                        "an-section-title pb-2 border-b border-[var(--an-border-hairline)]"
                    )
                    for label, route, desc in (
                        (
                            "科研检索与原文直读",
                            "/search",
                            "本地零费用关键词索引与高清页对照",
                        ),
                        (
                            "AI 研究方案编排",
                            "/research",
                            "从选材篮锁定材料范围与提取策略",
                        ),
                        ("操作指南手册", "/guide", "安全边界、SI 目录规则与事务回滚"),
                    ):
                        with (
                            ui.row()
                            .classes(
                                "an-list-row is-interactive w-full items-center justify-between gap-2"
                            )
                            .on("click", lambda r=route: ui.navigate.to(r))
                        ):
                            with ui.column().classes("gap-0 min-w-0"):
                                ui.label(label).classes("text-[13px] font-semibold")
                                ui.label(desc).classes(
                                    "text-[11.5px] an-muted truncate"
                                )
                            ui.icon("arrow_forward", size="14px").classes(
                                "an-muted shrink-0"
                            )
