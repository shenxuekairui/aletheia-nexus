"""Comfortable/compact /research page: Material snapshots, strategies, planning, and consent gates."""

from __future__ import annotations

import json
from typing import Any

from aletheia_nexus.workbench.jobs import TERMINAL
from aletheia_nexus.workbench.web.components.action_guard import action_guard, json_view
from aletheia_nexus.workbench.web.components.catalog_source_picker import (
    submit_catalog_sources,
)
from aletheia_nexus.workbench.web.components.status_chip import status_chip
from aletheia_nexus.workbench.web.presenters.research_presenter import (
    ResearchPresenter,
    default_strategy_for_task,
    task_requires_extra_pages_consent,
)


def render_research_page(app_ctx, query_params=None, task_id: str | None = None) -> None:
    """Render research workspace with strategy rules, local/remote planning, and consent resets."""
    from nicegui import ui

    ctx = app_ctx.lease
    presenter = ResearchPresenter(ctx, app_ctx.drafts)
    qp = query_params or {}
    known_ids = {r["id"] for r in ctx.library.scan()["items"]}
    draft = presenter.load_draft(known_doc_ids=known_ids)
    loaded_task = draft.get("task")
    is_new_task = not isinstance(loaded_task, dict)

    state: dict[str, Any] = {
        "goal": str(draft.get("goal") or ""),
        "include_si": bool(draft.get("include_si", False)),
        "mode": str(draft.get("mode") or "local"),
        "extraction_strategy": default_strategy_for_task(loaded_task, is_new=is_new_task),
        "context_pages": int(draft.get("context_pages") or 1),
        "query": str(draft.get("query") or ""),
        "rules_text": str(draft.get("rules_text") or ""),
        "planning_consent": False,
        "content_consent": False,
        "extra_pages_consent": False,
        "task": loaded_task,
        "jobs": list(app_ctx.hub.latest_snapshot().get("jobs") or ctx.jobs.list()),
        "active_task_id": task_id or str(qp.get("task_id") or ""),
    }

    with ui.column().classes("w-full gap-4"):
        # Canvas-native Page Header
        with ui.element("div").classes("an-page-header w-full"):
            with ui.column().classes("gap-0.5 min-w-0"):
                ui.label("05 · AI RESEARCH PROTOCOL").classes("an-section-kicker")
                ui.label("AI 研究任务工作台").classes("an-page-title")
                ui.label(
                    "锁定材料快照边界、配置策略规则与显式内容授权 · 任何草稿恢复或范围改动都会重置授权"
                ).classes("an-muted text-xs")
            with ui.row().classes("gap-2 items-center"):
                ui.button(
                    "管理选材篮",
                    icon="local_library",
                    on_click=lambda: ui.navigate.to("/library"),
                ).props("outline dense")
                ui.button(
                    "先去关键词检索",
                    icon="manage_search",
                    on_click=lambda: ui.navigate.to("/search"),
                ).props("flat dense")

        with ui.element("div").classes("an-protocol-shell w-full"):
            with ui.column().classes("min-w-0 w-full gap-4"):
                # Authoring Sheet (Steps 1 & 2)
                with ui.element("div").classes("an-reading-sheet w-full flex flex-col"):
                    with ui.element("div").classes("an-protocol-step flex flex-col gap-3"):
                        with ui.row().classes("items-center gap-2"):
                            ui.label("PROTOCOL 01").classes("an-section-kicker")
                            ui.label("研究目标、材料范围与提取策略").classes("an-serif font-semibold text-base")
                        goal_in = ui.textarea(
                            "科研提取或跨文献比较目标",
                            value=state["goal"],
                            placeholder="例如：提取所有催化材料的前驱体比例、反应温度、过电位 η10 与稳定性测试结论，并严格关联原文页码",
                        ).props("outlined rows=3").classes("w-full")

                        with ui.row().classes("w-full gap-3 items-center flex-wrap"):
                            ui.checkbox(
                                "纳入关联 SI PDF（仅支持已绑定且合法的 PDF 附件；非 PDF 附件提示边界）",
                                value=state["include_si"],
                                on_change=lambda e: _on_scope_change(include_si=bool(e.value)),
                            ).props("dense")

                        with ui.element("div").classes("grid grid-cols-1 md:grid-cols-12 gap-3 w-full items-center"):
                            ui.select(
                                {"local": "本地规则提取（零费用）", "deepseek": "外发模型提取（需授权）"},
                                value=state["mode"],
                                label="执行模式",
                                on_change=lambda e: _on_scope_change(mode=e.value),
                            ).props("outlined dense").classes("md:col-span-5 w-full")
                            ui.select(
                                {
                                    "source_first": "source_first · 先读原文",
                                    "direct": "direct · 直接提取",
                                },
                                value=state["extraction_strategy"],
                                label="提取策略",
                                on_change=lambda e: state.__setitem__("extraction_strategy", e.value),
                            ).props("outlined dense").classes("md:col-span-5 w-full")
                            ui.number(
                                "上下文页数",
                                value=state["context_pages"],
                                min=0,
                                max=5,
                                on_change=lambda e: state.__setitem__("context_pages", int(e.value or 1)),
                            ).props("outlined dense").classes("md:col-span-2 w-full")

                        with ui.row().classes("w-full gap-3 items-center flex-wrap"):
                            kw_in = ui.input(
                                "检索/聚焦关键词（可选）",
                                value=state["query"],
                            ).props("outlined dense").classes("w-64")
                            rules_in = ui.textarea(
                                "研究规则与限制条件（逐行一条）",
                                value=state["rules_text"],
                            ).props("outlined dense rows=2").classes("grow")

                        with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap pt-2 border-t border-[var(--an-border-hairline)]"):
                            plan_consent_cb = ui.checkbox(
                                "授权发送元数据生成远程研究计划（远程规划专属，本地规划不勾选）",
                                value=False,
                                on_change=lambda e: state.__setitem__("planning_consent", bool(e.value)),
                            ).props("dense")
                            with ui.row().classes("gap-2"):
                                ui.button(
                                    "生成本地零费用计划",
                                    icon="tune",
                                    on_click=action_guard(lambda: _generate_local_plan()),
                                ).props("outline color=primary")
                                ui.button(
                                    "远程自然语言规划",
                                    icon="auto_awesome",
                                    on_click=action_guard(lambda: _submit_remote_plan()),
                                ).props("outline")

                    # Step 2: Plan preview, consent gates & Execute
                    plan_col = ui.column().classes("w-full gap-0")

                live_col = ui.column().classes("w-full gap-2")

            # Right Sticky Material Snapshot Boundary Ledger
            scope_card = ui.element("aside").classes(
                "an-desk-marginalia an-reading-sheet w-full p-5 flex flex-col gap-3 sticky top-16"
            )

        def render_scope_bar():
            scope_card.clear()
            summary = app_ctx.basket.summary()
            with scope_card:
                ui.label("材料快照边界 · SCOPE").classes("an-section-kicker")
                with ui.row().classes("w-full items-baseline justify-between gap-2"):
                    ui.label(f"{summary['paper_count']} 篇论文").classes("an-serif text-lg font-semibold")
                    ui.label(f"{summary['source_count']} 份来源").classes("an-mono text-xs an-muted")

                if summary["paper_count"] == 0:
                    ui.label(
                        "当前选材篮为空，无法生成研究材料快照；请先前往文献库或科研检索勾选论文加入选材篮。"
                    ).classes("an-warn-banner w-full text-xs")
                else:
                    ui.label("修改来源集合会立即重置外部模型与扩展页授权。").classes("an-info-banner w-full text-xs")
                    with ui.column().classes("w-full gap-0"):
                        for grp in (summary.get("groups") or [])[:8]:
                            cnt = grp.get("source_count") or len(grp.get("member_ids") or []) or 1
                            display_title = (
                                grp.get("title_zh")
                                or grp.get("title_original")
                                or grp.get("title")
                                or grp.get("id")
                                or ""
                            )
                            with ui.element("div").classes("an-list-row w-full flex flex-col gap-0.5"):
                                ui.label(display_title).classes(
                                    "text-xs font-medium line-clamp-2 leading-snug w-full an-serif"
                                )
                                ui.label(f"{cnt} 份绑定来源").classes("an-mono text-[11px] an-muted")
                        extra = len(summary.get("groups") or []) - 8
                        if extra > 0:
                            ui.label(f"其余 {extra} 篇已在选材篮中").classes("an-muted text-[11px] pt-2")

        render_scope_bar()

    def _reset_consents():
        state["planning_consent"] = False
        state["content_consent"] = False
        state["extra_pages_consent"] = False
        plan_consent_cb.set_value(False)

    def _save_draft():
        presenter.save_draft(
            {
                "goal": goal_in.value or "",
                "include_si": state["include_si"],
                "mode": state["mode"],
                "context_pages": state["context_pages"],
                "query": kw_in.value or "",
                "rules_text": rules_in.value or "",
                "task": state["task"],
                "document_ids": app_ctx.basket.ids(),
            }
        )

    def _on_scope_change(**updates):
        state.update(updates)
        _reset_consents()
        _save_draft()

    def _generate_local_plan():
        selected_rows = [ctx.library.get(pid) for pid in app_ctx.basket.ids()]
        selected_rows = [r for r in selected_rows if r]
        submit_catalog_sources(
            ctx,
            selected_rows,
            lambda resolved_ids: _finish_local_plan(resolved_ids),
            action_label="锁定来源并生成本地计划",
        )

    def _finish_local_plan(resolved_ids: list[str]):
        rules = [line.strip() for line in (rules_in.value or "").splitlines() if line.strip()]
        task = presenter.build_local_plan(
            goal_in.value or "",
            resolved_ids,
            include_si=state["include_si"],
            mode=state["mode"],
            extraction_strategy=state["extraction_strategy"],
            context_pages=state["context_pages"],
            query=kw_in.value or "",
            rules=rules or None,
        )
        state["task"] = task
        _reset_consents()
        _save_draft()
        render_plan()
        ui.notify("已生成结构化研究计划（本次未调用模型）", type="positive", position="bottom-right", timeout=1400)

    def _submit_remote_plan():
        selected_rows = [ctx.library.get(pid) for pid in app_ctx.basket.ids()]
        selected_rows = [r for r in selected_rows if r]
        submit_catalog_sources(
            ctx,
            selected_rows,
            lambda resolved_ids: (
                presenter.submit_remote_plan(
                    goal_in.value or "",
                    resolved_ids,
                    include_si=state["include_si"],
                    planning_consent=state["planning_consent"],
                ),
                _reset_consents(),
                ui.notify("已提交远程研究规划任务，请在下方查看", type="positive"),
                render_live(),
            ),
            action_label="锁定来源并提交远程规划",
        )

    def render_plan():
        plan_col.clear()
        with plan_col:
            task = state["task"]
            if not isinstance(task, dict):
                return
            needs_extra = task_requires_extra_pages_consent(task)
            with ui.element("div").classes("an-protocol-step flex flex-col gap-3"):
                with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                    with ui.row().classes("items-center gap-2"):
                        ui.label("PROTOCOL 02").classes("an-section-kicker")
                        ui.label("计划预览、策略核验与执行授权").classes("an-serif font-semibold text-base")
                    with ui.row().classes("gap-1.5 items-center"):
                        status_chip("science", "source_located")
                        ui.label(
                            f"策略: {default_strategy_for_task(task, is_new=False)} · 模式: {task.get('mode', 'local')}"
                        ).classes("an-id-badge")

                task_json = ui.textarea(
                    "专家研究计划 JSON（可核对字段与页码设置）",
                    value=json.dumps(task, ensure_ascii=False, indent=2),
                ).props("outlined dense rows=8").classes("w-full font-mono text-xs")

                if task.get("mode", "local") != "local":
                    ui.checkbox(
                        "我明确授权将已选定材料的相关内容发送至外部模型执行本研究任务",
                        value=state["content_consent"],
                        on_change=lambda e: state.__setitem__("content_consent", bool(e.value)),
                    ).props("dense")

                if needs_extra:
                    ui.checkbox(
                        "我额外授权模型在证据不足时按预算自动补充阅读额外页码（extra_pages_consent）",
                        value=state["extra_pages_consent"],
                        on_change=lambda e: state.__setitem__("extra_pages_consent", bool(e.value)),
                    ).props("dense")

                def save_plan_edits():
                    edited = json.loads(task_json.value or "{}")
                    rules = [line.strip() for line in (rules_in.value or "").splitlines() if line.strip()]
                    state["task"] = presenter.apply_plan_edits(
                        edited,
                        extraction_strategy=state["extraction_strategy"],
                        context_pages=state["context_pages"],
                        query=kw_in.value or "",
                        rules=rules or None,
                    )
                    _save_draft()
                    render_plan()
                    ui.notify("已更新并校验研究计划", type="positive")

                def execute_now():
                    job = presenter.submit_execute(
                        state["task"],
                        content_consent=state["content_consent"],
                        extra_pages_consent=state["extra_pages_consent"],
                    )
                    _reset_consents()
                    state["jobs"] = ctx.jobs.list()
                    render_live()
                    ui.notify(f"已提交研究执行任务：{job.get('id')}", type="positive")

                with ui.row().classes("w-full justify-end gap-2"):
                    ui.button(
                        "保存策略与规则修改",
                        icon="save",
                        on_click=action_guard(save_plan_edits),
                    ).props("outline dense")
                    ui.button(
                        "执行研究任务",
                        icon="play_circle",
                        on_click=action_guard(execute_now),
                    ).props("color=primary")

    def render_live():
        if getattr(live_col, "is_deleted", False):
            return
        jobs = [
            j
            for j in state["jobs"]
            if j.get("kind") in {"research", "research_plan"}
        ][:4]
        live_col.clear()
        with live_col:
            if not jobs:
                return
            ui.label("近期研究规划与执行记录").classes("an-section-kicker pt-2")
            with ui.element("div").classes("an-reading-sheet w-full px-5 py-2 flex flex-col"):
                for j in jobs:
                    with ui.element("div").classes("an-list-row w-full flex-col gap-2"):
                        with ui.row().classes("w-full items-center justify-between gap-2"):
                            ui.label(f"{j.get('label') or j.get('kind')} · {j.get('stage') or ''}").classes(
                                "font-semibold text-xs truncate grow"
                            )
                            status_chip("acquisition", j.get("status"))
                            if j.get("status") in TERMINAL and isinstance(j.get("result"), dict):
                                res_task = j["result"].get("task")
                                if isinstance(res_task, dict):
                                    ui.button(
                                        "载入此计划",
                                        on_click=lambda t=res_task: (
                                            state.update(
                                                task=t,
                                                extraction_strategy=default_strategy_for_task(t, is_new=False),
                                            ),
                                            _reset_consents(),
                                            render_plan(),
                                        ),
                                    ).props("flat dense size=sm color=primary")
                        json_view(j, label="研究任务状态明细（专家）")

    app_ctx.basket.subscribe(render_scope_bar)
    app_ctx.hub.subscribe_page(
        "research",
        lambda snap: (
            state.update(jobs=list(snap.get("jobs") or [])),
            render_live(),
        ),
    )
    render_plan()
    render_live()
