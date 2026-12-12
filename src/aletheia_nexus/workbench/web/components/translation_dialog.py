"""Batch & offline single-paper Chinese title translation dialog."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from typing import Any

from aletheia_nexus.workbench.web.presenters.translation_presenter import (
    TranslationPresenter,
    _est_count,
)

from .action_guard import action_guard


def open_translation_dialog(
    ctx,
    selected_ids: list[str],
    *,
    selected_paper_count: int | None = None,
    on_done: Callable[[], Any] | None = None,
) -> None:
    """Open manual-title-protected batch translation or single-paper offline edit."""
    from nicegui import ui

    unique_ids = list(dict.fromkeys(selected_ids))
    if not unique_ids:
        raise ValueError("请先选定至少一篇文献。")

    presenter = TranslationPresenter(ctx)
    first_item = ctx.library.get(unique_ids[0]) or {}
    base_opts = deepcopy(ctx.settings.get("translation") or {})
    init_lang = str(base_opts.get("target_language") or "zh-CN")
    if init_lang not in {"zh-CN", "zh-TW"}:
        init_lang = "zh-CN"

    header_scope = (
        f"已选 {selected_paper_count} 篇 · {len(unique_ids)} 条来源"
        if selected_paper_count is not None and selected_paper_count != len(unique_ids)
        else f"已选 {len(unique_ids)} 篇"
    )

    dialog_state: dict[str, Any] = {
        "force": False,
        "override_manual": False,
        "target_language": init_lang,
        "analysis": None,
    }

    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[780px] max-w-[96vw] p-5 gap-3"),
    ):
        with ui.row().classes("w-full items-center justify-between gap-2"):
            ui.label(f"中文标题管理与批译（{header_scope}）").classes(
                "text-lg font-bold"
            )
            ui.button(icon="close", on_click=dialog.close).props(
                "flat round dense size=sm"
            )
        ui.label(
            "人工确认或手填的中文标题默认始终受保护；批量补译默认仅处理待补中文标题的英文原题，且调用模型前必须明确勾选付费授权。"
        ).classes("an-info-banner w-full text-xs")

        # Offline single-paper manual edit section (works without any API budget)
        with ui.element("div").classes("an-inset-panel w-full flex flex-col gap-2"):
            ui.label(
                f"离线单篇人工编辑/确认（不调用模型 · {first_item.get('title') or unique_ids[0]}）"
            ).classes("font-semibold text-xs")
            manual_title = (
                ui.input("中文标题", value=str(first_item.get("title_zh") or ""))
                .props("outlined dense")
                .classes("w-full")
            )
            manual_confirm = ui.checkbox(
                "标记为“人工已确认译名”（后续批译默认跳过保护）",
                value=bool(
                    (first_item.get("translation") or {}).get(
                        "confirmed", bool(first_item.get("title_zh"))
                    )
                ),
            ).props("dense")

            def _save_manual_single() -> None:
                clean_title = (manual_title.value or "").strip()
                presenter.save_single_manual(
                    unique_ids[0],
                    clean_title,
                    confirmed=bool(manual_confirm.value) if clean_title else False,
                )
                ui.notify(
                    "已离线保存并保护中文标题" if clean_title else "已清空人工中文标题",
                    type="positive",
                )
                dialog.close()
                if on_done:
                    on_done()

            ui.button(
                "保存此篇人工中文标题",
                icon="save",
                on_click=action_guard(_save_manual_single),
            ).props("outline dense color=primary")

        # Batch remote translation section
        with ui.element("div").classes("an-inset-panel w-full flex flex-col gap-2.5"):
            with ui.row().classes(
                "w-full items-center justify-between gap-2 flex-wrap"
            ):
                ui.label("批量调用模型补全中文标题").classes("font-semibold text-xs")
                target_lang_sel = (
                    ui.select(
                        {"zh-CN": "简体中文（zh-CN）", "zh-TW": "繁体中文（zh-TW）"},
                        value=init_lang,
                        label="目标语言",
                    )
                    .props("outlined dense")
                    .classes("w-48")
                )

            force_cb = ui.checkbox(
                "忽略缓存，重新翻译已有机器译名",
                value=False,
            ).props("dense")
            override_manual_cb = ui.checkbox(
                "同时允许覆盖已有人工译名",
                value=False,
            ).props("dense")

            summary_box = ui.column().classes("w-full gap-1.5")

            consent_cb = ui.checkbox(
                "我明确授权本次对未缓存英文原题调用外部模型翻译并承担相应费用",
                value=False,
            ).props("dense")

            submit_btn = ui.button(
                "提交批量标题翻译任务",
                icon="translate",
            ).props("color=primary dense")

        def current_options() -> dict[str, Any]:
            opts = deepcopy(base_opts)
            opts["target_language"] = str(dialog_state["target_language"] or "zh-CN")
            return opts

        def recompute(*, reset_consent: bool) -> None:
            if reset_consent:
                consent_cb.value = False
            analysis = presenter.estimate_batch(
                unique_ids,
                force=bool(dialog_state["force"]),
                override_manual=bool(dialog_state["override_manual"]),
                options=current_options(),
            )
            dialog_state["analysis"] = analysis
            est = analysis["estimate"]
            eligible_cnt = len(analysis["eligible_ids"])
            pending_cnt = _est_count(est.get("pending"))
            cached_cnt = _est_count(est.get("cached"))
            protected_cnt = len(analysis["protected_ids"])
            manual_override_cnt = len(analysis["manual_override_ids"])
            skipped_machine_cnt = len(analysis["has_machine_ids"])
            skipped_zh_cnt = len(analysis["skipped_chinese_ids"])
            skipped_missing_cnt = len(analysis["skipped_missing_ids"])
            planned_calls = int(est.get("planned_calls") or 0)
            max_calls = est.get("max_calls")
            max_cost = est.get("max_cost")
            currency = est.get("currency") or "CNY"

            summary_box.clear()
            with summary_box:
                ui.label(
                    f"本次范围：计划处理 {eligible_cnt} 条 · "
                    f"待调模型 {pending_cnt} 条 · 本地命中有效缓存 {cached_cnt} 条 · "
                    f"预计请求 {planned_calls} 次（上限 {max_calls} 次 / {max_cost} {currency}）"
                ).classes("text-xs font-medium")
                ui.label(
                    f"跳过统计：受人工保护 {protected_cnt} 条 · "
                    f"已有机器译名 {skipped_machine_cnt} 条 · "
                    f"中文原题 {skipped_zh_cnt} 条 · 原题缺失 {skipped_missing_cnt} 条"
                ).classes("text-xs an-muted")
                if manual_override_cnt > 0:
                    ui.label(
                        f"覆盖提示：本次已显式开启覆盖人工译名，将包含 {manual_override_cnt} 条已有人工译名；若执行期间有新的人工编辑，仍自动保留最新人工编辑。"
                    ).classes("an-warn-banner w-full text-xs")
                if eligible_cnt == 0:
                    ui.label(
                        "所选文献当前均已有有效中文标题（或无需英译中）。默认保护已有译名，不会自动开启覆盖；如需重译已有机器译名或覆盖人工译名，请手动勾选上方对应开关以实时重新估算。"
                    ).classes("an-warn-banner w-full text-xs")
                elif pending_cnt == 0:
                    ui.label(
                        "全部目标标题均命中本地有效中文缓存，本次预计 0 次模型调用、0 费用。"
                    ).classes("text-xs text-emerald-700 font-medium")

            if eligible_cnt == 0:
                submit_btn.disable()
            else:
                submit_btn.enable()

        def on_policy_change(_e=None) -> None:
            dialog_state["force"] = bool(force_cb.value)
            dialog_state["override_manual"] = bool(override_manual_cb.value)
            dialog_state["target_language"] = str(target_lang_sel.value or "zh-CN")
            recompute(reset_consent=True)

        force_cb.on_value_change(action_guard(on_policy_change))
        override_manual_cb.on_value_change(action_guard(on_policy_change))
        target_lang_sel.on_value_change(action_guard(on_policy_change))

        def do_submit() -> None:
            presenter.submit_batch(
                unique_ids,
                consent=bool(consent_cb.value),
                force=bool(dialog_state["force"]),
                override_manual=bool(dialog_state["override_manual"]),
                options=current_options(),
            )
            ui.notify("已提交批量标题翻译任务", type="positive")
            dialog.close()
            if on_done:
                on_done()

        submit_btn.on_click(action_guard(do_submit))
        recompute(reset_consent=False)

        with ui.row().classes("w-full justify-end"):
            ui.button("关闭", on_click=dialog.close).props("flat")

    dialog.open()
