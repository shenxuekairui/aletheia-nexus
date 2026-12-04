"""Comfortable /settings page: defaults, API credentials, storage migration, density & readiness."""

from __future__ import annotations

import json

from aletheia_nexus.workbench.web.components.action_guard import action_guard, json_view
from aletheia_nexus.workbench.web.presenters.settings_presenter import SettingsPresenter


def render_settings_page(app_ctx, query_params=None) -> None:
    """Render 4-tab comfortable Settings page."""
    from nicegui import ui

    ctx = app_ctx.lease
    presenter = SettingsPresenter(ctx)
    qp = query_params or {}
    init_tab = str(qp.get("tab") or "defaults")
    if init_tab not in {"defaults", "api", "storage", "ui"}:
        init_tab = "defaults"

    api_state = presenter.api_status()
    stor_state = presenter.storage_status()
    ui_prefs = presenter.ui_preferences()
    diag = presenter.environment_diagnostics()

    with ui.column().classes("w-full gap-4"):
        with ui.element("div").classes("an-page-header w-full"):
            with ui.column().classes("gap-0.5 min-w-0"):
                ui.label("07 · CALIBRATION & ENVIRONMENT").classes("an-section-kicker")
                ui.label("工作台设置与环境诊断").classes("an-page-title")
                ui.label(
                    "修改默认参数与密度不会调用外部模型；API 密钥仅作保存与模型清单检测；切换数据目录后将提示安全重启。"
                ).classes("an-muted text-xs")

        with ui.tabs(value=init_tab).classes("hidden") as tabs:
            t_def = ui.tab("defaults", label="默认参数与环境诊断")
            t_api = ui.tab("api", label="API 密钥管理")
            t_stor = ui.tab("storage", label="三类目录与迁移")
            t_ui = ui.tab("ui", label="界面密度与显示")

        tab_objs = {"defaults": t_def, "api": t_api, "storage": t_stor, "ui": t_ui}
        nav_btns = {}

        def _switch_section(sec_key: str) -> None:
            panels.set_value(tab_objs[sec_key])
            for key, btn in nav_btns.items():
                if key == sec_key:
                    btn.classes(add="is-selected")
                else:
                    btn.classes(remove="is-selected")

        with ui.element("div").classes("an-settings-layout w-full"):
            with ui.element("aside").classes("an-filter-tree"):
                ui.label("CALIBRATION · 配置章节").classes("an-tree-heading")
                for sec_key, sec_label in (
                    ("defaults", "默认参数与环境诊断"),
                    ("api", "API 密钥管理"),
                    ("storage", "三类目录与迁移"),
                    ("ui", "界面密度与显示"),
                ):
                    btn = (
                        ui.button(sec_label, on_click=lambda k=sec_key: _switch_section(k))
                        .props("flat no-caps align=left")
                        .classes("an-filter-item" + (" is-selected" if sec_key == init_tab else ""))
                    )
                    nav_btns[sec_key] = btn

            panel_target = tab_objs[init_tab]
            with ui.tab_panels(tabs, value=panel_target).classes("an-reading-sheet w-full p-0") as panels:
                # ==================== TAB 1: DEFAULTS & DIAGNOSTICS ====================
                with ui.tab_panel(t_def).classes("p-0 flex flex-col"):
                    with ui.element("div").classes("an-protocol-step flex flex-col gap-3 px-6"):
                        ui.label("本地运行环境诊断（仅读取本机依赖，无外网请求）").classes("an-serif font-semibold text-base")
                        with ui.column().classes("w-full gap-0"):
                            with ui.row().classes("an-list-row w-full justify-between items-center flex-nowrap text-xs"):
                                ui.label("PDF 光栅化引擎 (pdftoppm)").classes("font-medium")
                                with ui.element("span").classes("an-status-chip " + ("tone-source" if diag["pdftoppm"] else "tone-warn")):
                                    ui.element("span").classes("an-status-dot")
                                    ui.label("已就绪" if diag["pdftoppm"] else "未安装（仍可浏览文本与原 PDF）")
                            with ui.row().classes("an-list-row w-full justify-between items-center flex-nowrap text-xs"):
                                ui.label("OCR 光学识别引擎 (tesseract)").classes("font-medium")
                                with ui.element("span").classes("an-status-chip " + ("tone-source" if diag["tesseract"] else "tone-neutral")):
                                    ui.element("span").classes("an-status-dot")
                                    ui.label("已就绪" if diag["tesseract"] else "未安装（默认关闭）")
                            with ui.row().classes("an-list-row w-full justify-between items-center flex-nowrap text-xs"):
                                ui.label("外部模型凭据来源").classes("font-medium")
                                with ui.element("span").classes("an-status-chip " + ("tone-acquisition" if diag["api"].get("configured") else "tone-neutral")):
                                    ui.element("span").classes("an-status-dot")
                                    ui.label(str(diag["api"].get("source", "missing")))
                        json_view(diag["browser"], label="浏览器就绪详情（专家）")

                    defaults_map = presenter.defaults_sections()
                    with ui.element("div").classes("an-protocol-step flex flex-col gap-3 px-6 pb-6"):
                        with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                            ui.label("默认值分组保存（自动剥离任何付费授权与密钥字段）").classes("an-serif font-semibold text-base")
                            ui.button(
                                "保存此节默认设置",
                                icon="save",
                                on_click=action_guard(lambda: save_section()),
                            ).props("color=primary dense")
                        sec_sel = ui.select(
                            {
                                "acquisition": "获取默认参数 (acquisition)",
                                "workflow": "获取后处理工作流 (workflow)",
                                "naming": "科研命名模板 (naming)",
                                "research": "研究模型与预算上限 (research)",
                                "translation": "标题翻译选项 (translation)",
                            },
                            value="acquisition",
                            label="选择配置节",
                        ).props("outlined dense").classes("w-72")

                        sec_summary_col = ui.column().classes("w-full gap-0")

                        def _render_sec_summary(sec_name: str) -> None:
                            sec_summary_col.clear()
                            data = defaults_map.get(sec_name) or {}
                            with sec_summary_col:
                                for k, v in list(data.items())[:10]:
                                    with ui.row().classes("an-list-row w-full justify-between items-center gap-3 flex-nowrap text-xs"):
                                        ui.label(str(k)).classes("an-mono an-muted")
                                        val_str = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
                                        ui.label(val_str).classes("an-mono font-medium truncate max-w-[360px]")

                        _render_sec_summary("acquisition")

                        with ui.expansion("编辑本节配置 JSON（专家）", icon="data_object", value=False).classes(
                            "w-full border border-[var(--an-border-hairline)] rounded"
                        ):
                            json_box = ui.textarea(
                                "配置 JSON",
                                value=json.dumps(defaults_map["acquisition"], ensure_ascii=False, indent=2),
                            ).props("outlined dense rows=8").classes("w-full font-mono text-xs")

                        sec_sel.on_value_change(
                            lambda e: (
                                json_box.set_value(
                                    json.dumps(defaults_map.get(e.value) or {}, ensure_ascii=False, indent=2)
                                ),
                                _render_sec_summary(e.value),
                            )
                        )

                        def save_section():
                            parsed = json.loads(json_box.value or "{}")
                            if not isinstance(parsed, dict):
                                raise ValueError("默认设置必须是 JSON 对象。")
                            presenter.save_defaults_section(sec_sel.value, parsed)
                            defaults_map[sec_sel.value] = parsed
                            _render_sec_summary(sec_sel.value)
                            ui.notify(f"已安全保存 {sec_sel.value} 默认设置", type="positive")

                # ==================== TAB 2: API SETTINGS ====================
                with ui.tab_panel(t_api).classes("p-6 flex flex-col gap-3"):
                    ui.label("外部模型 API 配置（绝不回显已有密钥，打开页面不发起外网请求）").classes(
                        "an-serif font-semibold text-base"
                    )
                    if api_state["locked"]:
                        ui.label(
                            "检测到存在运行中任务或存储切换尚未完成，已安全锁定 API 配置修改。"
                        ).classes("an-warn-banner w-full text-xs")

                    ui.label(
                        f"当前密钥来源：{api_state.get('source', 'missing')} · 已配置：{'是' if api_state.get('configured') else '否'}"
                    ).classes("text-xs an-muted")

                    base_url_in = ui.input(
                        "官方服务地址 (Base URL)",
                        value=str(api_state.get("base_url") or ""),
                    ).props("outlined dense").classes("w-full")
                    key_in = ui.input(
                        "新 API 密钥（留空可沿用当前环境变量/凭据）",
                        password=True,
                        password_toggle_button=True,
                    ).props("outlined dense").classes("w-full")
                    persist_cb = ui.checkbox(
                        "持久化保存到本机 Windows 凭据管理器（取消勾选则仅当前会话有效）",
                        value=False,
                    ).props("dense")

                    def save_api():
                        presenter.save_api(
                            base_url=base_url_in.value or "",
                            api_key=key_in.value or "",
                            persist=bool(persist_cb.value),
                        )
                        key_in.set_value("")
                        ui.notify("API 配置已保存（输入框已安全清空）", type="positive")

                    def check_conn():
                        res = presenter.check_api_connection(
                            base_url=base_url_in.value or None,
                            api_key=key_in.value or "",
                        )
                        ui.notify(
                            f"连接检查成功：模型列表已验证（{len(res.get('models') or [])} 项）",
                            type="positive",
                        )

                    with ui.row().classes("gap-2 pt-2"):
                        save_btn = ui.button(
                            "保存 API 配置",
                            icon="save",
                            on_click=action_guard(save_api),
                        ).props("color=primary")
                        if api_state["locked"]:
                            save_btn.disable()
                        ui.button(
                            "检查连接（仅列模型，不发论文）",
                            icon="wifi_tethering",
                            on_click=action_guard(check_conn),
                        ).props("outline")

                # ==================== TAB 3: STORAGE MIGRATION ====================
                with ui.tab_panel(t_stor).classes("p-6 flex flex-col gap-4"):
                    ui.label("三类物理目录与安全跨盘迁移").classes("an-serif font-semibold text-base")
                    ui.label(
                        "禁止目录嵌套、重叠、符号链接或重解析点；迁移期间逐文件校验 SHA-256 并保留原件，触发后工作台进入等待重启锁定状态。"
                    ).classes("an-info-banner w-full text-xs")

                    for kind, label_txt in (
                        ("library", "文献库根目录 (library)"),
                        ("library_state", "独立索引目录 (library_state)"),
                        ("workspace", "工作区草稿与任务目录 (workspace)"),
                    ):
                        with ui.element("div").classes("an-list-row w-full flex-col gap-2 py-3"):
                            ui.label(f"{label_txt}：当前 {stor_state['paths'].get(kind, '')}").classes(
                                "text-xs font-semibold break-all an-mono"
                            )
                            dest_in = ui.input("新目录完整绝对路径").props("outlined dense").classes("w-full")
                            mig_cb = ui.checkbox("迁移并逐文件核验已有数据（推荐）", value=True).props("dense")
                            btn = ui.button(
                                f"切换并应用 {kind}",
                                icon="drive_file_move",
                                on_click=action_guard(
                                    lambda k=kind, di=dest_in, mc=mig_cb: (
                                        presenter.change_storage(
                                            k, di.value or "", migrate=bool(mc.value)
                                        ),
                                        ui.notify("存储路径切换已受理，请按提示重启工作台。", type="warning"),
                                        ui.navigate.to("/"),
                                    )
                                ),
                            ).props("outline dense color=primary")
                            if stor_state["busy"] or stor_state["restart_required"]:
                                btn.disable()

                # ==================== TAB 4: UI PREFERENCES ====================
                with ui.tab_panel(t_ui).classes("p-6 flex flex-col gap-3"):
                    ui.label("文献列表行高密度与双语标题显示偏好").classes("an-serif font-semibold text-base")
                    t_mode = ui.select(
                        {
                            "bilingual": "双语（中文译名 + 原题，推荐）",
                            "zh": "优先显示中文译名",
                            "original": "仅显示原题",
                            "custom": "优先显示自定义名",
                        },
                        value=ui_prefs["title_mode"],
                        label="默认标题显示模式",
                    ).props("outlined dense").classes("w-72")
                    r_height = ui.select(
                        ui_prefs["row_height_options"],
                        value=ui_prefs["row_height"],
                        label="表格行高密度",
                    ).props("outlined dense").classes("w-72")

                    def save_ui():
                        presenter.save_ui_preferences(
                            title_mode=t_mode.value,
                            row_height=r_height.value,
                        )
                        ui.notify("已保存界面显示偏好（刷新页面或切换路由生效）", type="positive")

                    ui.button(
                        "保存界面偏好",
                        icon="check",
                        on_click=action_guard(save_ui),
                    ).props("color=primary")
