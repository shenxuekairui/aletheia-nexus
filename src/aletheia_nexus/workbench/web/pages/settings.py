"""Comfortable /settings page: natural Chinese controls, API credentials, storage & readiness."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from typing import Any

from aletheia_nexus.workbench.web.components.action_guard import action_guard, json_view
from aletheia_nexus.workbench.web.presenters.settings_presenter import SettingsPresenter

_TEMPLATE_OPTIONS = {
    "{title_original}": "保留原题命名",
    "{title_zh}": "按中文译名命名（缺译名回退原题）",
    "{year}-{title_zh}": "年份-中文译名",
    "{year}-{journal}-{title_zh}": "年份-期刊-中文译名",
    "{first_author}-{year}-{title_zh}": "第一作者-年份-中文译名",
}

# Field descriptor: (key, label, hint, kind, extra, advanced)
_SECTION_FIELDS: dict[str, list[tuple[str, str, str, str, dict[str, Any], bool]]] = {
    "acquisition": [
        (
            "include_si",
            "默认同步获取补充材料 (SI)",
            "获取论文正文时，自动发现并下载附带的 Supporting Information。",
            "bool",
            {"default": True},
            False,
        ),
        (
            "browser_enabled",
            "允许启动 AN 受控浏览器",
            "遇到期刊付费墙或机构认证时弹出受控浏览器，便于你完成验证后继续。",
            "bool",
            {"default": True},
            False,
        ),
        (
            "public_only",
            "默认仅使用公开免费渠道",
            "开启后仅查询开放获取来源，不主动启动本地浏览器窗口。",
            "bool",
            {"default": False},
            False,
        ),
        (
            "auto_metadata",
            "自动补全期刊与年份等元数据",
            "导入或获取论文后自动校验并补齐期刊、发表年份与作者信息。",
            "bool",
            {"default": True},
            False,
        ),
        (
            "auto_resume_interaction",
            "人工验证完成后自动继续",
            "检测到你在受控浏览器完成登录后，自动恢复并继续后续下载队列。",
            "bool",
            {"default": True},
            False,
        ),
        (
            "browser.executable_path",
            "自定义本地浏览器程序路径（可选）",
            "留空自动检测本机 Edge/Chrome 或 AN 便携浏览器；如需指定，请填写完整程序路径（禁止符号链接或目录联接）。",
            "str",
            {
                "default": "",
                "placeholder": "例如：C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
            },
            False,
        ),
        (
            "max_si_files",
            "每篇最多获取 SI 文件数",
            "限制单篇论文附带下载的补充材料文件数量上限（默认 20 份）。",
            "int",
            {"default": 20, "min": 0, "max": 100},
            True,
        ),
        (
            "si_max_bytes",
            "单个 SI 文件体积上限 (MiB)",
            "超过此大小的超大附件将自动跳过并记录，防止占满磁盘（默认 100 MiB）。",
            "mib",
            {"default": 100, "min": 1, "max": 2048},
            True,
        ),
        (
            "interaction_timeout",
            "人工验证等待超时（秒）",
            "填 0 表示持续等待直到你完成验证；填写正数则超时后自动跳过该篇。",
            "int",
            {"default": 0, "min": 0, "max": 3600},
            True,
        ),
        (
            "bulk_interval",
            "批量获取请求间隔（秒）",
            "连续批量下载时每篇之间的礼貌等待时间，降低被出版商限流风险。",
            "float",
            {"default": 1.0, "min": 0.0, "max": 30.0, "step": 0.5},
            True,
        ),
        (
            "timeout",
            "单次网络请求超时（秒）",
            "单个页面或文件请求的最长等待时间（默认 30 秒）。",
            "float",
            {"default": 30.0, "min": 5.0, "max": 300.0, "step": 5.0},
            True,
        ),
        (
            "max_route_attempts",
            "来源路线最大尝试次数",
            "单篇论文最多尝试的可用下载通道总数。",
            "int",
            {"default": 16, "min": 1, "max": 64},
            True,
        ),
        (
            "max_file_attempts",
            "单文件下载最大重试次数",
            "候选 PDF 或 SI 链接失败后的最大重试上限。",
            "int",
            {"default": 24, "min": 1, "max": 64},
            True,
        ),
        (
            "auto_official_api",
            "优先尝试出版商官方接口",
            "在配置有对应官方接口凭据时优先走官方 API 通道。",
            "bool",
            {"default": False},
            True,
        ),
    ],
    "workflow": [
        (
            "auto_parse",
            "入库后自动本地解析（零费用）",
            "论文入库后自动提取全文文本与页码索引，随时可直接检索和对照。",
            "bool",
            {"default": True},
            False,
        ),
        (
            "template",
            "默认文件命名格式",
            "新入库 PDF 与共享 SI 附件默认使用的命名模板。",
            "select",
            {"default": "{year}-{journal}-{title_zh}", "options": _TEMPLATE_OPTIONS},
            False,
        ),
        (
            "folder",
            "默认归入分类目录",
            "留空则直接放入文献库根目录，例如填写“电化学/催化”。",
            "str",
            {"default": "", "placeholder": "例如：电化学/催化"},
            False,
        ),
    ],
    "naming": [
        (
            "template",
            "科研命名默认模板",
            "批量规范重命名文献及配套附件时优先采用的格式模板。",
            "select",
            {"default": "{year}-{journal}-{title_zh}", "options": _TEMPLATE_OPTIONS},
            False,
        ),
    ],
    "research": [
        (
            "include_si",
            "研究任务默认纳入补充材料 (SI)",
            "同时阅读已绑定且通过校验的 SI PDF、Excel (.xlsx) 与 CSV/TSV 原始数据表，精确关联页码与工作表单元格。",
            "bool",
            {"default": True},
            False,
        ),
        (
            "mode",
            "默认执行方式",
            "决定新建研究任务时的初始模式；调用外部模型前每次仍需人工授权。",
            "select",
            {
                "default": "local",
                "options": {
                    "local": "本地规则提取（零费用）",
                    "parsed": "AI 深度文本分析（调用外部模型）",
                    "hybrid": "AI 图文混合分析（解析文本 + 关键原页图）",
                },
            },
            False,
        ),
        (
            "extraction_strategy",
            "默认证据阅读策略",
            "推荐“先定位原文证据再汇总”，能显著提高跨页引用与溯源准确度。",
            "select",
            {
                "default": "source_first",
                "options": {
                    "source_first": "先定位原文证据再汇总（推荐）",
                    "direct": "直接按目标提取",
                },
            },
            False,
        ),
        (
            "context_pages",
            "默认上下文扩展页数",
            "命中关键段落时额外读取前后几页作为实验条件背景。",
            "int",
            {"default": 1, "min": 0, "max": 5},
            False,
        ),
    ],
    "translation": [
        (
            "max_cost",
            "单次批量翻译默认费用上限 (CNY)",
            "达到金额上限后自动停止后续翻译，防止意外超出预算。",
            "float",
            {"default": 0.50, "min": 0.01, "max": 50.0, "step": 0.1},
            False,
        ),
    ],
}


def render_settings_page(app_ctx, query_params=None) -> None:
    """Render 4-tab Settings page with plain-Chinese controls and diagnostics."""
    from nicegui import ui

    ctx = app_ctx.lease
    presenter = SettingsPresenter(ctx, files=app_ctx.files)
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
                ui.label("工作台设置与环境诊断").classes("an-page-title")
                ui.label(
                    "按习惯调整默认获取、解析与界面显示偏好；所有设置均安全保存在本地，不会自动触发付费请求。"
                ).classes("an-muted text-xs")
            with ui.row().classes("items-center gap-2 flex-wrap"):
                ui.button(
                    "检查新版本",
                    icon="update",
                    on_click=action_guard(lambda: _open_release_check_dialog()),
                ).props("outline dense")
                ui.button(
                    "导出脱敏诊断包 (.zip)",
                    icon="medical_information",
                    on_click=action_guard(lambda: _open_diagnostics_export_dialog()),
                ).props("outline dense")

        async def _open_release_check_dialog() -> None:
            info = await asyncio.to_thread(presenter.check_for_updates)
            with (
                ui.dialog() as rel_dlg,
                ui.card().classes("an-modal-card w-[480px] max-w-[95vw] p-5 gap-3"),
            ):
                ui.label("版本更新检查").classes("text-lg font-bold")
                ui.label(
                    "仅向 GitHub Releases 查询公开版本号，不上传任何本地文献、路径或设置信息。"
                ).classes("an-info-banner w-full text-xs")
                with ui.element("div").classes(
                    "an-inset-panel w-full flex flex-col gap-1 text-xs"
                ):
                    ui.label(f"当前版本：{info.get('current_version', '—')}").classes(
                        "font-semibold an-mono"
                    )
                    if info.get("latest_version"):
                        ui.label(f"远端最新：v{info['latest_version']}").classes(
                            "an-muted an-mono"
                        )
                    ui.label(str(info.get("message") or "")).classes("text-xs")
                with ui.row().classes("w-full items-center justify-end gap-2 pt-1"):
                    ui.button("关闭", on_click=rel_dlg.close).props("flat")
                    ui.link(
                        "打开 GitHub Releases",
                        str(info.get("release_url") or ""),
                        new_tab=True,
                    ).classes(
                        "an-btn-soft-primary px-3 py-1.5 rounded-lg text-xs font-semibold no-underline"
                    )
            rel_dlg.open()

        def _open_diagnostics_export_dialog() -> None:
            exported = presenter.export_diagnostics(files=app_ctx.files)
            manifest = exported.get("manifest") or {}
            with (
                ui.dialog() as diag_dlg,
                ui.card().classes("an-modal-card w-[560px] max-w-[95vw] p-5 gap-3"),
            ):
                ui.label("已生成脱敏诊断包 (.zip)").classes("text-lg font-bold")
                ui.label(
                    "本诊断包已自动剥离或脱敏以下敏感内容，可安全用于故障排查："
                ).classes("an-info-banner w-full text-xs")
                with ui.column().classes("w-full gap-1 pl-2"):
                    for item in exported.get("redacted_items") or []:
                        ui.label(f"• {item}").classes("text-xs an-muted")
                with ui.element("div").classes(
                    "an-inset-panel w-full flex flex-col gap-1 text-xs"
                ):
                    ui.label(
                        f"文件名：{exported['filename']}（{exported['size_bytes']} 字节）"
                    ).classes("font-semibold an-mono")
                    ui.label(
                        f"清单格式：{manifest.get('schema', '—')} · 平台：{manifest.get('platform', '—')} · 失败任务数：{manifest.get('failed_task_count', 0)}"
                    ).classes("an-muted")
                    ui.label(
                        f"包含条目：{', '.join(exported.get('entries') or [])}"
                    ).classes("an-muted break-all")
                with ui.row().classes("w-full items-center justify-end gap-2 pt-1"):
                    ui.button("关闭", on_click=diag_dlg.close).props("flat")
                    ui.link(
                        "下载脱敏诊断包 (.zip)",
                        exported["download_url"],
                        new_tab=True,
                    ).classes(
                        "an-btn-soft-primary px-3 py-1.5 rounded-lg text-xs font-semibold no-underline"
                    )
            diag_dlg.open()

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
                ui.label("配置目录").classes("an-tree-heading")
                for sec_key, sec_label in (
                    ("defaults", "默认参数与环境诊断"),
                    ("api", "API 密钥管理"),
                    ("storage", "三类目录与迁移"),
                    ("ui", "界面密度与显示"),
                ):
                    btn = (
                        ui.button(
                            sec_label, on_click=lambda k=sec_key: _switch_section(k)
                        )
                        .props("flat no-caps align=left")
                        .classes(
                            "an-filter-item"
                            + (" is-selected" if sec_key == init_tab else "")
                        )
                    )
                    nav_btns[sec_key] = btn

            panel_target = tab_objs[init_tab]
            with ui.tab_panels(tabs, value=panel_target).classes(
                "an-reading-sheet w-full p-0"
            ) as panels:
                # ==================== TAB 1: DEFAULTS & DIAGNOSTICS ====================
                with ui.tab_panel(t_def).classes("p-0 flex flex-col"):
                    with ui.element("div").classes(
                        "an-protocol-step flex flex-col gap-3 px-6"
                    ):
                        ui.label(
                            "本地运行环境诊断（仅读取本机依赖，无外网请求）"
                        ).classes("an-section-title")
                        with ui.element("div").classes("an-env-grid w-full"):
                            with ui.element("div").classes("an-env-card"):
                                with ui.row().classes(
                                    "w-full items-center justify-between gap-2"
                                ):
                                    ui.label("PDF 光栅化引擎").classes(
                                        "text-[13px] font-semibold"
                                    )
                                    with ui.element("span").classes(
                                        "an-status-chip shrink-0 "
                                        + (
                                            "tone-source"
                                            if diag["pdftoppm"]
                                            else "tone-warn"
                                        )
                                    ):
                                        ui.element("span").classes("an-status-dot")
                                        ui.label(
                                            "已就绪" if diag["pdftoppm"] else "未安装"
                                        )
                                ui.label(
                                    "pdftoppm · 用于渲染高清原页图像；未安装仍可浏览文本与原 PDF。"
                                ).classes("an-field-hint")

                            with ui.element("div").classes("an-env-card"):
                                with ui.row().classes(
                                    "w-full items-center justify-between gap-2"
                                ):
                                    ui.label("OCR 光学识别").classes(
                                        "text-[13px] font-semibold"
                                    )
                                    with ui.element("span").classes(
                                        "an-status-chip shrink-0 "
                                        + (
                                            "tone-source"
                                            if diag["tesseract"]
                                            else "tone-neutral"
                                        )
                                    ):
                                        ui.element("span").classes("an-status-dot")
                                        ui.label(
                                            "已就绪"
                                            if diag["tesseract"]
                                            else "默认关闭"
                                        )
                                ui.label(
                                    "tesseract · 仅扫描版图片 PDF 需要，电子版学术文献无需安装。"
                                ).classes("an-field-hint")

                            with ui.element("div").classes("an-env-card"):
                                with ui.row().classes(
                                    "w-full items-center justify-between gap-2"
                                ):
                                    ui.label("外部模型凭据").classes(
                                        "text-[13px] font-semibold"
                                    )
                                    with ui.element("span").classes(
                                        "an-status-chip shrink-0 "
                                        + (
                                            "tone-acquisition"
                                            if diag["api"].get("configured")
                                            else "tone-neutral"
                                        )
                                    ):
                                        ui.element("span").classes("an-status-dot")
                                        ui.label(
                                            str(diag["api"].get("source", "missing"))
                                        )
                                ui.label(
                                    "仅在每次任务中你明确勾选授权后，才会读取并使用该凭据。"
                                ).classes("an-field-hint")

                            br_info = diag["browser"]
                            br_tone_map = {
                                "ok": "tone-source",
                                "warn": "tone-warn",
                                "danger": "tone-danger",
                                "neutral": "tone-neutral",
                            }
                            br_chip_tone = br_tone_map.get(
                                str(br_info.get("tone") or "neutral"),
                                "tone-neutral",
                            )
                            with ui.element("div").classes("an-env-card"):
                                with ui.row().classes(
                                    "w-full items-center justify-between gap-2"
                                ):
                                    ui.label("受控浏览器运行环境").classes(
                                        "text-[13px] font-semibold"
                                    )
                                    with ui.element("span").classes(
                                        f"an-status-chip shrink-0 {br_chip_tone}"
                                    ):
                                        ui.element("span").classes("an-status-dot")
                                        ui.label(
                                            str(
                                                br_info.get("status_label")
                                                or "未知状态"
                                            )
                                        )
                                ui.label(str(br_info.get("message") or "")).classes(
                                    "an-field-hint"
                                )
                                if br_info.get("detected_executable"):
                                    ui.label(
                                        f"检测到可用浏览器：{br_info['detected_executable']}"
                                    ).classes("text-[11px] an-mono an-muted break-all")
                                for step_text in br_info.get("actions") or []:
                                    ui.label(str(step_text)).classes(
                                        "text-[11px] an-muted leading-snug"
                                    )
                        json_view(diag["browser"], label="浏览器就绪详情（专家）")

                    defaults_map = presenter.defaults_sections()
                    edit_state: dict[str, Any] = {
                        "section": "acquisition",
                        "payload": deepcopy(defaults_map.get("acquisition") or {}),
                    }

                    with ui.element("div").classes(
                        "an-protocol-step flex flex-col gap-3 px-6 pb-6"
                    ):
                        with ui.row().classes(
                            "w-full items-center justify-between gap-3 flex-wrap"
                        ):
                            with ui.column().classes("gap-0.5"):
                                ui.label("工作流默认习惯设置").classes(
                                    "an-section-title"
                                )
                                ui.label(
                                    "按下方分类切换调整常用默认值，自动过滤并保护任何敏感密钥字段。"
                                ).classes("an-field-hint")
                            ui.button(
                                "保存此节默认设置",
                                icon="save",
                                on_click=action_guard(lambda: save_section()),
                            ).props("color=primary dense")

                        sec_sel = (
                            ui.select(
                                {
                                    "acquisition": "论文获取习惯",
                                    "workflow": "入库后处理与命名",
                                    "naming": "科研命名模板",
                                    "research": "AI 研究任务默认习惯",
                                    "translation": "标题翻译费用上限",
                                },
                                value="acquisition",
                                label="选择要调整的功能模块",
                            )
                            .props("outlined dense")
                            .classes("w-72")
                        )

                        controls_col = ui.column().classes("w-full gap-2")

                        with ui.expansion(
                            "开发者 / 编辑原始 JSON（高级）",
                            icon="data_object",
                            value=False,
                        ).classes("an-advanced-panel w-full mt-2"):
                            with ui.column().classes("w-full gap-1.5 p-3"):
                                ui.label(
                                    "适合批量粘贴配置字典；与上方中文表单实时双向保持结构完整。"
                                ).classes("an-field-hint")
                                json_box = (
                                    ui.textarea(
                                        "配置 JSON",
                                        value=json.dumps(
                                            edit_state["payload"],
                                            ensure_ascii=False,
                                            indent=2,
                                        ),
                                    )
                                    .props("outlined dense rows=8")
                                    .classes("w-full font-mono text-xs")
                                )

                        def _sync_json_box() -> None:
                            json_box.set_value(
                                json.dumps(
                                    edit_state["payload"], ensure_ascii=False, indent=2
                                )
                            )

                        def _get_field(
                            payload: dict[str, Any], key: str, default: Any = None
                        ) -> Any:
                            if "." not in key:
                                return payload.get(key, default)
                            cur: Any = payload
                            for part in key.split("."):
                                if not isinstance(cur, dict):
                                    return default
                                cur = cur.get(part)
                            return default if cur is None else cur

                        def _set_field(key: str, val: Any) -> None:
                            if "." not in key:
                                edit_state["payload"][key] = val
                            else:
                                parent_key, child_key = key.split(".", 1)
                                sub = edit_state["payload"].get(parent_key)
                                if not isinstance(sub, dict):
                                    sub = {}
                                    edit_state["payload"][parent_key] = sub
                                if key == "browser.executable_path":
                                    cleaned = str(val or "").strip()
                                    sub[child_key] = cleaned or None
                                else:
                                    sub[child_key] = val
                            _sync_json_box()

                        def _render_field_row(
                            desc: tuple[str, str, str, str, dict[str, Any], bool],
                        ) -> None:
                            key, label_txt, hint_txt, kind, extra, _adv = desc
                            payload = edit_state["payload"]
                            raw_val = _get_field(payload, key, extra.get("default"))

                            row_cls = "an-option-row w-full" + (
                                " items-center" if kind != "bool" else ""
                            )
                            with ui.element("div").classes(row_cls):
                                with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                    ui.label(label_txt).classes(
                                        "text-[13px] font-medium"
                                    )
                                    ui.label(hint_txt).classes("an-field-hint")

                                if kind == "bool":
                                    ui.checkbox(
                                        "",
                                        value=bool(raw_val),
                                        on_change=lambda e, k=key: _set_field(
                                            k, bool(e.value)
                                        ),
                                    ).props("dense")
                                elif kind == "mib":
                                    if (
                                        isinstance(raw_val, (int, float))
                                        and raw_val > 1024 * 10
                                    ):
                                        mib_val = max(1, round(raw_val / (1024 * 1024)))
                                    else:
                                        mib_val = int(
                                            raw_val or extra.get("default", 100)
                                        )
                                    ui.number(
                                        value=mib_val,
                                        min=extra.get("min", 1),
                                        max=extra.get("max", 2048),
                                        on_change=lambda e, k=key, d=extra.get("default", 100): (
                                            _set_field(
                                                k,
                                                max(1, int(e.value or d)) * 1024 * 1024,
                                            )
                                        ),
                                    ).props("outlined dense").classes("w-32 shrink-0")
                                elif kind == "int":
                                    ui.number(
                                        value=int(
                                            raw_val
                                            if raw_val is not None
                                            else extra.get("default", 0)
                                        ),
                                        min=extra.get("min", 0),
                                        max=extra.get("max", 3600),
                                        on_change=lambda e, k=key, d=extra.get("default", 0): (
                                            _set_field(
                                                k,
                                                int(
                                                    e.value
                                                    if e.value is not None
                                                    else d
                                                ),
                                            )
                                        ),
                                    ).props("outlined dense").classes("w-32 shrink-0")
                                elif kind == "float":
                                    ui.number(
                                        value=float(
                                            raw_val
                                            if raw_val is not None
                                            else extra.get("default", 0.0)
                                        ),
                                        min=extra.get("min", 0.0),
                                        max=extra.get("max", 300.0),
                                        step=extra.get("step", 0.5),
                                        on_change=lambda e, k=key, d=extra.get("default", 0.0): (
                                            _set_field(
                                                k,
                                                float(
                                                    e.value
                                                    if e.value is not None
                                                    else d
                                                ),
                                            )
                                        ),
                                    ).props("outlined dense").classes("w-32 shrink-0")
                                elif kind == "select":
                                    opts = dict(extra.get("options") or {})
                                    cur = str(raw_val or extra.get("default") or "")
                                    if key == "mode" and cur == "deepseek":
                                        cur = "parsed"
                                    if cur and cur not in opts:
                                        opts[cur] = cur
                                    ui.select(
                                        opts,
                                        value=cur,
                                        on_change=lambda e, k=key: _set_field(
                                            k, e.value
                                        ),
                                    ).props("outlined dense").classes("w-64 shrink-0")
                                else:
                                    ui.input(
                                        value=str(raw_val or ""),
                                        placeholder=str(extra.get("placeholder") or ""),
                                        on_change=lambda e, k=key: _set_field(
                                            k, e.value or ""
                                        ),
                                    ).props("outlined dense").classes("w-64 shrink-0")

                        def _render_controls(sec_name: str) -> None:
                            controls_col.clear()
                            fields = _SECTION_FIELDS.get(sec_name) or []
                            common_fields = [f for f in fields if not f[5]]
                            adv_fields = [f for f in fields if f[5]]
                            with controls_col:
                                with ui.column().classes("w-full gap-0"):
                                    for f in common_fields:
                                        _render_field_row(f)
                                if adv_fields:
                                    with ui.expansion(
                                        "更多底层网络与附件上限参数",
                                        icon="tune",
                                        value=False,
                                    ).classes("an-advanced-panel w-full mt-2"):
                                        with ui.column().classes(
                                            "w-full gap-0 px-4 pb-2"
                                        ):
                                            for f in adv_fields:
                                                _render_field_row(f)

                        _render_controls("acquisition")

                        def _normalize_section_payload(
                            sec_name: str, raw_payload: dict[str, Any]
                        ) -> dict[str, Any]:
                            payload = deepcopy(raw_payload or {})
                            if (
                                sec_name == "research"
                                and payload.get("mode") == "deepseek"
                            ):
                                payload["mode"] = "parsed"
                            return payload

                        def _on_section_switch(sec_name: str) -> None:
                            edit_state["section"] = sec_name
                            edit_state["payload"] = _normalize_section_payload(
                                sec_name, defaults_map.get(sec_name) or {}
                            )
                            _render_controls(sec_name)
                            _sync_json_box()

                        sec_sel.on_value_change(
                            lambda e: _on_section_switch(str(e.value or "acquisition"))
                        )

                        def save_section():
                            parsed = json.loads(json_box.value or "{}")
                            if not isinstance(parsed, dict):
                                raise ValueError("默认设置必须是 JSON 对象。")
                            presenter.save_defaults_section(sec_sel.value, parsed)
                            stored = ctx.settings.get(sec_sel.value) or parsed
                            defaults_map[sec_sel.value] = deepcopy(stored)
                            edit_state["payload"] = deepcopy(stored)
                            _render_controls(sec_sel.value)
                            _sync_json_box()
                            ui.notify(
                                f"已安全保存“{sec_sel.value}”默认设置", type="positive"
                            )

                # ==================== TAB 2: API SETTINGS ====================
                with ui.tab_panel(t_api).classes("p-6 flex flex-col gap-3"):
                    ui.label("外部模型 API 配置").classes("an-section-title")
                    ui.label(
                        "绝不回显已有密钥，打开页面也不会发起外网请求；仅在你主动触发外发研究或译名时使用。"
                    ).classes("an-field-hint -mt-1")
                    if api_state["locked"]:
                        ui.label(
                            "检测到存在运行中任务或存储切换尚未完成，已安全锁定 API 配置修改。"
                        ).classes("an-warn-banner w-full text-xs")

                    ui.label(
                        f"当前密钥来源：{api_state.get('source', 'missing')} · 已配置：{'是' if api_state.get('configured') else '否'}"
                    ).classes("text-xs an-muted")

                    base_url_in = (
                        ui.input(
                            "官方服务地址 (Base URL)",
                            value=str(api_state.get("base_url") or ""),
                        )
                        .props("outlined dense")
                        .classes("w-full")
                    )
                    ui.label(
                        "保持官方默认地址即可；如使用兼容网关可在此填写完整 HTTPS 地址。"
                    ).classes("an-field-hint -mt-2")
                    key_in = (
                        ui.input(
                            "新 API 密钥（留空可沿用当前环境变量/凭据）",
                            password=True,
                            password_toggle_button=True,
                        )
                        .props("outlined dense")
                        .classes("w-full")
                    )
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
                    ui.label("三类物理目录与安全跨盘迁移").classes("an-section-title")
                    ui.label(
                        "禁止目录嵌套、重叠、符号链接或重解析点；迁移期间逐文件校验 SHA-256 并保留原件，触发后工作台进入等待重启锁定状态。"
                    ).classes("an-info-banner w-full text-xs")

                    for kind, label_txt, desc_txt in (
                        (
                            "library",
                            "文献库根目录 (library)",
                            "存放你的正式论文 PDF、补充材料 SI 与分类目录。",
                        ),
                        (
                            "library_state_dir",
                            "独立索引目录 (library_state_dir)",
                            "保存全文解析段落、缩略页缓存与检索索引文件。",
                        ),
                        (
                            "workspace",
                            "工作区草稿与任务目录 (workspace)",
                            "保存临时草稿、下载日志与研究任务产出记录。",
                        ),
                    ):
                        with ui.element("div").classes("an-storage-card w-full"):
                            ui.label(label_txt).classes("text-sm font-semibold")
                            ui.label(
                                f"当前路径：{stor_state['paths'].get(kind, '')}"
                            ).classes("text-[11px] an-muted break-all an-mono")
                            ui.label(desc_txt).classes("an-field-hint")
                            dest_in = (
                                ui.input("新目录完整绝对路径")
                                .props("outlined dense")
                                .classes("w-full")
                            )
                            with ui.row().classes(
                                "w-full items-center justify-between gap-2 flex-wrap"
                            ):
                                mig_cb = ui.checkbox(
                                    "迁移并逐文件核验已有数据（推荐）", value=True
                                ).props("dense")
                                btn = ui.button(
                                    f"切换并应用 {kind}",
                                    icon="drive_file_move",
                                    on_click=action_guard(
                                        lambda k=kind, di=dest_in, mc=mig_cb: (
                                            presenter.change_storage(
                                                k,
                                                di.value or "",
                                                migrate=bool(mc.value),
                                            ),
                                            ui.notify(
                                                "存储路径切换已受理，请按提示重启工作台。",
                                                type="warning",
                                            ),
                                            # The SPA holds a lease on the previous library.
                                            # Re-enter via HTTP to render the storage lock page.
                                            app_ctx.hub.stop(),
                                            ui.run_javascript(
                                                "window.location.replace('/')"
                                            ),
                                        )
                                    ),
                                ).props("outline dense color=primary")
                            if stor_state["busy"] or stor_state["restart_required"]:
                                btn.disable()

                # ==================== TAB 4: UI PREFERENCES ====================
                with ui.tab_panel(t_ui).classes("p-6 flex flex-col gap-3"):
                    ui.label("文献列表行高密度与双语标题显示偏好").classes(
                        "an-section-title"
                    )
                    ui.label(
                        "调整文献库默认显示的标题语言格式以及表格行高紧凑度。"
                    ).classes("an-field-hint -mt-1")
                    t_mode = (
                        ui.select(
                            {
                                "bilingual": "双语（中文译名 + 原题，推荐）",
                                "zh": "优先显示中文译名",
                                "original": "仅显示原题",
                                "custom": "优先显示自定义名",
                            },
                            value=ui_prefs["title_mode"],
                            label="默认标题显示模式",
                        )
                        .props("outlined dense")
                        .classes("w-72")
                    )
                    r_height = (
                        ui.select(
                            ui_prefs["row_height_options"],
                            value=ui_prefs["row_height"],
                            label="表格行高密度",
                        )
                        .props("outlined dense")
                        .classes("w-72")
                    )

                    def save_ui():
                        presenter.save_ui_preferences(
                            title_mode=t_mode.value,
                            row_height=r_height.value,
                        )
                        ui.notify(
                            "已保存界面显示偏好（刷新页面或切换路由生效）",
                            type="positive",
                        )

                    ui.button(
                        "保存界面偏好",
                        icon="check",
                        on_click=action_guard(save_ui),
                    ).props("color=primary").classes("self-start mt-1")
