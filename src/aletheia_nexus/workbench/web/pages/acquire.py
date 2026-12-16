"""Comfortable /acquire page: Paper intake, Standalone SI pool, Local import & Live progress."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aletheia_nexus.core.consent import revoke_consent_grant
from aletheia_nexus.workbench.defaults import (
    browser_access_allowed,
    browser_profile_choices,
)
from aletheia_nexus.workbench.defaults import (
    resolve_browser_profile_selector as _defaults_resolve_browser_profile_selector,
)
from aletheia_nexus.workbench.file_delivery import split_tags
from aletheia_nexus.workbench.standalone_supplements import StandaloneSupplementService
from aletheia_nexus.workbench.web.components.action_guard import (
    action_guard,
    json_view,
    read_upload_event,
    stage_upload_bytes,
)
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
from aletheia_nexus.workbench.web.components.recovery_dialog import (
    open_recovery_dialog,
    open_refresh_dialog,
)
from aletheia_nexus.workbench.web.components.si_inventory_panel import (
    render_si_inventory_panel,
)
from aletheia_nexus.workbench.web.components.stage_progress import render_stage_progress
from aletheia_nexus.workbench.web.components.status_chip import status_chip
from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
    AcquirePresenter,
    cleanup_staged_uploads,
)
from aletheia_nexus.workbench.web.presenters.tasks_presenter import (
    TasksPresenter,
)

MAX_LIST_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_PDF_UPLOAD_BYTES = 200 * 1024 * 1024


_DEFAULT_BROWSER_PROFILE_CHOICES = browser_profile_choices


def resolve_browser_profile_selector(
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build browser profile options, explicit policy status, and notices without silent fallback."""
    custom_picker = (
        None
        if browser_profile_choices is _DEFAULT_BROWSER_PROFILE_CHOICES
        else browser_profile_choices
    )
    return _defaults_resolve_browser_profile_selector(params, choices_fn=custom_picker)


def _set_browser_profile(params: dict[str, Any], value: str | None) -> None:
    if not value:
        return
    browser = params.get("browser")
    if not isinstance(browser, dict):
        browser = {}
        params["browser"] = browser
    browser["profile_name"] = str(value)


def _set_browser_executable(params: dict[str, Any], value: str | None) -> None:
    browser = params.get("browser")
    if not isinstance(browser, dict):
        browser = {}
        params["browser"] = browser
    cleaned = str(value or "").strip()
    browser["executable_path"] = cleaned or None


def render_acquire_page(app_ctx, query_params=None) -> None:
    """Render /acquire with Paper, Standalone SI, Local Import modes and live 4-stage monitor."""
    from nicegui import ui

    ctx = app_ctx.lease
    presenter = AcquirePresenter(ctx)
    qp = query_params or {}
    retry_id = str(qp.get("retry") or "").strip()
    raw_mode = str(qp.get("mode") or "").strip()
    if raw_mode in {"paper", "si", "import"}:
        init_mode = raw_mode
    elif retry_id:
        retry_target = presenter._lookup_job(retry_id)
        init_mode = (
            "si"
            if isinstance(retry_target, dict)
            and retry_target.get("kind") == "si_acquisition"
            else "paper"
        )
    else:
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
        "refresh": False,
        "uploaded_pdfs": [],
        "jobs": list(app_ctx.hub.latest_snapshot().get("jobs") or ctx.jobs.list()),
        "trans_consent_grant": None,
        "submitting": False,
        "_applying_preset": False,
        "_syncing_browser_ui": False,
    }
    trans_cfg = state["workflow"].setdefault("title_translation", {})
    trans_cfg["consent"] = False
    trans_cfg.pop("consent_grant", None)
    trans_opts = trans_cfg.setdefault("options", {})
    trans_consent_cb = None
    profile_select = None
    si_profile_select = None
    si_timeout = None
    si_auto_resume = None
    profile_notice_col = None
    si_profile_notice_col = None

    def _reset_translation_consent() -> Any:
        old_grant = state.pop("trans_consent_grant", None)
        if old_grant:
            revoke_consent_grant(old_grant)
        trans_cfg["consent"] = False
        trans_cfg.pop("consent_grant", None)
        if trans_consent_cb is not None and trans_consent_cb.value:
            trans_consent_cb.set_value(False)

    def _render_browser_policy_notices(
        container, info: dict[str, Any], *, public_only: bool, scope_label: str
    ) -> None:
        if container is None:
            return
        container.clear()
        browser_allowed = bool(info.get("browser_allowed"))
        valid = bool(info.get("valid", True))
        saved_profile = info.get("saved_profile")
        warnings = [str(w) for w in (info.get("warnings") or []) if w]
        with container:
            if not browser_allowed:
                if public_only:
                    policy_notice = (
                        f"当前策略为「仅使用公开来源」：受控浏览器已禁用，"
                        f"本次{scope_label}仅使用公开 OA 与公开渠道，不会启动任何浏览器会话。"
                    )
                else:
                    policy_notice = (
                        f"当前策略未开启「允许使用 AN 受控浏览器」："
                        f"本次{scope_label}仅使用公开 OA 与公开渠道，不会启动任何浏览器会话。"
                    )
                ui.label(policy_notice).classes("an-info-banner w-full text-xs")
                if isinstance(saved_profile, str) and saved_profile.strip():
                    ui.label(
                        f"已保存的默认会话名称「{saved_profile.strip()}」仅作配置保留，当前策略下不会启用。"
                    ).classes("an-field-hint w-full")
            else:
                if valid:
                    ui.label(
                        str(
                            info.get("message")
                            or "复用该会话中保存的机构登录状态，减少重复登录操作。"
                        )
                    ).classes("an-field-hint w-full")
                else:
                    ui.label(
                        "当前策略允许受控浏览器回退，但已配置的浏览器会话无效或不可用，不会静默回退到其他会话；请重新选择有效会话或修正配置。"
                    ).classes("an-warn-banner w-full text-xs")
            for warn in warnings:
                ui.label(warn).classes("an-warn-banner w-full text-xs mt-1")

    def _sync_browser_profile_controls() -> dict[str, Any]:
        info = resolve_browser_profile_selector(state["params"])
        public_only = bool(state["params"].get("public_only", False))
        browser_allowed = bool(info.get("browser_allowed"))
        valid = bool(info.get("valid", True))
        profiles = dict(info.get("profiles") or {})
        selected = info.get("selected")
        state["_syncing_browser_ui"] = True
        try:
            _render_browser_policy_notices(
                profile_notice_col,
                info,
                public_only=public_only,
                scope_label="论文获取",
            )
            _render_browser_policy_notices(
                si_profile_notice_col,
                info,
                public_only=public_only,
                scope_label="独立 SI 获取",
            )
            for sel in (profile_select, si_profile_select):
                if sel is None:
                    continue
                if not browser_allowed:
                    sel.options = {}
                    sel.set_value(None)
                    sel.props('label="浏览器会话（当前策略已禁用）"')
                    sel.disable()
                    sel.update()
                elif profiles:
                    sel_label = (
                        "浏览器会话"
                        if valid
                        else "浏览器会话（原会话无效，请重新选择有效会话）"
                    )
                    sel.options = profiles
                    sel.set_value(selected)
                    sel.props(f'label="{sel_label}"')
                    sel.enable()
                    sel.update()
                else:
                    sel.options = {}
                    sel.set_value(None)
                    sel.props('label="浏览器会话（暂无可用有效会话）"')
                    sel.disable()
                    sel.update()
            for ctrl in (si_timeout, si_auto_resume):
                if ctrl is None:
                    continue
                if browser_allowed:
                    ctrl.enable()
                else:
                    ctrl.disable()
                ctrl.update()
            if not browser_allowed and si_profile_notice_col is not None:
                with si_profile_notice_col:
                    ui.label(
                        "人工验证等待秒数与“自动检测人工验证完成”仅在启用受控浏览器会话时生效；当前公开/无浏览器策略下已自动停用。"
                    ).classes("an-field-hint w-full")
        finally:
            state["_syncing_browser_ui"] = False
        return info

    def _on_profile_select_change(value: str | None) -> None:
        if state.get("_syncing_browser_ui") or state.get("_applying_preset"):
            return
        if value:
            _set_browser_profile(state["params"], value)
            _sync_browser_profile_controls()

    with ui.column().classes("w-full gap-4"):
        # Canvas-native header + Clerestory glass segmented mode pills
        with ui.element("div").classes("an-page-header w-full"):
            with ui.column().classes("gap-0.5 min-w-0"):
                with ui.row().classes("items-center gap-2.5"):
                    ui.label("获取与导入论文").classes("an-page-title")
                    ui.label("?").classes("an-help-dot").tooltip(
                        "支持 DOI / 乱序清单获取、独立 SI 池与本地 PDF 导入；遇到登录或验证码时会主动交给你在受控浏览器中处理。"
                    )
                ui.label(
                    "粘贴 DOI 或论文标题即可自动获取正文与补充材料，也可直接导入本地 PDF。"
                ).classes("an-muted text-xs")
            with ui.row().classes("gap-2 items-center flex-wrap"):
                preset_names = list(ctx.settings.presets("acquisition").keys())
                preset_select = (
                    ui.select(
                        preset_names,
                        label="加载获取预设（不携带付费授权）",
                        on_change=action_guard(
                            lambda e: (
                                (
                                    _apply_preset(e.value),
                                    ui.notify(
                                        f"已加载预设：{e.value}（已重置翻译授权）",
                                        type="info",
                                    ),
                                )
                                if e.value
                                else None
                            )
                        ),
                    )
                    .props("outlined dense")
                    .classes("w-56")
                )
                ui.button(
                    "保存当前为预设",
                    icon="bookmark_add",
                    on_click=action_guard(lambda: _open_save_preset_dialog()),
                ).props("outline dense")

        with (
            ui.tabs(value=state["mode"])
            .classes("an-mode-pills")
            .props("dense no-caps inline-label") as mode_tabs
        ):
            tab_paper = ui.tab("paper", label="论文获取", icon="cloud_download")
            tab_si = ui.tab("si", label="独立 SI 获取池", icon="attachment")
            tab_import = ui.tab("import", label="本地 PDF 导入", icon="upload_file")

        # Main tab panels + Live Progress section below
        with ui.tab_panels(
            mode_tabs,
            value=tab_paper
            if init_mode == "paper"
            else tab_si
            if init_mode == "si"
            else tab_import,
        ).classes("w-full bg-transparent p-0"):
            # ==================== TAB 1: PAPER ACQUISITION ====================
            with ui.tab_panel(tab_paper).classes("p-0 flex flex-col gap-4"):
                with ui.element("div").classes(
                    "an-reading-sheet w-full flex flex-col gap-1"
                ):
                    with ui.element("div").classes(
                        "an-protocol-step flex flex-col gap-3"
                    ):
                        with ui.row().classes(
                            "w-full items-center justify-between gap-2 flex-wrap"
                        ):
                            with ui.row().classes("items-center gap-2"):
                                ui.label("01").classes("an-step-badge")
                                ui.label("输入论文清单").classes("an-section-title")
                            with ui.row().classes("gap-2 items-center"):
                                text_box: Any
                                list_uploader = (
                                    ui.upload(
                                        label="上传 TXT / CSV / JSON",
                                        auto_upload=True,
                                        max_file_size=MAX_LIST_UPLOAD_BYTES,
                                        on_upload=action_guard(
                                            lambda e: _on_list_upload(e)
                                        ),
                                    )
                                    .props(
                                        "accept='.txt,.csv,.json' flat bordered no-thumbnails hide-upload-btn"
                                    )
                                    .classes("an-upload-compact")
                                )
                                ui.button(
                                    "AI 智能整理清单",
                                    icon="auto_fix_high",
                                    on_click=action_guard(
                                        lambda: open_normalization_dialog(
                                            app_ctx,
                                            text_box.value or "",
                                            lambda adopted: (
                                                _reset_translation_consent(),
                                                text_box.set_value(adopted),
                                                state.update(text=adopted, dirty=False),
                                                run_preview(reset_consent=True),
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
                            _reset_translation_consent()
                            app_ctx.drafts.save(
                                "acquire_input",
                                {
                                    "text": state["text"],
                                    "default_folder": state["default_folder"],
                                    "default_tags": state["default_tags"],
                                },
                            )

                        text_box.on_value_change(on_text_edit)
                        text_box.on(
                            "keydown.ctrl.enter", action_guard(lambda: run_preview())
                        )

                        with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                            folder_input = (
                                ui.input(
                                    "批次默认分类（留空为根目录）",
                                    value=state["default_folder"],
                                )
                                .props("outlined dense")
                                .classes("w-64")
                            )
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
                            tags_input = (
                                ui.input(
                                    "批次默认标签（逗号分隔）",
                                    value=state["default_tags"],
                                )
                                .props("outlined dense")
                                .classes("w-64")
                            )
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
                        ui.label(
                            "可选：为这批导入的论文统一设置归属分类目录与标签，留空则直接放入根目录。"
                        ).classes("an-field-hint")

                    preview_card = ui.column().classes("w-full gap-3 empty:hidden")

                    # Common Acquisition Options (exposed) + Folded Advanced Controls
                    with ui.element("div").classes(
                        "an-protocol-step flex flex-col gap-2"
                    ):
                        with ui.row().classes("items-center gap-2"):
                            ui.label("02").classes("an-step-badge")
                            ui.label("常用获取选项").classes("an-section-title")
                        with ui.column().classes("w-full gap-0"):
                            with ui.element("div").classes("an-option-row w-full"):
                                with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                    ui.label("同步获取补充材料 (SI)").classes(
                                        "text-[13px] font-medium"
                                    )
                                    ui.label(
                                        "自动识别并下载论文附带的 Supporting Information，统一存放在同分类共享 SI/ 目录。"
                                    ).classes("an-field-hint")
                                include_si_cb = ui.checkbox(
                                    "",
                                    value=bool(state["params"].get("include_si", True)),
                                    on_change=lambda e: state["params"].__setitem__(
                                        "include_si", bool(e.value)
                                    ),
                                ).props("dense")

                            with ui.element("div").classes("an-option-row w-full"):
                                with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                    ui.label("入库后自动本地解析（零费用）").classes(
                                        "text-[13px] font-medium"
                                    )
                                    ui.label(
                                        "下载完成后自动提取全文与页码索引，方便后续关键词检索和原页核对，不调用外部付费模型。"
                                    ).classes("an-field-hint")
                                auto_parse_cb = ui.checkbox(
                                    "",
                                    value=bool(
                                        state["workflow"].get("auto_parse", True)
                                    ),
                                    on_change=lambda e: state["workflow"].__setitem__(
                                        "auto_parse", bool(e.value)
                                    ),
                                ).props("dense")

                            trans_consent_box: Any

                            def _toggle_translation(checked: bool) -> None:
                                trans_cfg["enabled"] = checked
                                _reset_translation_consent()
                                trans_consent_box.set_visibility(checked)

                            def _on_trans_consent_change(e) -> None:
                                checked = bool(e.value)
                                if not checked:
                                    old_grant = state.pop("trans_consent_grant", None)
                                    if old_grant:
                                        revoke_consent_grant(old_grant)
                                    trans_cfg["consent"] = False
                                    trans_cfg.pop("consent_grant", None)
                                    return
                                trans_cfg["consent"] = True
                                old_grant = state.pop("trans_consent_grant", None)
                                if old_grant:
                                    revoke_consent_grant(old_grant)
                                state["trans_consent_grant"] = (
                                    presenter.issue_translation_consent_grant(
                                        options=trans_opts,
                                        text=state["text"],
                                    )
                                )

                            def _on_trans_cost_change(e) -> None:
                                if state.get("_applying_preset"):
                                    return
                                trans_opts["max_cost"] = float(e.value or 0.5)
                                _reset_translation_consent()

                            def _on_trans_lang_change(e) -> None:
                                if state.get("_applying_preset"):
                                    return
                                trans_opts["target_language"] = str(e.value or "zh-CN")
                                _reset_translation_consent()

                            with ui.element("div").classes(
                                "an-option-row w-full flex-col gap-2"
                            ):
                                with ui.row().classes(
                                    "w-full items-start justify-between gap-4 flex-nowrap"
                                ):
                                    with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                        ui.label(
                                            "为英文论文自动补充中文译名（可选）"
                                        ).classes("text-[13px] font-medium")
                                        ui.label(
                                            "调用外部模型为英文原题生成中文译名方便浏览（已手动编辑过的标题会自动保护跳过）。"
                                        ).classes("an-field-hint")
                                    trans_enable_cb = ui.checkbox(
                                        "",
                                        value=bool(trans_cfg.get("enabled", False)),
                                        on_change=lambda e: _toggle_translation(
                                            bool(e.value)
                                        ),
                                    ).props("dense")

                                with ui.element("div").classes(
                                    "an-consent-inset w-full"
                                ) as trans_consent_box:
                                    trans_consent_cb = ui.checkbox(
                                        "明确授权自动翻译产生外部模型费用",
                                        value=False,
                                        on_change=_on_trans_consent_change,
                                    ).props("dense")
                                    ui.label(
                                        "勾选后才会在入库时调用外部模型翻译标题，单次费用不会超过下方上限。"
                                    ).classes("an-field-hint pl-6")
                                    with ui.row().classes(
                                        "w-full items-center justify-between gap-3 pt-1 flex-wrap"
                                    ):
                                        with ui.column().classes(
                                            "gap-0.5 min-w-0 flex-1"
                                        ):
                                            ui.label("单次翻译费用上限 (CNY)").classes(
                                                "text-xs font-medium"
                                            )
                                            ui.label(
                                                "达到该金额上限后自动停止剩余标题翻译，防止意外超支。"
                                            ).classes("an-field-hint")
                                        with ui.row().classes("items-center gap-2"):
                                            trans_lang_sel = (
                                                ui.select(
                                                    {
                                                        "zh-CN": "简体中文 (zh-CN)",
                                                        "zh-TW": "繁体中文 (zh-TW)",
                                                    },
                                                    value=str(
                                                        trans_opts.get(
                                                            "target_language", "zh-CN"
                                                        )
                                                        or "zh-CN"
                                                    ),
                                                    label="目标译文语言",
                                                    on_change=_on_trans_lang_change,
                                                )
                                                .props("outlined dense")
                                                .classes("w-40")
                                            )
                                            trans_cost_num = (
                                                ui.number(
                                                    "上限 (CNY)",
                                                    value=float(
                                                        trans_opts.get("max_cost", 0.50)
                                                        or 0.50
                                                    ),
                                                    min=0.01,
                                                    max=50.0,
                                                    step=0.1,
                                                    on_change=_on_trans_cost_change,
                                                )
                                                .props("outlined dense")
                                                .classes("w-36")
                                            )
                                trans_consent_box.set_visibility(
                                    bool(trans_cfg.get("enabled", False))
                                )

                        with ui.expansion(
                            "更多高级选项（浏览器接管、SI 上限与命名模板）",
                            icon="tune",
                            value=False,
                        ).classes("an-advanced-panel w-full mt-2"):
                            with ui.column().classes("w-full gap-0 px-4 pb-2"):
                                with ui.element("div").classes("an-option-row w-full"):
                                    with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                        ui.label(
                                            "仅使用公开免费渠道（不启动浏览器）"
                                        ).classes("text-[13px] font-medium")
                                        ui.label(
                                            "只通过开放获取数据库下载，不弹出本地浏览器窗口。"
                                        ).classes("an-field-hint")

                                    def _on_public_only_change(e) -> None:
                                        if state.get("_applying_preset"):
                                            return
                                        state["params"]["public_only"] = bool(e.value)
                                        _sync_browser_profile_controls()

                                    def _on_browser_enabled_change(e) -> None:
                                        if state.get("_applying_preset"):
                                            return
                                        state["params"]["browser_enabled"] = bool(
                                            e.value
                                        )
                                        _sync_browser_profile_controls()

                                    public_only_cb = ui.checkbox(
                                        "",
                                        value=bool(
                                            state["params"].get("public_only", False)
                                        ),
                                        on_change=_on_public_only_change,
                                    ).props("dense")

                                with ui.element("div").classes("an-option-row w-full"):
                                    with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                        ui.label("允许使用 AN 受控浏览器").classes(
                                            "text-[13px] font-medium"
                                        )
                                        ui.label(
                                            "遇到期刊付费墙或机构认证时，弹出受控浏览器由你亲自完成登录验证。"
                                        ).classes("an-field-hint")
                                    browser_enabled_cb = ui.checkbox(
                                        "",
                                        value=bool(
                                            state["params"].get("browser_enabled", True)
                                        ),
                                        on_change=_on_browser_enabled_change,
                                    ).props("dense")

                                with ui.element("div").classes(
                                    "an-option-row w-full items-center"
                                ):
                                    with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                        ui.label("浏览器会话").classes(
                                            "text-[13px] font-medium"
                                        )
                                        profile_notice_col = ui.column().classes(
                                            "w-full gap-1"
                                        )
                                    profile_select = (
                                        ui.select(
                                            {},
                                            value=None,
                                            label="浏览器会话",
                                            on_change=lambda e: (
                                                _on_profile_select_change(e.value)
                                            ),
                                        )
                                        .props("outlined dense")
                                        .classes("w-56")
                                    )

                                with ui.element("div").classes(
                                    "an-option-row w-full items-center"
                                ):
                                    with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                        ui.label(
                                            "自定义本地浏览器程序路径（可选）"
                                        ).classes("text-[13px] font-medium")
                                        ui.label(
                                            "留空自动检测本机 Edge/Chrome 或 AN 便携浏览器；如需指定，请填写常规可执行文件路径（禁止符号链接/目录联接）。"
                                        ).classes("an-field-hint")
                                    browser_exe_in = (
                                        ui.input(
                                            placeholder="例如：C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
                                            value=str(
                                                (
                                                    state["params"].get("browser") or {}
                                                ).get("executable_path")
                                                or ""
                                            ),
                                            on_change=lambda e: _set_browser_executable(
                                                state["params"], e.value
                                            ),
                                        )
                                        .props("outlined dense clearable")
                                        .classes("w-80")
                                    )

                                with ui.element("div").classes("an-option-row w-full"):
                                    with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                        ui.label("自动检测人工验证完成").classes(
                                            "text-[13px] font-medium"
                                        )
                                        ui.label(
                                            "检测到你在浏览器完成登录后，自动恢复并继续下载剩余文献。"
                                        ).classes("an-field-hint")
                                    auto_resume_cb = ui.checkbox(
                                        "",
                                        value=bool(
                                            state["params"].get(
                                                "auto_resume_interaction", True
                                            )
                                        ),
                                        on_change=lambda e: state["params"].__setitem__(
                                            "auto_resume_interaction", bool(e.value)
                                        ),
                                    ).props("dense")

                                with ui.element("div").classes(
                                    "an-option-row w-full items-center"
                                ):
                                    with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                        ui.label("人工验证等待时长 (秒)").classes(
                                            "text-[13px] font-medium"
                                        )
                                        ui.label(
                                            "填 0 表示持续等待直到你完成验证；填写正数则超时后自动跳过。"
                                        ).classes("an-field-hint")
                                    interaction_timeout_num = (
                                        ui.number(
                                            value=int(
                                                state["params"].get(
                                                    "interaction_timeout", 0
                                                )
                                            ),
                                            min=0,
                                            max=3600,
                                            on_change=lambda e: state[
                                                "params"
                                            ].__setitem__(
                                                "interaction_timeout", int(e.value or 0)
                                            ),
                                        )
                                        .props("outlined dense")
                                        .classes("w-36")
                                    )

                                with ui.element("div").classes(
                                    "an-option-row w-full items-center"
                                ):
                                    with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                        ui.label("每篇最多获取 SI 数量").classes(
                                            "text-[13px] font-medium"
                                        )
                                        ui.label(
                                            "限制单篇论文最多下载的补充材料文件数（默认 20 份）。"
                                        ).classes("an-field-hint")
                                    max_si_files_num = (
                                        ui.number(
                                            value=int(
                                                state["params"].get("max_si_files", 20)
                                            ),
                                            min=0,
                                            max=100,
                                            on_change=lambda e: state[
                                                "params"
                                            ].__setitem__(
                                                "max_si_files", int(e.value or 20)
                                            ),
                                        )
                                        .props("outlined dense")
                                        .classes("w-36")
                                    )

                                with ui.element("div").classes(
                                    "an-option-row w-full items-center"
                                ):
                                    with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                        ui.label("单个 SI 文件体积上限 (MiB)").classes(
                                            "text-[13px] font-medium"
                                        )
                                        ui.label(
                                            "超过上限的超大附件将跳过并记录，避免占满磁盘（默认 100 MiB）。"
                                        ).classes("an-field-hint")
                                    si_max_bytes_num = (
                                        ui.number(
                                            value=int(
                                                int(
                                                    state["params"].get(
                                                        "si_max_bytes",
                                                        100 * 1024 * 1024,
                                                    )
                                                )
                                                / (1024 * 1024)
                                            ),
                                            min=1,
                                            max=2048,
                                            on_change=lambda e: state[
                                                "params"
                                            ].__setitem__(
                                                "si_max_bytes",
                                                int(e.value or 100) * 1024 * 1024,
                                            ),
                                        )
                                        .props("outlined dense")
                                        .classes("w-36")
                                    )

                                with ui.element("div").classes(
                                    "an-option-row w-full items-center"
                                ):
                                    with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                        ui.label("入库自动命名模板").classes(
                                            "text-[13px] font-medium"
                                        )
                                        ui.label(
                                            "论文入库后自动按该格式统一命名 PDF 及配套附件文件名。"
                                        ).classes("an-field-hint")
                                    template_options = {
                                        "{title_original}": "保留原题命名",
                                        "{title_zh}": "按中文译名命名（缺译名回退原题）",
                                        "{year}-{title_zh}": "年份-中文译名",
                                        "{year}-{journal}-{title_zh}": "年份-期刊-中文译名",
                                        "{first_author}-{year}-{title_zh}": "第一作者-年份-中文译名",
                                    }
                                    cur_tpl = str(
                                        state["workflow"].get("template")
                                        or "{title_original}"
                                    )
                                    if cur_tpl not in template_options:
                                        template_options[cur_tpl] = cur_tpl

                                    def _on_template_change(e) -> None:
                                        if state.get("_applying_preset"):
                                            return
                                        state["workflow"]["template"] = e.value
                                        _reset_translation_consent()

                                    template_sel = (
                                        ui.select(
                                            template_options,
                                            value=cur_tpl,
                                            on_change=_on_template_change,
                                        )
                                        .props("outlined dense")
                                        .classes("w-64")
                                    )

                                with ui.element("div").classes("an-option-row w-full"):
                                    with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                        ui.label(
                                            "强制重新获取正文（忽略已验证缓存）"
                                        ).classes("text-[13px] font-medium")
                                        ui.label(
                                            "默认复用文库中已验证的同源正文以节省时间；仅在需要从来源重新下载时勾选（单次生效，不随预设保存）。"
                                        ).classes("an-field-hint")
                                    refresh_cb = ui.checkbox(
                                        "",
                                        value=bool(state["refresh"]),
                                        on_change=lambda e: state.__setitem__(
                                            "refresh", bool(e.value)
                                        ),
                                    ).props("dense")

                        with ui.row().classes(
                            "w-full items-center justify-between gap-2 pt-3 border-t border-[var(--an-border-hairline)] flex-wrap"
                        ):
                            ui.label(
                                "仅在本地运行；遇机构登录或人机验证时将进入人工续取台，由你亲自确认完成。"
                            ).classes("an-field-hint")
                            ui.button(
                                "启动获取任务",
                                icon="play_circle",
                                on_click=action_guard(lambda: _confirm_and_submit()),
                            ).props("color=primary")

            # ==================== TAB 2: STANDALONE SI ====================
            with ui.tab_panel(tab_si).classes("p-0 flex flex-col gap-4"):
                with ui.element("div").classes(
                    "an-reading-sheet w-full p-6 flex flex-col gap-3"
                ):
                    ui.label("独立获取 SI（无需先下载正文）").classes(
                        "an-section-title text-base"
                    )
                    ui.label(
                        "独立 SI 池按 DOI_ONLY 保存（不伪造正文 VERIFIED）；单文件上限默认 100 MiB，超限记为 SKIPPED_TOO_LARGE；默认排除审稿材料。"
                    ).classes("an-info-banner w-full text-xs")
                    si_doi_box = (
                        ui.textarea(
                            "输入论文 DOI（每行一条）",
                            placeholder="10.1038/s41467-019-08805-x",
                        )
                        .props("outlined dense rows=3")
                        .classes("w-full")
                    )
                    with ui.expansion(
                        "更多 SI 获取选项", icon="tune", value=False
                    ).classes("an-advanced-panel w-full"):
                        with ui.column().classes("w-full gap-0 px-4 pb-2"):
                            with ui.element("div").classes(
                                "an-option-row w-full items-center"
                            ):
                                with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                    ui.label("每篇最多获取 SI 数量").classes(
                                        "text-[13px] font-medium"
                                    )
                                    ui.label(
                                        "限制单篇论文最多下载的补充材料文件数（1–100 份）。"
                                    ).classes("an-field-hint")
                                si_max_files = (
                                    ui.number(value=20, min=1, max=100)
                                    .props("outlined dense")
                                    .classes("w-36")
                                )
                            with ui.element("div").classes(
                                "an-option-row w-full items-center"
                            ):
                                with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                    ui.label("单个文件体积上限 (MiB)").classes(
                                        "text-[13px] font-medium"
                                    )
                                    ui.label(
                                        "超过该大小的超限附件自动跳过记录。"
                                    ).classes("an-field-hint")
                                si_max_mib = (
                                    ui.number(value=100, min=1, max=2048)
                                    .props("outlined dense")
                                    .classes("w-36")
                                )
                            with ui.element("div").classes(
                                "an-option-row w-full items-center"
                            ):
                                with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                    ui.label("人工验证等待秒数 (0=持续等待)").classes(
                                        "text-[13px] font-medium"
                                    )
                                    ui.label(
                                        "遇到机构登录或挑战页面时的最长等待时间。"
                                    ).classes("an-field-hint")
                                si_timeout = (
                                    ui.number(value=0, min=0, max=3600)
                                    .props("outlined dense")
                                    .classes("w-36")
                                )
                            with ui.element("div").classes("an-option-row w-full"):
                                with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                    ui.label("同时获取审稿材料").classes(
                                        "text-[13px] font-medium"
                                    )
                                    ui.label(
                                        "默认排除 Peer Review 文件，仅在研究需要时开启。"
                                    ).classes("an-field-hint")
                                si_peer = ui.checkbox("", value=False).props("dense")
                            with ui.element("div").classes("an-option-row w-full"):
                                with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                    ui.label("自动检测人工验证完成").classes(
                                        "text-[13px] font-medium"
                                    )
                                    ui.label(
                                        "在受控浏览器完成验证后自动继续下载。"
                                    ).classes("an-field-hint")
                                si_auto_resume = ui.checkbox("", value=True).props(
                                    "dense"
                                )
                            with ui.element("div").classes(
                                "an-option-row w-full items-center"
                            ):
                                with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                    ui.label("浏览器会话").classes(
                                        "text-[13px] font-medium"
                                    )
                                    si_profile_notice_col = ui.column().classes(
                                        "w-full gap-1"
                                    )
                                si_profile_select = (
                                    ui.select(
                                        {},
                                        value=None,
                                        label="浏览器会话",
                                        on_change=lambda e: _on_profile_select_change(
                                            e.value
                                        ),
                                    )
                                    .props("outlined dense")
                                    .classes("w-56")
                                )

                    def _submit_standalone_si_from_ui() -> None:
                        si_policy = resolve_browser_profile_selector(state["params"])
                        if not si_policy["browser_allowed"]:
                            chosen_session = None
                        else:
                            chosen_session = (
                                si_profile_select.value
                                if si_profile_select is not None
                                else si_policy["selected"]
                            )
                            if not chosen_session and not si_policy["valid"]:
                                warnings = si_policy.get("warnings") or []
                                raise ValueError(
                                    warnings[0]
                                    if warnings
                                    else "当前配置的浏览器会话无效或不可用，不会静默回退到其他会话，请检查或重新选择。"
                                )
                        presenter.submit_standalone_si(
                            si_doi_box.value or "",
                            max_files=int(si_max_files.value or 20),
                            max_size_mib=int(si_max_mib.value or 100),
                            include_peer_review=bool(si_peer.value),
                            browser_session=chosen_session,
                            public_only=bool(state["params"].get("public_only", False)),
                            browser_enabled=bool(
                                state["params"].get("browser_enabled", True)
                            ),
                            interaction_timeout=int(si_timeout.value or 0),
                            auto_resume_interaction=bool(si_auto_resume.value),
                        )
                        ui.notify("已启动独立 SI 获取任务", type="positive")
                        refresh_si_pool()

                    with ui.row().classes("w-full justify-end"):
                        ui.button(
                            "启动独立 SI 获取",
                            icon="attachment",
                            on_click=action_guard(_submit_standalone_si_from_ui),
                        ).props("color=primary")

                si_pool_col = ui.column().classes("w-full gap-2")

            # ==================== TAB 3: LOCAL PDF IMPORT ====================
            with ui.tab_panel(tab_import).classes("p-0 flex flex-col gap-4"):
                with ui.element("div").classes(
                    "an-reading-sheet w-full p-6 flex flex-col gap-3"
                ):
                    ui.label("批量导入本地 PDF 文献").classes(
                        "an-section-title text-base"
                    )
                    ui.label(
                        "支持单篇与多篇本地 PDF 上传（单份上限 200 MiB），自动校验 PDF 文件结构并登记为本地声明身份（local_declared），零外部模型调用。"
                    ).classes("an-info-banner w-full text-xs")
                    with ui.row().classes("w-full gap-3 flex-wrap items-center"):
                        imp_folder = (
                            ui.input("导入目标分类（留空为根目录）")
                            .props("outlined dense")
                            .classes("w-64")
                        )
                        ui.button(
                            "选目录",
                            icon="folder_open",
                            on_click=lambda: choose_library_folder(
                                ctx.library,
                                lambda rel: imp_folder.set_value(rel),
                                initial=imp_folder.value or "",
                            ),
                        ).props("outline dense")
                        imp_tags = (
                            ui.input("初始标签（逗号分隔）")
                            .props("outlined dense")
                            .classes("w-64")
                        )

                    upload_list_label = ui.label("尚未添加待导入 PDF 文件。").classes(
                        "an-muted text-xs"
                    )

                    async def on_pdf_upload(e):
                        name, raw_bytes = await read_upload_event(
                            e,
                            default_name="document.pdf",
                            max_bytes=MAX_PDF_UPLOAD_BYTES,
                        )
                        _staging, dest = stage_upload_bytes(
                            ctx.workspace, name, raw_bytes
                        )
                        state["uploaded_pdfs"].append(str(dest))
                        upload_list_label.set_text(
                            f"已暂存 {len(state['uploaded_pdfs'])} 份 PDF："
                            + "、".join(
                                Path(p).name for p in state["uploaded_pdfs"][-5:]
                            )
                        )

                    pdf_uploader = (
                        ui.upload(
                            label="选择或拖拽本地 PDF（支持多选）",
                            multiple=True,
                            auto_upload=True,
                            max_file_size=MAX_PDF_UPLOAD_BYTES,
                            on_upload=action_guard(on_pdf_upload),
                        )
                        .props("accept='.pdf'")
                        .classes("an-upload-dropzone w-full")
                    )

                    with ui.row().classes("w-full justify-end gap-2"):
                        ui.button(
                            "清空列表",
                            on_click=action_guard(
                                lambda: (
                                    cleanup_staged_uploads(
                                        ctx.workspace, list(state["uploaded_pdfs"])
                                    ),
                                    state["uploaded_pdfs"].clear(),
                                    pdf_uploader.reset(),
                                    upload_list_label.set_text(
                                        "尚未添加待导入 PDF 文件。"
                                    ),
                                )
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
                                    pdf_uploader.reset(),
                                    upload_list_label.set_text(
                                        "已提交导入任务，请在下方查看进度。"
                                    ),
                                    ui.notify(
                                        "已提交本地 PDF 导入任务", type="positive"
                                    ),
                                )
                            ),
                        ).props("color=primary")

        # ==================== LIVE ACQUISITION PROGRESS & CONSOLE ====================
        live_panel = ui.column().classes("w-full gap-3")

    # ---------------- HELPER CALLBACKS ----------------
    def _open_save_preset_dialog():
        with (
            ui.dialog() as dlg,
            ui.card().classes("an-modal-card w-[480px] max-w-[95vw] p-5 gap-3"),
        ):
            ui.label("保存当前参数为获取预设").classes("text-lg font-bold")
            ui.label(
                "仅保存获取参数与后处理偏好；不会保存付费翻译授权或单次“强制重新获取”标记。"
            ).classes("an-info-banner w-full text-xs")
            name_in = (
                ui.input(
                    "预设名称",
                    placeholder="例如：催化批量-仅公开OA",
                )
                .props("outlined dense")
                .classes("w-full")
            )

            def _save():
                clean_name = (name_in.value or "").strip()
                presenter.save_preset_from_ui(
                    clean_name,
                    parameters=state["params"],
                    workflow=state["workflow"],
                )
                preset_select.options = list(ctx.settings.presets("acquisition").keys())
                preset_select.set_value(clean_name)
                preset_select.update()
                dlg.close()
                ui.notify(f"已保存预设：{clean_name}", type="positive")

            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("取消", on_click=dlg.close).props("flat")
                ui.button("保存预设", icon="save", on_click=action_guard(_save)).props(
                    "color=primary"
                )
        dlg.open()

    def _apply_preset(preset_name: str):
        recipe = presenter.load_preset_for_ui(preset_name)
        state["_applying_preset"] = True
        try:
            state["params"].update(recipe["parameters"])
            wf_recipe = recipe["workflow"]
            for key, value in wf_recipe.items():
                if key != "title_translation":
                    state["workflow"][key] = value
            new_tc = wf_recipe.get("title_translation") or {}
            trans_cfg.clear()
            for key, value in new_tc.items():
                if key not in {"options", "consent", "consent_grant"}:
                    trans_cfg[key] = value
            trans_cfg["consent"] = False
            new_to = new_tc.get("options") or {}
            trans_opts.clear()
            trans_opts.update(new_to)
            trans_cfg["options"] = trans_opts

            include_si_cb.set_value(bool(state["params"].get("include_si", True)))
            auto_parse_cb.set_value(bool(state["workflow"].get("auto_parse", True)))
            t_enabled = bool(trans_cfg.get("enabled", False))
            trans_enable_cb.set_value(t_enabled)
            trans_consent_box.set_visibility(t_enabled)
            trans_lang_sel.set_value(
                str(trans_opts.get("target_language", "zh-CN") or "zh-CN")
            )
            trans_cost_num.set_value(float(trans_opts.get("max_cost", 0.50) or 0.50))

            public_only_cb.set_value(bool(state["params"].get("public_only", False)))
            browser_enabled_cb.set_value(
                bool(state["params"].get("browser_enabled", True))
            )
            _sync_browser_profile_controls()
            browser_exe_in.set_value(
                str((state["params"].get("browser") or {}).get("executable_path") or "")
            )
            auto_resume_cb.set_value(
                bool(state["params"].get("auto_resume_interaction", True))
            )
            interaction_timeout_num.set_value(
                int(state["params"].get("interaction_timeout", 0) or 0)
            )
            max_si_files_num.set_value(
                int(state["params"].get("max_si_files", 20) or 20)
            )
            si_max_bytes_num.set_value(
                max(
                    1,
                    round(
                        int(state["params"].get("si_max_bytes", 100 * 1024 * 1024))
                        / (1024 * 1024)
                    ),
                )
            )
            tpl = str(state["workflow"].get("template") or "{title_original}")
            if (
                isinstance(template_sel.options, dict)
                and tpl not in template_sel.options
            ):
                template_sel.options = {**template_sel.options, tpl: tpl}
            template_sel.set_value(tpl)
        finally:
            state["_applying_preset"] = False
            _reset_translation_consent()

    async def _on_list_upload(e):
        try:
            safe_name, raw_bytes = await read_upload_event(
                e,
                default_name="manifest.txt",
                max_bytes=MAX_LIST_UPLOAD_BYTES,
            )
            try:
                content = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise ValueError(
                    "清单文件编码无法识别：请上传 UTF-8 编码的 TXT、CSV 或 JSON 文件。"
                ) from exc
            fmt = Path(safe_name).suffix.lower().lstrip(".") or None
            _reset_translation_consent()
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
            run_preview(fmt=fmt, reset_consent=True)
        finally:
            list_uploader.reset()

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

    def run_preview(fmt: str | None = None, *, reset_consent: bool = False):
        if reset_consent:
            _reset_translation_consent()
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
                    state["request_map"][row_id] = {
                        **state["request_map"][row_id],
                        **req,
                    }
            _reset_translation_consent()
            render_preview_table()
            ui.notify(f"已确认唯一候选：{r_res['status']}", type="positive")
            return

        cands = r_res.get("candidates") or []
        with (
            ui.dialog() as dlg,
            ui.card().classes("an-modal-card w-[760px] max-w-[96vw] p-5 gap-3"),
        ):
            ui.label("缺失 DOI 标题候选人工消歧").classes("text-lg font-bold")
            ui.label(
                f"系统不会自动猜选第一条或补造 DOI；请核对以下 {len(cands)} 条候选及依据后点击“确认是此论文”。"
            ).classes("an-warn-banner w-full text-xs")
            if not cands:
                ui.label("未找到匹配候选，请补充作者/年份/DOI 后重新预览。").classes(
                    "an-muted text-sm"
                )
            for cand in cands:
                with ui.element("div").classes(
                    "an-inset-panel w-full flex flex-col gap-1"
                ):
                    with ui.row().classes("w-full items-center justify-between gap-2"):
                        ui.label(cand.get("title") or "未命名候选").classes(
                            "font-semibold text-sm grow"
                        )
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
                            {
                                "匹配依据": cand.get("evidence"),
                                "冲突说明": cand.get("conflicts"),
                            },
                            label="匹配和冲突依据",
                        )

            def _pick_candidate(cand):
                cur_row = next((r for r in state["rows"] if r["id"] == row_id), None)
                if (
                    not cur_row
                    or (str(cur_row.get("doi") or ""), str(cur_row.get("title") or ""))
                    != snapshot
                ):
                    raise ValueError(
                        "该行题名或 DOI 在查找期间已被修改，请重新检索确认。"
                    )
                cur_row["doi"] = cand.get("doi") or ""
                cur_row["title"] = cand.get("title") or cur_row["title"]
                cur_row["resolve_status"] = (
                    "RESOLVED" if cur_row["doi"] else "CNKI_TITLE"
                )
                cur_row["needs_title_resolution"] = False
                state["request_map"][row_id] = {
                    **state["request_map"][row_id],
                    "doi": cur_row["doi"],
                    "title": cur_row["title"],
                }
                dlg.close()
                _reset_translation_consent()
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
            with ui.element("div").classes("an-inset-panel w-full flex flex-col gap-3"):
                with ui.row().classes(
                    "w-full items-center justify-between gap-2 flex-wrap"
                ):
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
                                    [
                                        r
                                        for r in state["rows"]
                                        if r["id"] in state["selected_ids"]
                                    ],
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
                                                default_tags=split_tags(
                                                    state["default_tags"]
                                                ),
                                            )
                                        ),
                                        _reset_translation_consent(),
                                        render_preview_table(),
                                    ),
                                )
                            ),
                        ).props("outline dense")

                for err in res.get("errors") or []:
                    ui.label(
                        f"第 {err.get('line')} 行解析失败：{err.get('message')}"
                    ).classes("an-warn-banner w-full text-xs")
                for c in res.get("conflicts") or []:
                    ui.label(c.get("message") or "").classes(
                        "an-warn-banner w-full text-xs"
                    )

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
                                _reset_translation_consent(),
                            ),
                        ).props("dense")
                        with ui.column().classes("gap-0 min-w-0 flex-1"):
                            ui.label(r["display_title"]).classes(
                                "font-semibold truncate w-full"
                            )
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
                            ui.label(meta).classes(
                                "an-muted text-[11px] truncate w-full"
                            )
                        with ui.row().classes("gap-1 shrink-0 items-center"):
                            if r.get("needs_title_resolution"):
                                ui.button(
                                    "检索消歧",
                                    icon="search",
                                    on_click=action_guard(
                                        lambda target=r: _open_title_disambiguation(
                                            target
                                        )
                                    ),
                                ).props("outline dense size=sm color=warning")
                            else:
                                status_chip(
                                    "source",
                                    "RESOLVED" if r.get("doi") else "CNKI_TITLE",
                                )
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
                                                    folder_action=payload[
                                                        "folder_action"
                                                    ],
                                                    folder=payload["folder"],
                                                    tag_action=payload["tag_action"],
                                                    tags=payload["tags"],
                                                    default_folder=state[
                                                        "default_folder"
                                                    ],
                                                    default_tags=split_tags(
                                                        state["default_tags"]
                                                    ),
                                                )
                                            ),
                                            _reset_translation_consent(),
                                            render_preview_table(),
                                        ),
                                    )
                                ),
                            ).props("flat round dense size=sm")

    def _confirm_and_submit():
        if state["submitting"]:
            return
        state["submitting"] = True
        try:
            if not state["rows"]:
                run_preview(reset_consent=False)
            if browser_access_allowed(state["params"]):
                policy_check = resolve_browser_profile_selector(state["params"])
                chosen_profile = (
                    profile_select.value
                    if profile_select is not None
                    else policy_check.get("selected")
                )
                if not chosen_profile and not policy_check.get("valid", True):
                    warnings = policy_check.get("warnings") or []
                    raise ValueError(
                        warnings[0]
                        if warnings
                        else "当前配置的浏览器会话无效或不可用，不会静默回退到其他会话，请检查或重新选择。"
                    )
            grant = (
                state.get("trans_consent_grant")
                if trans_cfg.get("enabled") and trans_cfg.get("consent")
                else None
            )
            try:
                job = presenter.submit_paper_acquisition(
                    state["rows"],
                    state["request_map"],
                    default_folder=state["default_folder"],
                    default_tags=state["default_tags"],
                    parameters=state["params"],
                    workflow=state["workflow"],
                    preview_dirty=state["dirty"],
                    refresh=bool(state["refresh"]),
                    consent_grant=grant,
                    consent_text=state["text"],
                )
            finally:
                _reset_translation_consent()
            state["refresh"] = False
            refresh_cb.set_value(False)
            ui.notify(
                f"已启动获取任务：{job.get('label', job.get('id'))}", type="positive"
            )
            state["jobs"] = ctx.jobs.list()
            render_live_panel()
        finally:
            state["submitting"] = False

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
            (
                r
                for r in ctx.library.scan()["items"]
                if str(r.get("doi") or "").strip().casefold() == doi
            ),
            None,
        )
        if match is None:
            raise ValueError(
                f"当前文库尚未找到 DOI 为 {entry.get('doi')} 的已入库正文。"
            )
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
            tasks_presenter = TasksPresenter(ctx)
            ui.label("实时获取 / 后处理进度与续取控制台").classes("text-base font-bold")
            for job in relevant:
                jid = str(job.get("id") or "")
                details = tasks_presenter.job_details(job)
                controls = details["controls"]
                with ui.element("div").classes(
                    "an-inset-panel w-full flex flex-col gap-3"
                ):
                    with ui.row().classes(
                        "w-full items-center justify-between gap-2 flex-wrap"
                    ):
                        with ui.row().classes("items-center gap-2"):
                            ui.label(
                                job.get("label") or job.get("kind") or jid
                            ).classes("font-bold text-sm")
                            ui.label(job.get("stage") or "").classes("an-muted text-xs")
                        with ui.row().classes("items-center gap-2 flex-wrap"):
                            status_chip(
                                "human"
                                if job.get("status") == "INTERACTION_REQUIRED"
                                else (
                                    "supplement"
                                    if job.get("kind") == "si_acquisition"
                                    else "acquisition"
                                ),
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
                            if (
                                job.get("kind")
                                in {"acquisition", "acquire", "si_acquisition"}
                                and job.get("status") == "COMPLETED"
                            ):
                                ui.button(
                                    "核对证据 / 检查 SI",
                                    icon="fact_check",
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
                                ).props("outline dense size=sm").tooltip(
                                    "重新核对磁盘文件、来源回执与清单；仅补齐缺失或重查 SI，不重下已验证正文"
                                )
                            if controls.get("refresh_acq"):
                                ui.button(
                                    "重新获取",
                                    icon="refresh",
                                    on_click=action_guard(
                                        lambda target_job=job: open_refresh_dialog(
                                            presenter,
                                            target_job,
                                            on_submitted=lambda _: (
                                                state.update(jobs=ctx.jobs.list()),
                                                render_live_panel(),
                                            ),
                                        )
                                    ),
                                ).props("outline dense size=sm")

                    live_rows = details["rows"]
                    is_bound_si_job = bool(details.get("is_bound_paper_ids"))
                    is_standalone_job = bool(details.get("is_standalone_si"))
                    reused_cnt = sum(1 for r in live_rows if r.get("reused"))
                    reused_si_files = int(details.get("reused_count") or 0) or sum(
                        int(r.get("reused_count") or 0) for r in live_rows
                    )
                    if is_standalone_job and (reused_cnt or reused_si_files):
                        ui.label(
                            f"本次任务已复用 {reused_si_files or reused_cnt} 份本地已核验独立 SI 附件与来源回执（未重复下载）；正文保持未请求。"
                        ).classes("an-info-banner w-full text-xs")
                    elif is_bound_si_job and (reused_cnt or reused_si_files):
                        ui.label(
                            f"库内关联 SI 核对 / 补取（未重下正文）：本次任务已复用 {reused_si_files or reused_cnt} 份本地已核验附件与来源回执。"
                        ).classes("an-info-banner w-full text-xs")
                    elif reused_cnt:
                        ui.label(
                            f"本次任务有 {reused_cnt} 篇论文复用已验证正文（未重复下载）；如需忽略缓存重新从来源下载，可点击“重新获取”。"
                        ).classes("an-info-banner w-full text-xs")
                    live_ev = details.get("live_evidence")
                    if details.get("needs_review") or (
                        isinstance(live_ev, dict) and live_ev.get("degraded")
                    ):
                        ui.label(
                            details.get("guidance")
                            or details.get("needs_review_notice")
                            or (
                                "独立 SI 附件来源回执、提交冲突或归属证据需要人工核对；未修改既有附件，正文保持未请求。请重新打开恢复预览核查。"
                                if is_standalone_job
                                else (
                                    "库内关联 SI 核对 / 补取（未重下正文）发现附件、来源回执或正文绑定证据需要人工核对；请刷新文库或点击“核对证据 / 检查 SI”打开恢复预览。"
                                    if is_bound_si_job
                                    else "正文或 SI 依据已发生变化，需要重新核对；请刷新文库或点击“核对证据 / 检查 SI”打开恢复预览。"
                                )
                            )
                        ).classes("an-warn-banner w-full text-xs")
                    elif details.get("coverage_update"):
                        ui.label(details["coverage_update"]).classes(
                            "an-info-banner w-full text-xs"
                        )

                    if details.get("persistence_incomplete"):
                        ui.label(
                            details.get("persistence_incomplete_notice")
                            or "已交付 SI 附件与单件回执，但批次清单（.si-inventory.json）持久化未完成；恢复目录写入权限后可点击“部分失败重试 / 补 SI”重建清单，无需重复下载。"
                        ).classes("an-warn-banner w-full text-xs")

                    render_stage_progress(job)
                    render_interaction_console(
                        ctx,
                        job,
                        controls=controls,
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
                    for inv in details["inventories"]:
                        render_si_inventory_panel(inv)

    app_ctx.hub.subscribe_page(
        "acquire",
        lambda snap: (
            state.update(jobs=list(snap.get("jobs") or [])),
            render_live_panel(),
        ),
    )

    _sync_browser_profile_controls()
    if state["text"].strip():
        run_preview()
    refresh_si_pool()
    render_live_panel()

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
                        refresh_si_pool(),
                    ),
                )
            ),
            once=True,
        )
