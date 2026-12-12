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
    RESEARCH_MODE_OPTIONS,
    ResearchPresenter,
    default_strategy_for_task,
    normalize_research_mode,
    task_requires_extra_pages_consent,
)


def render_research_page(
    app_ctx, query_params=None, task_id: str | None = None
) -> None:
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
        "mode": normalize_research_mode(draft.get("mode") or "local"),
        "extraction_strategy": default_strategy_for_task(
            loaded_task, is_new=is_new_task
        ),
        "context_pages": int(draft.get("context_pages") or 1),
        "query": str(draft.get("query") or ""),
        "rules_text": str(draft.get("rules_text") or ""),
        "planning_consent": False,
        "content_consent": False,
        "extra_pages_consent": False,
        "task": loaded_task,
        "table_notices": list(presenter.last_table_notices),
        "jobs": list(app_ctx.hub.latest_snapshot().get("jobs") or ctx.jobs.list()),
        "active_task_id": task_id or str(qp.get("task_id") or ""),
    }

    with ui.column().classes("w-full gap-4"):
        # Canvas-native Page Header
        with ui.element("div").classes("an-page-header w-full"):
            with ui.column().classes("gap-0.5 min-w-0"):
                ui.label("AI 研究任务工作台").classes("an-page-title")
                ui.label(
                    "描述你想提取或对比的科研问题，系统会基于选材篮中的文献生成可核对的研究计划；改动选材范围会自动重置外部授权。"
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
                with ui.element("div").classes(
                    "an-reading-sheet w-full flex flex-col gap-1"
                ):
                    with ui.element("div").classes(
                        "an-protocol-step flex flex-col gap-3"
                    ):
                        with ui.row().classes("items-center gap-2"):
                            ui.label("01").classes("an-step-badge")
                            ui.label("设定研究目标与方式").classes("an-section-title")
                        goal_in = (
                            ui.textarea(
                                "研究目标或问题",
                                value=state["goal"],
                                placeholder="例如：提取所有催化材料的前驱体比例、反应温度、过电位 η10 与稳定性测试结论，并严格关联原文页码",
                            )
                            .props("outlined rows=3")
                            .classes("w-full")
                        )
                        ui.label(
                            "用自然语言说明你想提取的实验参数、性能指标或跨文献对比问题。"
                        ).classes("an-field-hint -mt-1")

                        with ui.column().classes("w-full gap-0"):
                            with ui.element("div").classes("an-option-row w-full"):
                                with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                    ui.label("纳入关联的补充材料 (SI)").classes(
                                        "text-[13px] font-medium"
                                    )
                                    ui.label(
                                        "同时阅读已绑定且通过校验的 SI PDF、Excel (.xlsx) 与 CSV/TSV 原始数据表，精确关联页码与工作表单元格。"
                                    ).classes("an-field-hint")
                                ui.checkbox(
                                    "",
                                    value=state["include_si"],
                                    on_change=lambda e: _on_scope_change(
                                        include_si=bool(e.value)
                                    ),
                                ).props("dense")

                            with ui.element("div").classes(
                                "an-option-row w-full items-center"
                            ):
                                with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                    ui.label("运行方式").classes(
                                        "text-[13px] font-medium"
                                    )
                                    ui.label(
                                        "本地模式完全免费且数据不出本机；选择 AI 深度分析会在执行前请你单独确认内容授权。"
                                    ).classes("an-field-hint")
                                mode_select = (
                                    ui.select(
                                        RESEARCH_MODE_OPTIONS,
                                        value=state["mode"]
                                        if state["mode"] in RESEARCH_MODE_OPTIONS
                                        else "local",
                                        on_change=lambda e: _on_scope_change(
                                            mode=e.value
                                        ),
                                    )
                                    .props("outlined dense")
                                    .classes("w-64 shrink-0")
                                )

                        with ui.expansion(
                            "高级提取策略与自定义规则",
                            icon="tune",
                            value=False,
                        ).classes("an-advanced-panel w-full"):
                            with ui.column().classes("w-full gap-0 px-4 pb-3"):
                                with ui.element("div").classes(
                                    "an-option-row w-full items-center"
                                ):
                                    with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                        ui.label("证据阅读策略").classes(
                                            "text-[13px] font-medium"
                                        )
                                        ui.label(
                                            "推荐“先定位原文证据再汇总”，能显著降低遗漏并确保每条结论精确落到原页。"
                                        ).classes("an-field-hint")
                                    ui.select(
                                        {
                                            "source_first": "先定位原文证据再汇总（推荐）",
                                            "direct": "直接按目标提取",
                                        },
                                        value=state["extraction_strategy"],
                                        on_change=lambda e: state.__setitem__(
                                            "extraction_strategy", e.value
                                        ),
                                    ).props("outlined dense").classes("w-64 shrink-0")

                                with ui.element("div").classes(
                                    "an-option-row w-full items-center"
                                ):
                                    with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                        ui.label("上下文扩展页数").classes(
                                            "text-[13px] font-medium"
                                        )
                                        ui.label(
                                            "命中关键段落时额外读取前后几页，避免遗漏实验条件说明（默认 1 页）。"
                                        ).classes("an-field-hint")
                                    ui.number(
                                        value=state["context_pages"],
                                        min=0,
                                        max=5,
                                        on_change=lambda e: state.__setitem__(
                                            "context_pages", int(e.value or 1)
                                        ),
                                    ).props("outlined dense").classes("w-28 shrink-0")

                                with ui.element("div").classes(
                                    "an-option-row w-full flex-col gap-1.5"
                                ):
                                    ui.label("聚焦关键词（可选）").classes(
                                        "text-[13px] font-medium"
                                    )
                                    ui.label(
                                        "优先聚焦包含这些关键词的章节或表格，缩小阅读范围。"
                                    ).classes("an-field-hint")
                                    kw_in = (
                                        ui.input(
                                            placeholder="例如：overpotential, Tafel slope, Bader charge",
                                            value=state["query"],
                                        )
                                        .props("outlined dense")
                                        .classes("w-full")
                                    )

                                with ui.element("div").classes(
                                    "an-option-row w-full flex-col gap-1.5"
                                ):
                                    ui.label("研究规则与限制条件（每行一条）").classes(
                                        "text-[13px] font-medium"
                                    )
                                    ui.label(
                                        "输入需要严格遵守的口径，例如“仅提取室温条件下的过电位数据”。"
                                    ).classes("an-field-hint")
                                    rules_in = (
                                        ui.textarea(
                                            value=state["rules_text"],
                                            placeholder="每行一条限制规则（可选）",
                                        )
                                        .props("outlined dense rows=2")
                                        .classes("w-full")
                                    )

                        with ui.column().classes(
                            "w-full gap-2.5 pt-3 border-t border-[var(--an-border-hairline)]"
                        ):
                            with ui.column().classes("gap-0.5 w-full"):
                                plan_consent_cb = ui.checkbox(
                                    "授权发送文献元数据以使用远程 AI 协助规划",
                                    value=False,
                                    on_change=lambda e: state.__setitem__(
                                        "planning_consent", bool(e.value)
                                    ),
                                ).props("dense")
                                ui.label(
                                    "仅点击“远程自然语言规划”时需要勾选，不会发送 PDF 正文；本地规划无需勾选。"
                                ).classes("an-field-hint pl-6")
                            with ui.row().classes("w-full justify-end gap-2"):
                                ui.button(
                                    "生成本地零费用计划",
                                    icon="tune",
                                    on_click=action_guard(
                                        lambda: _generate_local_plan()
                                    ),
                                ).props("outline color=primary")
                                ui.button(
                                    "远程自然语言规划",
                                    icon="auto_awesome",
                                    on_click=action_guard(
                                        lambda: _submit_remote_plan()
                                    ),
                                ).props("outline")

                    # Step 2: Plan preview, consent gates & Execute
                    plan_col = ui.column().classes("w-full gap-0")

                live_col = ui.column().classes("w-full gap-2")

            # Right Sticky Material Snapshot Boundary Lens (Satin Glass)
            scope_card = ui.element("aside").classes(
                "an-surface-glass rounded-2xl w-full p-5 flex flex-col gap-3 sticky top-[74px] max-lg:static"
            )

        def render_scope_bar():
            scope_card.clear()
            summary = app_ctx.basket.summary()
            with scope_card:
                ui.label("本次研究范围").classes("an-section-title")
                with ui.row().classes("w-full items-baseline justify-between gap-2"):
                    ui.label(f"{summary['paper_count']} 篇论文").classes(
                        "text-lg font-bold an-tabular"
                    )
                    ui.label(f"共 {summary['source_count']} 份来源").classes(
                        "an-tabular text-xs an-muted"
                    )

                if summary["paper_count"] == 0:
                    ui.label(
                        "当前选材篮为空，无法生成研究材料快照；请先前往文献库或科研检索勾选论文加入选材篮。"
                    ).classes("an-warn-banner w-full text-xs")
                else:
                    ui.label(
                        "修改选材篮中的文献会立即重置外部模型授权，确保不会误发未确认的论文。"
                    ).classes("an-info-banner w-full text-xs")
                    with ui.column().classes("w-full gap-0"):
                        for grp in (summary.get("groups") or [])[:8]:
                            cnt = (
                                grp.get("source_count")
                                or len(grp.get("member_ids") or [])
                                or 1
                            )
                            display_title = (
                                grp.get("title_zh")
                                or grp.get("title_original")
                                or grp.get("title")
                                or grp.get("id")
                                or ""
                            )
                            with ui.element("div").classes(
                                "an-list-row w-full flex flex-col gap-0.5"
                            ):
                                ui.label(display_title).classes(
                                    "text-xs font-medium line-clamp-2 leading-snug w-full"
                                )
                                ui.label(f"{cnt} 份绑定来源").classes(
                                    "an-tabular text-[11px] an-muted"
                                )
                        extra = len(summary.get("groups") or []) - 8
                        if extra > 0:
                            ui.label(f"其余 {extra} 篇已在选材篮中").classes(
                                "an-muted text-[11px] pt-2"
                            )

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
        rules = [
            line.strip() for line in (rules_in.value or "").splitlines() if line.strip()
        ]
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
        state["table_notices"] = list(presenter.last_table_notices)
        _reset_consents()
        _save_draft()
        render_plan()
        ui.notify(
            "已生成结构化研究计划（本次未调用模型）",
            type="positive",
            position="bottom-right",
            timeout=1400,
        )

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
            docs_list = task.get("documents") or []
            task_mode = str(task.get("mode") or "local")
            strat_code = default_strategy_for_task(task, is_new=False)
            strat_label = (
                "先定位原文证据再汇总"
                if strat_code == "source_first"
                else "直接按目标提取"
            )
            mode_label = (
                "本地零费用规则提取"
                if task_mode == "local"
                else "AI 图文混合分析（需确认下方授权）"
                if task_mode == "hybrid"
                else "AI 深度文本分析（需确认下方授权）"
            )

            with ui.element("div").classes("an-protocol-step flex flex-col gap-3"):
                with ui.row().classes(
                    "w-full items-center justify-between gap-2 flex-wrap"
                ):
                    with ui.row().classes("items-center gap-2"):
                        ui.label("02").classes("an-step-badge")
                        ui.label("核对研究计划并执行").classes("an-section-title")
                    status_chip("science", "source_located")

                if state.get("table_notices"):
                    with ui.element("div").classes(
                        "an-warn-banner w-full flex flex-col gap-1 text-xs"
                    ):
                        ui.label(
                            "部分关联表格 SI 因体量超出安全上限已跳过完整内容注入（可在任务后按需拆表或导出查看）："
                        ).classes("font-semibold")
                        for notice in state["table_notices"]:
                            fname = str(notice.get("filename") or "未知表格")
                            reason_code = str(notice.get("reason") or "")
                            reason_txt = (
                                "超出单元格上限"
                                if reason_code == "max_cells_exceeded"
                                else "超出文件体积上限"
                                if reason_code == "max_bytes_exceeded"
                                else reason_code or "体量超限"
                            )
                            sheets = [
                                str(s)
                                for s in (notice.get("available_sheets") or [])
                                if s
                            ]
                            sheets_txt = (
                                f"；可用工作表：{', '.join(sheets)}" if sheets else ""
                            )
                            ui.label(f"• {fname}（{reason_txt}{sheets_txt}）")

                with ui.element("div").classes("an-plan-summary w-full"):
                    with ui.row().classes(
                        "w-full items-center justify-between gap-2 flex-wrap"
                    ):
                        ui.label("已就绪 · 中文计划摘要").classes(
                            "text-xs font-semibold text-[var(--an-primary)]"
                        )
                        ui.label(
                            f"策略：{strat_label} · 上下文 ±{state['context_pages']} 页"
                        ).classes("an-meta-pill")
                    ui.label(
                        f"研究目标：{task.get('objective') or state['goal'] or '未填写'}"
                    ).classes("text-[13px] font-medium leading-relaxed")
                    with ui.row().classes("w-full gap-3 flex-wrap text-xs an-muted"):
                        ui.label(
                            f"锁定材料：{len(docs_list)} 份来源（{'含关联 SI' if state['include_si'] else '仅论文正文'}）"
                        )
                        ui.label(f"执行方式：{mode_label}")
                        if (kw_in.value or "").strip():
                            ui.label(f"聚焦关键词：{(kw_in.value or '').strip()}")

                if task_mode != "local" or needs_extra:
                    with ui.element("div").classes("an-consent-inset w-full"):
                        if task_mode != "local":
                            ui.checkbox(
                                "我明确授权将已选定材料的相关内容发送至外部模型执行本研究任务",
                                value=state["content_consent"],
                                on_change=lambda e: state.__setitem__(
                                    "content_consent", bool(e.value)
                                ),
                            ).props("dense")
                            ui.label(
                                "仅发送下方研究计划对应的材料片段，完成后结果仍会回到原文页码核对。"
                            ).classes("an-field-hint pl-6")

                        if needs_extra:
                            ui.checkbox(
                                "允许在初步证据不足时，按预算自动补充阅读额外页码",
                                value=state["extra_pages_consent"],
                                on_change=lambda e: state.__setitem__(
                                    "extra_pages_consent", bool(e.value)
                                ),
                            ).props("dense")
                            ui.label(
                                "仅在首次命中页缺少完整实验参数时触发补充阅读，费用仍受单次上限保护。"
                            ).classes("an-field-hint pl-6")

                def save_plan_edits():
                    edited = json.loads(task_json.value or "{}")
                    rules = [
                        line.strip()
                        for line in (rules_in.value or "").splitlines()
                        if line.strip()
                    ]
                    state["task"] = presenter.apply_plan_edits(
                        edited,
                        extraction_strategy=state["extraction_strategy"],
                        context_pages=state["context_pages"],
                        query=kw_in.value or "",
                        rules=rules or None,
                    )
                    state["table_notices"] = list(presenter.last_table_notices)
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

                with ui.expansion(
                    "查看或编辑原始计划 JSON（高级）",
                    icon="data_object",
                    value=False,
                ).classes("an-advanced-panel w-full"):
                    with ui.column().classes("w-full gap-2 p-3"):
                        task_json = (
                            ui.textarea(
                                "原始计划 JSON（可逐项修改页码与策略字段）",
                                value=json.dumps(task, ensure_ascii=False, indent=2),
                            )
                            .props("outlined dense rows=8")
                            .classes("w-full font-mono text-xs")
                        )
                        with ui.row().classes("w-full justify-end"):
                            ui.button(
                                "保存策略与规则修改",
                                icon="save",
                                on_click=action_guard(save_plan_edits),
                            ).props("outline dense")

                with ui.row().classes("w-full justify-end gap-2 pt-1"):
                    ui.button(
                        "执行研究任务",
                        icon="play_circle",
                        on_click=action_guard(execute_now),
                    ).props("color=primary")

    def render_live():
        if getattr(live_col, "is_deleted", False):
            return
        jobs = [
            j for j in state["jobs"] if j.get("kind") in {"research", "research_plan"}
        ][:4]
        live_col.clear()
        with live_col:
            if not jobs:
                return
            ui.label("近期研究规划与执行记录").classes("an-section-title pt-2")
            with ui.element("div").classes(
                "an-reading-sheet w-full px-5 py-2 flex flex-col"
            ):
                for j in jobs:
                    with ui.element("div").classes("an-list-row w-full flex-col gap-2"):
                        with ui.row().classes(
                            "w-full items-center justify-between gap-2"
                        ):
                            ui.label(
                                f"{j.get('label') or j.get('kind')} · {j.get('stage') or ''}"
                            ).classes("font-semibold text-xs truncate grow")
                            status_chip("acquisition", j.get("status"))
                            if j.get("status") in TERMINAL and isinstance(
                                j.get("result"), dict
                            ):
                                res_task = j["result"].get("task")
                                if isinstance(res_task, dict):
                                    res_env = j["result"]
                                    ui.button(
                                        "载入此计划",
                                        on_click=lambda t=res_task, env=res_env: (
                                            state.update(
                                                task=t,
                                                table_notices=presenter.capture_table_notices_from_envelope(
                                                    env
                                                ),
                                                mode=normalize_research_mode(
                                                    t.get("mode")
                                                ),
                                                extraction_strategy=default_strategy_for_task(
                                                    t, is_new=False
                                                ),
                                            ),
                                            mode_select.set_value(
                                                state["mode"]
                                                if state["mode"]
                                                in RESEARCH_MODE_OPTIONS
                                                else "local"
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
