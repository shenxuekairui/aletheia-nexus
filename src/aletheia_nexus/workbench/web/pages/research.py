"""Comfortable/compact /research page: Material snapshots, strategies, planning, and consent gates."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from aletheia_nexus.workbench.jobs import TERMINAL
from aletheia_nexus.workbench.web.components.action_guard import action_guard, json_view
from aletheia_nexus.workbench.web.components.catalog_source_picker import (
    submit_catalog_sources,
)
from aletheia_nexus.workbench.web.components.status_chip import (
    job_status_chip,
    status_chip,
)
from aletheia_nexus.workbench.web.presenters.research_presenter import (
    RESEARCH_MODE_OPTIONS,
    ResearchPresenter,
    default_strategy_for_task,
    normalize_research_mode,
    task_requires_extra_pages_consent,
)
from aletheia_nexus.workbench.web.status_registry import job_status_summary

from ..copy import table_limit_label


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
    current_basket_ids = list(dict.fromkeys(str(x) for x in app_ctx.basket.ids() if x))
    draft_doc_ids = list(
        dict.fromkeys(
            str(x)
            for x in (draft.get("document_ids") or draft.get("basket_ids") or [])
            if x
        )
    )
    basket_mismatch = isinstance(loaded_task, dict) and (
        draft_doc_ids != current_basket_ids
    )
    if basket_mismatch:
        presenter.bump_scope_epoch(clear_notices=True)

    initial_stale = bool(
        isinstance(loaded_task, dict)
        and (
            draft.get("task_stale")
            or draft.get("scope_unconfirmed")
            or basket_mismatch
            or presenter.confirmed_scope is None
        )
    )
    initial_include_si = bool(draft.get("include_si", False))
    initial_notices = (
        list(presenter.last_table_notices)
        if (initial_include_si and not initial_stale)
        else []
    )

    state: dict[str, Any] = {
        "goal": str(draft.get("goal") or ""),
        "include_si": initial_include_si,
        "mode": normalize_research_mode(draft.get("mode") or "local"),
        "extraction_strategy": str(
            draft.get("extraction_strategy")
            or default_strategy_for_task(loaded_task, is_new=is_new_task)
        ),
        "context_pages": int(
            draft.get("context_pages") if draft.get("context_pages") is not None else 1
        ),
        "query": str(draft.get("query") or ""),
        "rules_text": str(draft.get("rules_text") or ""),
        "basket_ids": current_basket_ids,
        "planning_consent": False,
        "content_consent": False,
        "extra_pages_consent": False,
        "task": loaded_task,
        "task_stale": initial_stale,
        "table_notices": initial_notices,
        "jobs": list(app_ctx.hub.latest_snapshot().get("jobs") or ctx.jobs.list()),
        "active_task_id": task_id or str(qp.get("task_id") or ""),
        "pending_plan_job_id": None,
        "pending_plan_scope_epoch": None,
        "suppress_change": False,
    }
    consent_cbs: dict[str, Any] = {"content": None, "extra": None}
    stale_banner_slot: Any = None
    plan_status_label: Any = None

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
                                on_change=lambda e: _on_scope_change(
                                    goal=str(e.value or "")
                                ),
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
                                        "本地模式整理原文材料，不提取字段。选择 AI 分析时，执行前需单独授权发送材料。"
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
                                    strategy_select = (
                                        ui.select(
                                            {
                                                "source_first": "先定位原文证据再汇总（推荐）",
                                                "direct": "直接按目标提取",
                                            },
                                            value=state["extraction_strategy"],
                                            on_change=lambda e: _on_scope_change(
                                                extraction_strategy=str(
                                                    e.value or "source_first"
                                                )
                                            ),
                                        )
                                        .props("outlined dense")
                                        .classes("w-64 shrink-0")
                                    )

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
                                    context_pages_num = (
                                        ui.number(
                                            value=state["context_pages"],
                                            min=0,
                                            max=5,
                                            on_change=lambda e: _on_scope_change(
                                                context_pages=int(
                                                    e.value
                                                    if e.value is not None
                                                    else 1
                                                )
                                            ),
                                        )
                                        .props("outlined dense")
                                        .classes("w-28 shrink-0")
                                    )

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
                                            on_change=lambda e: _on_scope_change(
                                                query=str(e.value or "")
                                            ),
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
                                            on_change=lambda e: _on_scope_change(
                                                rules_text=str(e.value or "")
                                            ),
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
            if getattr(scope_card, "is_deleted", False):
                return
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
        if not getattr(plan_consent_cb, "is_deleted", False):
            plan_consent_cb.set_value(False)
        for key in ("content", "extra"):
            cb = consent_cbs.get(key)
            if cb is not None and not getattr(cb, "is_deleted", False):
                cb.set_value(False)

    def _save_draft():
        payload: dict[str, Any] = {
            "goal": goal_in.value or "",
            "include_si": bool(state["include_si"]),
            "mode": normalize_research_mode(state["mode"]),
            "extraction_strategy": state["extraction_strategy"],
            "context_pages": int(state["context_pages"]),
            "query": kw_in.value or "",
            "rules_text": rules_in.value or "",
            "task": state["task"],
            "document_ids": list(
                dict.fromkeys(str(x) for x in app_ctx.basket.ids() if x)
            ),
            "task_stale": bool(state.get("task_stale")),
            "scope_unconfirmed": bool(state.get("task_stale")),
            "scope_epoch": presenter.scope_epoch,
        }
        if not state.get("task_stale") and isinstance(presenter.confirmed_scope, dict):
            payload["scope_digest"] = presenter.confirmed_scope.get("scope_digest")
            payload["task_digest"] = presenter.confirmed_scope.get("task_digest")
        presenter.save_draft(payload)

    def _render_stale_banner():
        if plan_status_label is not None and not getattr(
            plan_status_label, "is_deleted", False
        ):
            plan_status_label.set_text(
                "待重建确认 · 当前计划已过期"
                if state.get("task_stale")
                else "已就绪 · 中文计划摘要"
            )
        if stale_banner_slot is None or getattr(stale_banner_slot, "is_deleted", False):
            return
        stale_banner_slot.clear()
        if not state.get("task_stale"):
            return
        with stale_banner_slot:
            with ui.element("div").classes(
                "an-warn-banner w-full flex items-center justify-between gap-2 flex-wrap text-xs"
            ):
                ui.label(
                    "研究范围、参数或计划 JSON 已变更（或源自未确认的克隆/历史草稿），原计划已失效。请先点击右侧按钮重建计划并重新核对，或点击“保存策略与规则修改”完成校验后再勾选授权。"
                ).classes("font-medium flex-1 min-w-[220px]")
                ui.button(
                    "按当前范围重建计划",
                    icon="refresh",
                    on_click=action_guard(lambda: _generate_local_plan()),
                ).props("outline dense color=primary")

    def _on_scope_change(**updates):
        if state.get("suppress_change"):
            return
        if updates:
            normalized = {}
            for k, v in updates.items():
                normalized[k] = normalize_research_mode(v) if k == "mode" else v
            if not any(state.get(k) != v for k, v in normalized.items()):
                return
            state.update(normalized)
        presenter.bump_scope_epoch(clear_notices=True)
        state["table_notices"] = []
        state["pending_plan_job_id"] = None
        state["pending_plan_scope_epoch"] = None
        if isinstance(state.get("task"), dict):
            state["task_stale"] = True
        _reset_consents()
        _save_draft()
        render_plan()

    def _generate_local_plan():
        epoch_at_open = presenter.scope_epoch
        basket_at_open = list(dict.fromkeys(str(x) for x in app_ctx.basket.ids() if x))
        selected_rows = [ctx.library.get(pid) for pid in basket_at_open]
        selected_rows = [r for r in selected_rows if r]
        submit_catalog_sources(
            ctx,
            selected_rows,
            lambda resolved_ids: _finish_local_plan(
                resolved_ids,
                expected_epoch=epoch_at_open,
                expected_basket=basket_at_open,
            ),
            action_label="锁定来源并生成本地计划",
        )

    def _finish_local_plan(
        resolved_ids: list[str],
        *,
        expected_epoch: int,
        expected_basket: list[str],
    ):
        current_basket = list(dict.fromkeys(str(x) for x in app_ctx.basket.ids() if x))
        if presenter.scope_epoch != expected_epoch or current_basket != expected_basket:
            _reset_consents()
            raise ValueError("研究范围在确认来源期间已变更，请重新生成研究计划。")
        rules = [
            line.strip() for line in (rules_in.value or "").splitlines() if line.strip()
        ]
        task = presenter.build_local_plan(
            goal_in.value or "",
            resolved_ids,
            include_si=bool(state["include_si"]),
            mode=state["mode"],
            extraction_strategy=state["extraction_strategy"],
            context_pages=int(state["context_pages"]),
            query=kw_in.value or "",
            rules=rules or None,
        )
        state["task"] = task
        state["task_stale"] = False
        state["basket_ids"] = current_basket
        state["table_notices"] = (
            list(presenter.last_table_notices) if state["include_si"] else []
        )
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
        planning_ok = bool(state["planning_consent"])
        if not planning_ok:
            raise ValueError(
                "远程自然语言规划需先勾选“明确授权发送元数据以生成研究方案”。"
            )
        epoch_at_open = presenter.scope_epoch
        basket_at_open = list(dict.fromkeys(str(x) for x in app_ctx.basket.ids() if x))
        goal_at_open = goal_in.value or ""
        include_si_at_open = bool(state["include_si"])
        selected_rows = [ctx.library.get(pid) for pid in basket_at_open]
        selected_rows = [r for r in selected_rows if r]
        # Immediately consume UI consent checkbox before opening dialog/submitting
        _reset_consents()

        def _finish_remote(resolved_ids: list[str]):
            current_basket = list(
                dict.fromkeys(str(x) for x in app_ctx.basket.ids() if x)
            )
            if (
                presenter.scope_epoch != epoch_at_open
                or current_basket != basket_at_open
            ):
                _reset_consents()
                raise ValueError(
                    "研究范围在确认来源期间已变更，请重新勾选授权后再提交。"
                )
            grant = presenter.issue_plan_consent_grant(
                goal_at_open,
                resolved_ids,
                include_si=include_si_at_open,
            )
            job = presenter.submit_remote_plan(
                goal_at_open,
                resolved_ids,
                include_si=include_si_at_open,
                planning_consent=planning_ok,
                consent_grant=grant,
                expected_scope_epoch=epoch_at_open,
            )
            state["pending_plan_job_id"] = job.get("id")
            state["pending_plan_scope_epoch"] = epoch_at_open
            state["jobs"] = ctx.jobs.list()
            ui.notify("已提交远程研究规划任务，请在下方查看", type="positive")
            render_live()

        submit_catalog_sources(
            ctx,
            selected_rows,
            _finish_remote,
            action_label="锁定来源并提交远程规划",
        )

    def render_plan():
        nonlocal stale_banner_slot, plan_status_label
        if getattr(plan_col, "is_deleted", False):
            return
        consent_cbs["content"] = None
        consent_cbs["extra"] = None
        stale_banner_slot = None
        plan_status_label = None
        plan_col.clear()
        with plan_col:
            task = state["task"]
            if not isinstance(task, dict):
                return
            needs_extra = task_requires_extra_pages_consent(task)
            docs_list = task.get("documents") or []
            task_mode = normalize_research_mode(task.get("mode") or "local")
            strat_code = default_strategy_for_task(task, is_new=False)
            strat_label = (
                "先定位原文证据再汇总"
                if strat_code == "source_first"
                else "直接按目标提取"
            )
            mode_label = (
                RESEARCH_MODE_OPTIONS["local"]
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
                    if state.get("task_stale"):
                        status_chip(
                            "science",
                            "unconfirmed",
                            custom_label="范围已变更 · 待重建",
                        )
                    else:
                        status_chip("science", "source_located")

                stale_banner_slot = ui.column().classes("w-full gap-2")
                _render_stale_banner()

                if (
                    state.get("table_notices")
                    and state["include_si"]
                    and not state.get("task_stale")
                ):
                    with ui.element("div").classes(
                        "an-warn-banner w-full flex flex-col gap-1 text-xs"
                    ):
                        ui.label(
                            "部分关联表格 SI 因体量超出安全上限已跳过完整内容注入（可在任务后按需拆表或导出查看）："
                        ).classes("font-semibold")
                        for notice in state["table_notices"]:
                            fname = str(notice.get("filename") or "未知表格")
                            reason_txt = table_limit_label(notice)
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
                        plan_status_label = ui.label(
                            "待重建确认 · 当前计划已过期"
                            if state.get("task_stale")
                            else "已就绪 · 中文计划摘要"
                        ).classes("text-xs font-semibold text-[var(--an-primary)]")
                        ui.label(
                            f"策略：{strat_label} · 上下文 ±{state['context_pages']} 页"
                        ).classes("an-meta-pill")
                    ui.label(
                        f"研究目标：{task.get('objective') or state['goal'] or '未填写'}"
                    ).classes("text-[13px] font-medium leading-relaxed")
                    model_cfg = task.get("model") or {}
                    budget_cfg = task.get("budget") or {}
                    model_name = (
                        RESEARCH_MODE_OPTIONS["local"]
                        if task_mode == "local"
                        else str(model_cfg.get("name") or "未指定模型")
                    )
                    currency = str(model_cfg.get("currency") or "CNY")
                    max_cost_val = budget_cfg.get("max_cost")
                    cost_cap_text = (
                        "零费用（不调用远程模型）"
                        if task_mode == "local"
                        else (
                            f"{max_cost_val} {currency}"
                            if max_cost_val is not None
                            else "未设置"
                        )
                    )
                    max_calls_val = budget_cfg.get("max_calls")
                    tab_items_preview: list[str] = []
                    doc_items_preview: list[str] = []
                    for doc_item in docs_list:
                        if not isinstance(doc_item, dict):
                            continue
                        did = str(doc_item.get("id") or "文档")
                        pages_spec = doc_item.get("pages")
                        img_pages = doc_item.get("image_pages") or []
                        scope_parts = [f"页码 {pages_spec}" if pages_spec else "全部页"]
                        if img_pages:
                            scope_parts.append(f"原页图 {img_pages}")
                        doc_items_preview.append(f"{did}（{'，'.join(scope_parts)}）")
                        for ts in doc_item.get("tabular_sources") or []:
                            if not isinstance(ts, dict):
                                continue
                            fname = str(ts.get("attachment_filename") or "表格 SI")
                            sh_names = [
                                str(s.get("sheet"))
                                for s in (ts.get("sheets") or [])
                                if isinstance(s, dict) and s.get("sheet")
                            ]
                            sh_txt = (
                                f"［工作表：{', '.join(sh_names)}］" if sh_names else ""
                            )
                            tab_items_preview.append(f"{fname}{sh_txt}")

                    with ui.row().classes("w-full gap-3 flex-wrap text-xs an-muted"):
                        ui.label(
                            f"锁定材料：{len(docs_list)} 份来源（{'含关联 SI' if state['include_si'] else '仅论文正文'}）"
                        )
                        ui.label(f"执行方式：{mode_label}")
                        ui.label(f"模型：{model_name}")
                        ui.label(
                            f"费用上限：{cost_cap_text}"
                            + (
                                f" · 调用上限：{max_calls_val} 次"
                                if task_mode != "local" and max_calls_val is not None
                                else ""
                            )
                        )
                        if (kw_in.value or "").strip():
                            ui.label(f"聚焦关键词：{(kw_in.value or '').strip()}")
                    if doc_items_preview:
                        ui.label(
                            "拟发送文献与页码范围："
                            + "；".join(doc_items_preview[:6])
                            + (
                                f" 等共 {len(doc_items_preview)} 份"
                                if len(doc_items_preview) > 6
                                else ""
                            )
                        ).classes("text-[11px] an-muted break-all")
                    if state["include_si"] and tab_items_preview:
                        ui.label(
                            "拟纳入已绑定表格 SI："
                            + "；".join(tab_items_preview[:6])
                            + (
                                f" 等共 {len(tab_items_preview)} 份"
                                if len(tab_items_preview) > 6
                                else ""
                            )
                        ).classes("text-[11px] an-muted break-all")
                    elif not state["include_si"]:
                        ui.label(
                            "补充材料边界：当前未勾选 SI，已排除所有 PDF SI 与表格附件。"
                        ).classes("text-[11px] an-muted")

                if task_mode != "local" or needs_extra:
                    with ui.element("div").classes("an-consent-inset w-full"):
                        if task_mode != "local":
                            consent_cbs["content"] = ui.checkbox(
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
                            consent_cbs["extra"] = ui.checkbox(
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
                    try:
                        edited = json.loads(task_json.value or "{}")
                        rules = [
                            line.strip()
                            for line in (rules_in.value or "").splitlines()
                            if line.strip()
                        ]
                        current_basket = list(
                            dict.fromkeys(str(x) for x in app_ctx.basket.ids() if x)
                        )
                        updated_task = presenter.apply_plan_edits(
                            edited,
                            extraction_strategy=state["extraction_strategy"],
                            context_pages=int(state["context_pages"]),
                            query=kw_in.value or "",
                            rules=rules or None,
                            basket_ids=current_basket,
                            include_si=bool(state["include_si"]),
                            mode=state["mode"],
                        )
                    except Exception:
                        presenter.bump_scope_epoch(clear_notices=True)
                        state["table_notices"] = []
                        state["task_stale"] = True
                        _reset_consents()
                        _save_draft()
                        _render_stale_banner()
                        raise
                    state["suppress_change"] = True
                    try:
                        state["task"] = updated_task
                        state["task_stale"] = False
                        state["basket_ids"] = current_basket
                        state["goal"] = str(updated_task.get("objective") or "")
                        state["query"] = str(updated_task.get("query") or "")
                        state["rules_text"] = "\n".join(
                            str(r) for r in (updated_task.get("rules") or [])
                        )
                        goal_in.set_value(state["goal"])
                        kw_in.set_value(state["query"])
                        rules_in.set_value(state["rules_text"])
                    finally:
                        state["suppress_change"] = False
                    state["table_notices"] = (
                        list(presenter.last_table_notices)
                        if state["include_si"]
                        else []
                    )
                    _reset_consents()
                    _save_draft()
                    render_plan()
                    ui.notify("已更新并校验研究计划", type="positive")

                def execute_now():
                    task_to_run = state.get("task")
                    if not isinstance(task_to_run, dict) or state.get("task_stale"):
                        _reset_consents()
                        raise ValueError(
                            "研究范围或参数已变更，当前计划已过期，请先重建研究计划后再执行。"
                        )
                    confirmed = presenter.confirmed_scope
                    if not isinstance(confirmed, dict) or confirmed.get(
                        "scope_unconfirmed"
                    ):
                        _reset_consents()
                        raise ValueError(
                            "当前研究范围尚未确认，请先重建并核对研究计划后再执行。"
                        )
                    content_ok = bool(state["content_consent"])
                    extra_ok = bool(state["extra_pages_consent"])
                    run_mode = normalize_research_mode(task_to_run.get("mode"))
                    needs_extra_consent = task_requires_extra_pages_consent(task_to_run)
                    if run_mode != "local" and not content_ok:
                        _reset_consents()
                        raise ValueError(
                            "执行外部模型研究任务前，请明确勾选发送已选材料内容的外发授权。"
                        )
                    if needs_extra_consent and not extra_ok:
                        _reset_consents()
                        raise ValueError(
                            "当前预算允许额外补充页推理（max_supplement_rounds > 0），请勾选额外页授权。"
                        )
                    exec_grant = (
                        presenter.issue_execute_consent_grant(
                            task_to_run, scope_snapshot=confirmed
                        )
                        if run_mode != "local"
                        else None
                    )
                    extra_grant = (
                        presenter.issue_extra_pages_consent_grant(
                            task_to_run, scope_snapshot=confirmed
                        )
                        if run_mode != "local" and needs_extra_consent
                        else None
                    )
                    _reset_consents()
                    job = presenter.submit_execute(
                        task_to_run,
                        content_consent=content_ok,
                        extra_pages_consent=extra_ok,
                        consent_grant=exec_grant,
                        extra_pages_grant=extra_grant,
                        scope_snapshot=confirmed,
                        expected_scope_epoch=presenter.scope_epoch,
                        expected_scope_digest=confirmed.get("scope_digest"),
                        basket_ids=list(
                            dict.fromkeys(str(x) for x in app_ctx.basket.ids() if x)
                        ),
                        include_si=bool(state["include_si"]),
                        mode=state["mode"],
                    )
                    state["jobs"] = ctx.jobs.list()
                    render_live()
                    ui.notify(f"已提交研究执行任务：{job.get('id')}", type="positive")

                def _on_task_json_change(_e=None):
                    if state.get("suppress_change"):
                        return
                    presenter.bump_scope_epoch(clear_notices=True)
                    state["table_notices"] = []
                    state["task_stale"] = True
                    _reset_consents()
                    _save_draft()
                    _render_stale_banner()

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
                                on_change=_on_task_json_change,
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

    def _apply_loaded_plan(
        job_item: dict[str, Any], *, expected_epoch: int | None = None
    ):
        current_basket = list(dict.fromkeys(str(x) for x in app_ctx.basket.ids() if x))
        loaded_task_item = presenter.load_planned_task(
            job_item,
            basket_ids=current_basket,
            include_si=bool(state["include_si"]),
            expected_scope_epoch=expected_epoch,
        )
        state["suppress_change"] = True
        try:
            state["task"] = loaded_task_item
            state["task_stale"] = False
            state["basket_ids"] = current_basket
            state["table_notices"] = (
                list(presenter.last_table_notices) if state["include_si"] else []
            )
            state["mode"] = normalize_research_mode(loaded_task_item.get("mode"))
            state["extraction_strategy"] = default_strategy_for_task(
                loaded_task_item, is_new=False
            )
            state["context_pages"] = int(loaded_task_item.get("context_pages", 1))
            state["query"] = str(loaded_task_item.get("query") or "")
            state["rules_text"] = "\n".join(
                str(r) for r in (loaded_task_item.get("rules") or [])
            )
            state["goal"] = str(loaded_task_item.get("objective") or state["goal"])
            goal_in.set_value(state["goal"])
            mode_select.set_value(
                state["mode"] if state["mode"] in RESEARCH_MODE_OPTIONS else "local"
            )
            strategy_select.set_value(state["extraction_strategy"])
            context_pages_num.set_value(state["context_pages"])
            kw_in.set_value(state["query"])
            rules_in.set_value(state["rules_text"])
        finally:
            state["suppress_change"] = False
        _reset_consents()
        _save_draft()
        render_plan()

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
                    spec, notice = job_status_summary(j)
                    with ui.element("div").classes("an-list-row w-full flex-col gap-2"):
                        with ui.row().classes(
                            "w-full items-center justify-between gap-2"
                        ):
                            ui.label(
                                f"{j.get('label') or j.get('kind')} · {notice or j.get('stage') or ''}"
                            ).classes("font-semibold text-xs truncate grow")
                            job_status_chip(j, spec.dimension, spec.code)
                            if spec.code == "PREPARED":
                                ui.link(
                                    "查看原文材料",
                                    "/tasks?job=" + quote(str(j["id"]), safe=""),
                                )
                            if (
                                j.get("kind") == "research_plan"
                                and j.get("status") in TERMINAL
                                and isinstance(j.get("result"), dict)
                                and isinstance(j["result"].get("task"), dict)
                            ):
                                ui.button(
                                    "载入此计划",
                                    on_click=action_guard(
                                        lambda job_item=j: _apply_loaded_plan(job_item)
                                    ),
                                ).props("flat dense size=sm color=primary")
                        json_view(j, label="研究任务状态明细（专家）")

    def _on_basket_change():
        if getattr(scope_card, "is_deleted", False):
            return
        render_scope_bar()
        new_ids = list(dict.fromkeys(str(x) for x in app_ctx.basket.ids() if x))
        if new_ids != state["basket_ids"]:
            state["basket_ids"] = new_ids
            _on_scope_change()

    def _on_hub_snapshot(snap: dict[str, Any]):
        if getattr(live_col, "is_deleted", False):
            return
        jobs_list = list(snap.get("jobs") or [])
        state["jobs"] = jobs_list
        pending_id = state.get("pending_plan_job_id")
        if pending_id:
            match = next((j for j in jobs_list if j.get("id") == pending_id), None)
            if match and match.get("status") in TERMINAL:
                pending_epoch = state.get("pending_plan_scope_epoch")
                state["pending_plan_job_id"] = None
                state["pending_plan_scope_epoch"] = None
                if match.get("status") == "COMPLETED" and isinstance(
                    match.get("result"), dict
                ):
                    try:
                        _apply_loaded_plan(match, expected_epoch=pending_epoch)
                        ui.notify("远程规划已完成并载入当前研究计划", type="positive")
                    except ValueError as exc:
                        ui.notify(str(exc), type="warning")
        render_live()

    app_ctx.basket.subscribe(_on_basket_change)
    app_ctx.hub.subscribe_page("research", _on_hub_snapshot)
    render_plan()
    render_live()
