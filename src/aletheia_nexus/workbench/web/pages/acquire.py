"""Comfortable /acquire page: Paper intake, Standalone SI pool, Local import & Live progress."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from aletheia_nexus.workbench.defaults import browser_profile_choices
from aletheia_nexus.workbench.file_delivery import split_tags
from aletheia_nexus.workbench.standalone_supplements import StandaloneSupplementService
from aletheia_nexus.workbench.web.components.action_guard import action_guard, json_view
from aletheia_nexus.workbench.web.components.browser_diagnostic_card import (
    render_browser_diagnostic_cards,
)
from aletheia_nexus.workbench.web.components.folder_picker import choose_library_folder
from aletheia_nexus.workbench.web.components.interaction_console import (
    render_interaction_console,
)
from aletheia_nexus.workbench.web.components.normalization_dialog import (
    open_normalization_dialog,
)
from aletheia_nexus.workbench.web.components.placement_dialog import (
    open_placement_dialog,
)
from aletheia_nexus.workbench.web.components.recovery_dialog import open_recovery_dialog
from aletheia_nexus.workbench.web.components.si_inventory_panel import (
    render_si_inventory_panel,
)
from aletheia_nexus.workbench.web.components.stage_progress import render_stage_progress
from aletheia_nexus.workbench.web.components.status_chip import status_chip
from aletheia_nexus.workbench.web.presenters.acquire_presenter import AcquirePresenter
from aletheia_nexus.workbench.web.presenters.tasks_presenter import (
    allowed_job_controls,
    extract_job_inventories,
)

MAX_LIST_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_PDF_UPLOAD_BYTES = 200 * 1024 * 1024


def render_acquire_page(app_ctx, query_params=None) -> None:
    """Render /acquire with Paper, Standalone SI, Local Import modes and live 4-stage monitor."""
    from nicegui import ui

    ctx = app_ctx.lease
    presenter = AcquirePresenter(ctx)
    qp = query_params or {}
    init_mode = str(qp.get("mode") or "paper")
    if init_mode not in {"paper", "si", "import"}:
        init_mode = "paper"

    draft_env = app_ctx.drafts.load("acquire_input") or {"data": {}}
    draft_data = draft_env.get("data") or {}
    params = presenter.default_parameters()
    workflow = presenter.default_workflow()

    state: dict[str, Any] = {
        "mode": init_mode,
        "text": str(draft_data.get("text") or ""),
        "default_folder": str(draft_data.get("default_folder") or ""),
        "default_tags": str(draft_data.get("default_tags") or ""),
        "dirty": False,
        "preview": None,
        "rows": [],
        "request_map": {},
        "selected_ids": set(),
        "params": params,
        "workflow": workflow,
        "uploaded_pdfs": [],
        "jobs": list(app_ctx.hub.latest_snapshot().get("jobs") or ctx.jobs.list()),
    }

    with ui.column().classes("w-full gap-4"):
        # Canvas-native serif header + clean underlined mode switcher
        with ui.element("div").classes("an-page-header w-full"):
            with ui.column().classes("gap-0"):
                ui.label("01 · ACQUISITION & INTAKE").classes("an-section-kicker")
                with ui.row().classes("items-center gap-2.5"):
                    ui.label("获取与导入论文").classes("an-page-title")
                    ui.label("?").classes("an-help-dot").tooltip(
                        "支持 DOI / 乱序清单获取、独立 SI 池与本地 PDF 导入；遇到登录/验证码显式交还人工接管，后处理实时分阶段可见。"
                    )
            with ui.row().classes("gap-2"):
                preset_names = list(ctx.settings.presets("acquisition").keys())
                if preset_names:
                    ui.select(
                        preset_names,
                        label="加载获取预设（不携带付费授权）",
                        on_change=action_guard(
                            lambda e: (
                                _apply_preset(e.value),
                                ui.notify(f"已加载预设：{e.value}（已重置翻译授权）", type="info"),
                            )
                            if e.value
                            else None
                        ),
                    ).props("outlined dense").classes("w-56")

        with ui.tabs(value=state["mode"]).classes("w-full border-b border-[var(--an-border-hairline)]").props("dense no-caps inline-label active-color=primary indicator-color=primary align=left") as mode_tabs:
            tab_paper = ui.tab("paper", label="论文获取", icon="cloud_download")
            tab_si = ui.tab("si", label="独立 SI 获取池", icon="attachment")
            tab_import = ui.tab("import", label="本地 PDF 导入", icon="upload_file")

        # Main tab panels + Live Progress section below
        with ui.tab_panels(mode_tabs, value=tab_paper if init_mode == "paper" else tab_si if init_mode == "si" else tab_import).classes("w-full bg-transparent p-0"):
            # ==================== TAB 1: PAPER ACQUISITION ====================
            with ui.tab_panel(tab_paper).classes("p-0 flex flex-col gap-4"):
                with ui.element("div").classes("an-reading-sheet w-full flex flex-col"):
                    with ui.element("div").classes("an-protocol-step flex flex-col gap-3"):
                        with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                            with ui.row().classes("items-center gap-2"):
                                ui.label("STEP 01").classes("an-section-kicker")
                                ui.label("输入 DOI、标题清单或乱序文本").classes("an-serif font-semibold text-base")
                            with ui.row().classes("gap-2 items-center"):
                                ui.upload(
                                    label="上传 TXT / CSV / JSON",
                                    auto_upload=True,
                                    max_file_size=MAX_LIST_UPLOAD_BYTES,
                                    on_upload=action_guard(lambda e: _on_list_upload(e)),
                                ).props("accept='.txt,.csv,.json' flat bordered no-thumbnails hide-upload-btn").classes(
                                    "an-upload-compact"
                                )
                                ui.button(
                                    "AI 智能整理清单",
                                    icon="auto_fix_high",
                                    on_click=action_guard(
                                        lambda: open_normalization_dialog(
                                            app_ctx,
                                            text_box.value or "",
                                            lambda adopted: (
                                                text_box.set_value(adopted),
                                                state.update(text=adopted, dirty=False),
                                                run_preview(),
                                            ),
                                        )
                                    ),
                                ).props("outline dense color=primary")

                        text_box = (
                            ui.textarea(
                                placeholder="每行输入 DOI（如 10.1038/s41467-019-08805-x）或论文题名；Ctrl+Enter 立即预览",
                                value=state["text"],
                            )
                            .props("outlined rows=4")
                            .classes("w-full")
                        )

                        def on_text_edit(e):
                            state["text"] = e.value or ""
                            state["dirty"] = True
                            app_ctx.drafts.save(
                                "acquire_input",
                                {
                                    "text": state["text"],
                                    "default_folder": state["default_folder"],
                                    "default_tags": state["default_tags"],
                                },
                            )

                        text_box.on_value_change(on_text_edit)
                        text_box.on("keydown.ctrl.enter", action_guard(lambda: run_preview()))

                        with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                            folder_input = ui.input(
                                "批次默认分类（留空为根目录）",
                                value=state["default_folder"],
                            ).props("outlined dense").classes("w-64")
                            ui.button(
                                "选目录",
                                icon="folder_open",
                                on_click=lambda: choose_library_folder(
                                    ctx.library,
                                    lambda rel: (
                                        folder_input.set_value(rel),
                                        state.update(default_folder=rel),
                                        refresh_decorated_rows(),
                                    ),
                                    initial=folder_input.value or "",
                                ),
                            ).props("outline dense")
                            tags_input = ui.input(
                                "批次默认标签（逗号分隔）",
                                value=state["default_tags"],
                            ).props("outlined dense").classes("w-64")
                            folder_input.on_value_change(
                                lambda e: (
                                    state.update(default_folder=e.value or ""),
                                    refresh_decorated_rows(),
                                )
                            )
                            tags_input.on_value_change(
                                lambda e: state.update(default_tags=e.value or "")
                            )
                            ui.element("div").classes("grow")
                            ui.button(
                                "解析预览",
                                icon="preview",
                                on_click=action_guard(lambda: run_preview()),
                            ).props("outline").classes("an-btn-soft-primary")

                    preview_card = ui.column().classes("w-full gap-3 px-6 empty:hidden")

                    # Parameter & postprocess panel
                    with ui.element("div").classes("an-protocol-step flex flex-col gap-3"):
                        with ui.row().classes("items-center gap-2"):
                            ui.label("STEP 02").classes("an-section-kicker")
                            ui.label("获取路线、浏览器接管与入库后处理").classes("an-serif font-semibold text-base")
                    with ui.row().classes("w-full gap-3 flex-wrap items-center"):
                        ui.checkbox(
                            "仅公开路线（不启浏览器）",
                            value=bool(state["params"].get("public_only", False)),
                            on_change=lambda e: state["params"].__setitem__("public_only", bool(e.value)),
                        ).props("dense")
                        ui.checkbox(
                            "允许 AN 浏览器",
                            value=bool(state["params"].get("browser_enabled", True)),
                            on_change=lambda e: state["params"].__setitem__("browser_enabled", bool(e.value)),
                        ).props("dense")
                        profiles = {
                            p["name"]: p["label"]
                            for p in browser_profile_choices()
                            if isinstance(p, dict) and "name" in p
                        }
                        if profiles:
                            first_prof = next(iter(profiles))
                            ui.select(
                                profiles,
                                value=state["params"].get("browser_profile") or first_prof,
                                label="浏览器会话",
                                on_change=lambda e: state["params"].__setitem__("browser_profile", e.value),
                            ).props("outlined dense").classes("w-52")
                        ui.checkbox(
                            "同步获取 SI",
                            value=bool(state["params"].get("include_si", True)),
                            on_change=lambda e: state["params"].__setitem__("include_si", bool(e.value)),
                        ).props("dense")
                        ui.number(
                            "每篇最多 SI",
                            value=int(state["params"].get("max_si_files", 20)),
                            min=0,
                            max=100,
                            on_change=lambda e: state["params"].__setitem__("max_si_files", int(e.value or 20)),
                        ).props("outlined dense").classes("w-32")
                        ui.number(
                            "单 SI 上限 (MiB)",
                            value=int(int(state["params"].get("si_max_bytes", 100 * 1024 * 1024)) / (1024 * 1024)),
                            min=1,
                            max=2048,
                            on_change=lambda e: state["params"].__setitem__("si_max_bytes", int(e.value or 100) * 1024 * 1024),
                        ).props("outlined dense").classes("w-36")
                        ui.number(
                            "人工等待秒数（0=持续等待）",
                            value=int(state["params"].get("interaction_timeout", 0)),
                            min=0,
                            max=3600,
                            on_change=lambda e: state["params"].__setitem__("interaction_timeout", int(e.value or 0)),
                        ).props("outlined dense").classes("w-48")
                        ui.checkbox(
                            "自动检测人工验证完成",
                            value=bool(state["params"].get("auto_resume_interaction", True)),
                            on_change=lambda e: state["params"].__setitem__("auto_resume_interaction", bool(e.value)),
                        ).props("dense")

                    with ui.row().classes("w-full gap-3 flex-wrap items-center pt-2 border-t border-[var(--an-border-subtle)]"):
                        ui.checkbox(
                            "入库后自动本地解析（零模型费用）",
                            value=bool(state["workflow"].get("auto_parse", True)),
                            on_change=lambda e: state["workflow"].__setitem__("auto_parse", bool(e.value)),
                        ).props("dense")
                        ui.select(
                            {
                                "{title_original}": "保留原题命名",
                                "{title_zh}": "按中文译名命名（缺译名回退原题）",
                                "{year}-{title_zh}": "年份-中文译名",
                                "{first_author}-{year}-{title_zh}": "第一作者-年份-中文译名",
                            },
                            value=str(state["workflow"].get("template") or "{title_original}"),
                            label="入库自动命名模板",
                            on_change=lambda e: state["workflow"].__setitem__("template", e.value),
                        ).props("outlined dense").classes("w-60")
                        trans_cfg = state["workflow"].setdefault("title_translation", {})
                        trans_opts = trans_cfg.setdefault("options", {})
                        ui.checkbox(
                            "英文原题自动补中文译名（跳过人工保护项）",
                            value=bool(trans_cfg.get("enabled", False)),
                            on_change=lambda e: trans_cfg.__setitem__("enabled", bool(e.value)),
                        ).props("dense")
                        ui.checkbox(
                            "明确授权自动翻译产生外部模型费用",
                            value=bool(trans_cfg.get("consent", False)),
                            on_change=lambda e: trans_cfg.__setitem__("consent", bool(e.value)),
                        ).props("dense")
                        ui.number(
                            "翻译上限 (CNY)",
                            value=float(trans_opts.get("max_cost", 0.50) or 0.50),
                            min=0.01,
                            max=50.0,
                            step=0.1,
                            on_change=lambda e: trans_opts.__setitem__("max_cost", float(e.value or 0.5)),
                        ).props("outlined dense").classes("w-36")

                    with ui.row().classes("w-full justify-end gap-2 pt-2"):
                        ui.button(
                            "启动获取任务",
                            icon="play_circle",
                            on_click=action_guard(lambda: _confirm_and_submit()),
                        ).props("color=primary")

            # ==================== TAB 2: STANDALONE SI ====================
            with ui.tab_panel(tab_si).classes("p-0 flex flex-col gap-4"):
                with ui.element("div").classes("an-reading-sheet w-full p-6 flex flex-col gap-3"):
                    ui.label("独立获取 SI（无需先下载正文）").classes("an-serif font-semibold text-base")
                    ui.label(
                        "独立 SI 池按 DOI_ONLY 保存（不伪造正文 VERIFIED）；单文件上限默认 100 MiB，超限记为 SKIPPED_TOO_LARGE；默认排除审稿材料。"
                    ).classes("an-info-banner w-full text-xs")
                    si_doi_box = ui.textarea(
                        "输入论文 DOI（每行一条）",
                        placeholder="10.1038/s41467-019-08805-x",
                    ).props("outlined dense rows=3").classes("w-full")
                    with ui.row().classes("w-full gap-3 flex-wrap items-center"):
                        si_max_files = ui.number("每篇上限 (1-100)", value=20, min=1, max=100).props("outlined dense").classes("w-36")
                        si_max_mib = ui.number("单文件上限 (MiB)", value=100, min=1, max=2048).props("outlined dense").classes("w-40")
                        si_timeout = ui.number("等待验证秒数 (0=持续)", value=0, min=0, max=3600).props("outlined dense").classes("w-44")
                        si_peer = ui.checkbox("同时获取审稿材料", value=False).props("dense")
                        si_auto_resume = ui.checkbox("自动检测人工验证", value=True).props("dense")
                    with ui.row().classes("w-full justify-end"):
                        ui.button(
                            "启动独立 SI 获取",
                            icon="attachment",
                            on_click=action_guard(
                                lambda: (
                                    presenter.submit_standalone_si(
                                        si_doi_box.value or "",
                                        max_files=int(si_max_files.value or 20),
                                        max_size_mib=int(si_max_mib.value or 100),
                                        include_peer_review=bool(si_peer.value),
                                        interaction_timeout=int(si_timeout.value or 0),
                                        auto_resume_interaction=bool(si_auto_resume.value),
                                    ),
                                    ui.notify("已启动独立 SI 获取任务", type="positive"),
                                    refresh_si_pool(),
                                )
                            ),
                        ).props("color=primary")

                si_pool_col = ui.column().classes("w-full gap-2")

            # ==================== TAB 3: LOCAL PDF IMPORT ====================
            with ui.tab_panel(tab_import).classes("p-0 flex flex-col gap-4"):
                with ui.element("div").classes("an-reading-sheet w-full p-6 flex flex-col gap-3"):
                    ui.label("批量导入本地 PDF 文献").classes("an-serif font-semibold text-base")
                    ui.label(
                        "支持单篇与多篇本地 PDF 上传（单份上限 200 MiB），自动校验 PDF 文件结构并登记为本地声明身份（local_declared），零外部模型调用。"
                    ).classes("an-info-banner w-full text-xs")
                    with ui.row().classes("w-full gap-3 flex-wrap items-center"):
                        imp_folder = ui.input("导入目标分类（留空为根目录）").props("outlined dense").classes("w-64")
                        ui.button(
                            "选目录",
                            icon="folder_open",
                            on_click=lambda: choose_library_folder(
                                ctx.library,
                                lambda rel: imp_folder.set_value(rel),
                                initial=imp_folder.value or "",
                            ),
                        ).props("outline dense")
                        imp_tags = ui.input("初始标签（逗号分隔）").props("outlined dense").classes("w-64")

                    upload_list_label = ui.label("尚未添加待导入 PDF 文件。").classes("an-muted text-xs")

                    def on_pdf_upload(e):
                        staging = Path(ctx.workspace) / "uploads" / uuid.uuid4().hex
                        staging.mkdir(parents=True, exist_ok=True)
                        name = Path(e.name).name or "document.pdf"
                        dest = staging / name
                        e.content.seek(0)
                        dest.write_bytes(e.content.read())
                        state["uploaded_pdfs"].append(str(dest))
                        upload_list_label.set_text(
                            f"已暂存 {len(state['uploaded_pdfs'])} 份 PDF："
                            + "、".join(Path(p).name for p in state["uploaded_pdfs"][-5:])
                        )

                    ui.upload(
                        label="选择或拖拽本地 PDF（支持多选）",
                        multiple=True,
                        auto_upload=True,
                        max_file_size=MAX_PDF_UPLOAD_BYTES,
                        on_upload=action_guard(on_pdf_upload),
                    ).props("accept='.pdf'").classes("w-full")

                    with ui.row().classes("w-full justify-end gap-2"):
                        ui.button(
                            "清空列表",
                            on_click=lambda: (
                                state["uploaded_pdfs"].clear(),
                                upload_list_label.set_text("尚未添加待导入 PDF 文件。"),
                            ),
                        ).props("flat")
                        ui.button(
                            "开始导入文库",
                            icon="upload",
                            on_click=action_guard(
                                lambda: (
                                    presenter.submit_local_import(
                                        list(state["uploaded_pdfs"]),
                                        folder=imp_folder.value or "",
                                        tags=imp_tags.value or "",
                                    ),
                                    state["uploaded_pdfs"].clear(),
                                    upload_list_label.set_text("已提交导入任务，请在下方查看进度。"),
                                    ui.notify("已提交本地 PDF 导入任务", type="positive"),
                                )
                            ),
                        ).props("color=primary")

        # ==================== LIVE ACQUISITION PROGRESS & CONSOLE ====================
        live_panel = ui.column().classes("w-full gap-3")

    # ---------------- HELPER CALLBACKS ----------------
    def _apply_preset(preset_name: str):
        recipe = presenter.load_preset_for_ui(preset_name)
        state["params"].update(recipe["parameters"])
        state["workflow"].update(recipe["workflow"])

    async def _on_list_upload(e):
        raw_bytes = e.content.read()
        content = raw_bytes.decode("utf-8-sig")
        fmt = Path(e.name).suffix.lower().lstrip(".") or None
        text_box.set_value(content)
        state["text"] = content
        state["dirty"] = False
        app_ctx.drafts.save(
            "acquire_input",
            {
                "text": content,
                "default_folder": state["default_folder"],
                "default_tags": state["default_tags"],
            },
        )
        run_preview(fmt=fmt)

    def refresh_decorated_rows():
        if not state["rows"]:
            return
        state["rows"] = presenter.apply_placement(
            state["rows"],
            [],
            folder_action="keep",
            tag_action="keep",
            default_folder=state["default_folder"],
            default_tags=split_tags(state["default_tags"]),
        )
        render_preview_table()

    def run_preview(fmt: str | None = None):
        res = presenter.build_preview(
            text_box.value or "",
            fmt=fmt,
            default_folder=state["default_folder"],
        )
        state["preview"] = res
        state["rows"] = res["rows"]
        state["request_map"] = res["request_map"]
        state["selected_ids"] = {r["id"] for r in res["rows"] if r.get("enabled")}
        state["dirty"] = False
        render_preview_table()

    def _open_title_disambiguation(row: dict[str, Any]):
        probe = presenter.resolve_title_candidates(row)
        r_res = probe["result"]
        row_id = probe["row_id"]
        snapshot = probe["snapshot"]
        if r_res.get("status") in {"RESOLVED", "CNKI_TITLE"}:
            req = r_res["request"]
            for target in state["rows"]:
                if target["id"] == row_id:
                    target["doi"] = req.get("doi") or ""
                    target["resolve_status"] = r_res["status"]
                    target["needs_title_resolution"] = False
                    state["request_map"][row_id] = {**state["request_map"][row_id], **req}
            render_preview_table()
            ui.notify(f"已确认唯一候选：{r_res['status']}", type="positive")
            return

        cands = r_res.get("candidates") or []
        with ui.dialog() as dlg, ui.card().classes("an-card w-[760px] max-w-[96vw] p-5 gap-3"):
            ui.label("缺失 DOI 标题候选人工消歧").classes("text-lg font-bold")
            ui.label(
                f"系统不会自动猜选第一条或补造 DOI；请核对以下 {len(cands)} 条候选及依据后点击“确认是此论文”。"
            ).classes("an-warn-banner w-full text-xs")
            if not cands:
                ui.label("未找到匹配候选，请补充作者/年份/DOI 后重新预览。").classes("an-muted text-sm")
            for cand in cands:
                with ui.card().classes("an-card w-full p-3 gap-1"):
                    with ui.row().classes("w-full items-center justify-between gap-2"):
                        ui.label(cand.get("title") or "未命名候选").classes("font-semibold text-sm grow")
                        ui.button(
                            "确认是此论文",
                            icon="check",
                            on_click=action_guard(lambda c=cand: _pick_candidate(c)),
                        ).props("color=primary dense")
                    ui.label(
                        f"DOI: {cand.get('doi') or '无'} · 年份: {cand.get('year') or '—'} · 期刊: {cand.get('journal') or '—'}"
                    ).classes("an-muted text-xs")
                    if cand.get("evidence") or cand.get("conflicts"):
                        json_view(
                            {"匹配依据": cand.get("evidence"), "冲突说明": cand.get("conflicts")},
                            label="匹配和冲突依据",
                        )

            def _pick_candidate(cand):
                cur_row = next((r for r in state["rows"] if r["id"] == row_id), None)
                if not cur_row or (str(cur_row.get("doi") or ""), str(cur_row.get("title") or "")) != snapshot:
                    raise ValueError("该行题名或 DOI 在查找期间已被修改，请重新检索确认。")
                cur_row["doi"] = cand.get("doi") or ""
                cur_row["title"] = cand.get("title") or cur_row["title"]
                cur_row["resolve_status"] = "RESOLVED" if cur_row["doi"] else "CNKI_TITLE"
                cur_row["needs_title_resolution"] = False
                state["request_map"][row_id] = {
                    **state["request_map"][row_id],
                    "doi": cur_row["doi"],
                    "title": cur_row["title"],
                }
                dlg.close()
                render_preview_table()
                ui.notify("已应用人工选定的文献身份", type="positive")

            ui.button("关闭", on_click=dlg.close).props("flat")
        dlg.open()

    def render_preview_table():
        preview_card.clear()
        with preview_card:
            res = state["preview"]
            if res is None:
                return
            with ui.card().classes("an-card w-full p-4 gap-3"):
                with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                    ui.label(
                        f"输入解析预览 · 共 {len(state['rows'])} 行"
                        + ("（输入已改，请重新预览）" if state["dirty"] else "")
                    ).classes("font-bold text-sm")
                    with ui.row().classes("gap-2"):
                        ui.button(
                            "批量设置选中行分类/标签",
                            icon="drive_file_move",
                            on_click=action_guard(
                                lambda: open_placement_dialog(
                                    ctx.library,
                                    [r for r in state["rows"] if r["id"] in state["selected_ids"]],
                                    lambda payload: (
                                        state.update(
                                            rows=presenter.apply_placement(
                                                state["rows"],
                                                payload["selected_ids"],
                                                folder_action=payload["folder_action"],
                                                folder=payload["folder"],
                                                tag_action=payload["tag_action"],
                                                tags=payload["tags"],
                                                default_folder=state["default_folder"],
                                                default_tags=split_tags(state["default_tags"]),
                                            )
                                        ),
                                        render_preview_table(),
                                    ),
                                )
                            ),
                        ).props("outline dense")

                for err in res.get("errors") or []:
                    ui.label(f"第 {err.get('line')} 行解析失败：{err.get('message')}").classes(
                        "an-warn-banner w-full text-xs"
                    )
                for c in res.get("conflicts") or []:
                    ui.label(c.get("message") or "").classes("an-warn-banner w-full text-xs")

                for r in state["rows"]:
                    with ui.row().classes(
                        "w-full items-center justify-between gap-2 py-2 px-2 border-b border-[var(--an-border-subtle)] text-xs"
                    ):
                        ui.checkbox(
                            "",
                            value=bool(r.get("enabled")),
                            on_change=lambda e, row=r: (
                                row.__setitem__("enabled", bool(e.value)),
                                state["selected_ids"].add(row["id"])
                                if e.value
                                else state["selected_ids"].discard(row["id"]),
                            ),
                        ).props("dense")
                        with ui.column().classes("gap-0 min-w-0 flex-1"):
                            ui.label(r["display_title"]).classes("font-semibold truncate w-full")
                            raw_tags = r.get("tags")
                            tags_disp = (
                                raw_tags
                                if isinstance(raw_tags, str)
                                else ", ".join(raw_tags or [])
                            )
                            meta = (
                                f"DOI: {r.get('doi') or '未填'} · "
                                f"分类: {r.get('effective_folder') or '文库根目录'}（{r.get('folder_status')}） · "
                                f"标签: {tags_disp or '沿用/无'}"
                            )
                            ui.label(meta).classes("an-muted text-[11px] truncate w-full")
                        with ui.row().classes("gap-1 shrink-0 items-center"):
                            if r.get("needs_title_resolution"):
                                ui.button(
                                    "检索消歧",
                                    icon="search",
                                    on_click=action_guard(
                                        lambda target=r: _open_title_disambiguation(target)
                                    ),
                                ).props("outline dense size=sm color=warning")
                            else:
                                status_chip("source", "RESOLVED" if r.get("doi") else "CNKI_TITLE")
                            ui.button(
                                icon="edit",
                                on_click=action_guard(
                                    lambda target=r: open_placement_dialog(
                                        ctx.library,
                                        [target],
                                        lambda payload: (
                                            state.update(
                                                rows=presenter.apply_placement(
                                                    state["rows"],
                                                    payload["selected_ids"],
                                                    folder_action=payload["folder_action"],
                                                    folder=payload["folder"],
                                                    tag_action=payload["tag_action"],
                                                    tags=payload["tags"],
                                                    default_folder=state["default_folder"],
                                                    default_tags=split_tags(state["default_tags"]),
                                                )
                                            ),
                                            render_preview_table(),
                                        ),
                                    )
                                ),
                            ).props("flat round dense size=sm")

    def _confirm_and_submit():
        if not state["rows"]:
            run_preview()
        job = presenter.submit_paper_acquisition(
            state["rows"],
            state["request_map"],
            default_folder=state["default_folder"],
            default_tags=state["default_tags"],
            parameters=state["params"],
            workflow=state["workflow"],
            preview_dirty=state["dirty"],
        )
        ui.notify(f"已启动获取任务：{job.get('label', job.get('id'))}", type="positive")
        state["jobs"] = ctx.jobs.list()
        render_live_panel()

    def refresh_si_pool():
        if getattr(si_pool_col, "is_deleted", False):
            return
        pool = presenter.standalone_si_pool()
        si_pool_col.clear()
        with si_pool_col:
            with ui.card().classes("an-card w-full p-4 gap-2"):
                with ui.row().classes("w-full items-center justify-between"):
                    ui.label(
                        f"已入池独立 SI：共 {pool['total']} 条（未关联正文 {pool['pending_count']} 条）"
                    ).classes("font-bold text-sm")
                    status_chip("supplement", "DOI_ONLY")
                if not pool["entries"]:
                    ui.label("独立 SI 池暂无条目。").classes("an-muted text-xs")
                for entry in pool["entries"]:
                    assoc = str(entry.get("association_status") or "DOI_ONLY")
                    with ui.row().classes(
                        "w-full items-center justify-between gap-2 py-1.5 border-b border-[var(--an-border-subtle)] text-xs"
                    ):
                        with ui.column().classes("gap-0 min-w-0 flex-1"):
                            ui.label(
                                f"{entry.get('doi') or '—'} · {entry.get('file_name') or entry.get('id')}"
                            ).classes("font-semibold truncate")
                        with ui.row().classes("gap-1.5 items-center shrink-0"):
                            status_chip("supplement", assoc)
                            if assoc != "MAIN_LINKED" and entry.get("doi"):
                                ui.button(
                                    "关联到同 DOI 正文",
                                    icon="link",
                                    on_click=action_guard(
                                        lambda e=entry: _bind_standalone_entry(e)
                                    ),
                                ).props("outline dense size=sm color=primary")

    def _bind_standalone_entry(entry: dict[str, Any]):
        doi = str(entry.get("doi") or "").strip().casefold()
        match = next(
            (r for r in ctx.library.scan()["items"] if str(r.get("doi") or "").strip().casefold() == doi),
            None,
        )
        if match is None:
            raise ValueError(f"当前文库尚未找到 DOI 为 {entry.get('doi')} 的已入库正文。")
        StandaloneSupplementService(ctx.library).bind(match["pdf_path"], [entry["id"]])
        ui.notify("已校验父文身份并将 SI 归入共享 SI/ 目录", type="positive")
        refresh_si_pool()

    def render_live_panel():
        if getattr(live_panel, "is_deleted", False):
            return
        relevant = presenter.active_or_recent_acquisition_jobs(state["jobs"])
        live_panel.clear()
        with live_panel:
            if not relevant:
                return
            ui.label("实时获取 / 后处理进度与续取控制台").classes("text-base font-bold")
            for job in relevant:
                jid = str(job.get("id") or "")
                controls = allowed_job_controls(job)
                with ui.card().classes("an-card w-full p-4 gap-3"):
                    with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                        with ui.row().classes("items-center gap-2"):
                            ui.label(job.get("label") or job.get("kind") or jid).classes(
                                "font-bold text-sm"
                            )
                            ui.label(job.get("stage") or "").classes("an-muted text-xs")
                        with ui.row().classes("items-center gap-2"):
                            status_chip(
                                "human"
                                if job.get("status") == "INTERACTION_REQUIRED"
                                else "acquisition",
                                job.get("status"),
                            )
                            if controls["pause"]:
                                ui.button(
                                    "暂停",
                                    icon="pause",
                                    on_click=action_guard(
                                        lambda id_=jid: (
                                            ctx.jobs.control(id_, "pause"),
                                            state.update(jobs=ctx.jobs.list()),
                                            render_live_panel(),
                                        )
                                    ),
                                ).props("outline dense size=sm")
                            if controls["resume"]:
                                ui.button(
                                    "恢复",
                                    icon="play_arrow",
                                    on_click=action_guard(
                                        lambda id_=jid: (
                                            ctx.jobs.control(id_, "resume"),
                                            state.update(jobs=ctx.jobs.list()),
                                            render_live_panel(),
                                        )
                                    ),
                                ).props("color=primary dense size=sm")
                            if controls["cancel"]:
                                ui.button(
                                    "取消",
                                    icon="cancel",
                                    on_click=action_guard(
                                        lambda id_=jid: (
                                            ctx.jobs.control(id_, "cancel"),
                                            state.update(jobs=ctx.jobs.list()),
                                            render_live_panel(),
                                        )
                                    ),
                                ).props("flat dense size=sm color=negative")
                            if controls["retry_acq"]:
                                ui.button(
                                    "部分失败重试 / 补 SI",
                                    icon="replay",
                                    on_click=action_guard(
                                        lambda id_=jid: open_recovery_dialog(
                                            presenter,
                                            id_,
                                            parameters=state["params"],
                                            workflow=state["workflow"],
                                            on_submitted=lambda _: (
                                                state.update(jobs=ctx.jobs.list()),
                                                render_live_panel(),
                                            ),
                                        )
                                    ),
                                ).props("outline dense size=sm color=primary")

                    render_stage_progress(job)
                    render_interaction_console(
                        ctx,
                        job,
                        on_control=lambda _: (
                            state.update(jobs=ctx.jobs.list()),
                            render_live_panel(),
                        ),
                    )
                    render_browser_diagnostic_cards(
                        job,
                        on_retry_open=action_guard(
                            lambda id_=jid: open_recovery_dialog(
                                presenter,
                                id_,
                                parameters=state["params"],
                                workflow=state["workflow"],
                            )
                        ),
                    )
                    for inv in extract_job_inventories(job):
                        render_si_inventory_panel(inv)

    app_ctx.hub.subscribe_page(
        "acquire",
        lambda snap: (
            state.update(jobs=list(snap.get("jobs") or [])),
            render_live_panel(),
        ),
    )

    if state["text"].strip():
        run_preview()
    refresh_si_pool()
    render_live_panel()

    retry_id = str(qp.get("retry") or "").strip()
    if retry_id:
        ui.timer(
            0.05,
            action_guard(
                lambda: open_recovery_dialog(
                    presenter,
                    retry_id,
                    parameters=state["params"],
                    workflow=state["workflow"],
                    on_submitted=lambda _: (
                        state.update(jobs=ctx.jobs.list()),
                        render_live_panel(),
                    ),
                )
            ),
            once=True,
        )
