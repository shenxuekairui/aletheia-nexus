"""Immutable revision drawer/modal backed by workbench.revisions."""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from aletheia_nexus.processing.contracts import NATURE
from aletheia_nexus.processing.results import FIELD_STATUS, NATURE_LABELS
from aletheia_nexus.workbench.revisions import revised_field

from .action_guard import action_guard
from .status_chip import status_chip


def prepare_revision_submission(
    target_kind: str,
    target_key: str | int,
    original_item: dict[str, Any],
    *,
    field_name: str | None = None,
    field_type: str = "string",
    field_values: dict[str, Any] | None = None,
    raw_json_text: str | None = None,
    reason: str,
    author: str,
    authority: str = "human",
    confirm: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Validate and construct (target, replacement, safe_confirm) for WorkbenchResearch.revise."""
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValueError("请填写修订原因（用于不可变审计追溯）。")
    if authority not in {"human", "assistant"}:
        raise ValueError("修订来源必须为人工或 AI 辅助。")

    safe_confirm = (
        bool(confirm) if (authority == "human" and target_kind != "issue") else False
    )

    if raw_json_text is not None and raw_json_text.strip():
        replacement = json.loads(raw_json_text)
        if not isinstance(replacement, dict):
            raise ValueError("专家 JSON 替换内容必须是 JSON 对象。")
    elif target_kind == "record":
        if not field_name or field_values is None:
            raise ValueError("请选择要修订的字段。")
        replacement = deepcopy(original_item)
        fields = replacement.setdefault("fields", {})
        original_field = fields.get(field_name) or {}
        fields[field_name] = revised_field(original_field, field_type, field_values)
    else:
        replacement = deepcopy(original_item)
        if field_values:
            for key in (
                "text",
                "statement",
                "summary",
                "severity",
                "message",
                "status",
                "nature",
            ):
                if key in field_values and field_values[key] is not None:
                    replacement[key] = field_values[key]

    if target_kind == "record":
        target = {"record_id": str(target_key)}
    elif target_kind == "claim":
        target = {"claim_index": int(target_key)}
    elif target_kind == "issue":
        target = {"issue_index": int(target_key)}
    else:
        raise ValueError("未知修订目标类型。")
    return target, replacement, safe_confirm


def open_revision_dialog(
    ctx,
    result_path: str,
    *,
    target_kind: str,
    target_key: str | int,
    original_item: dict[str, Any],
    field_name: str | None = None,
    field_type: str = "string",
    on_saved: Callable[[dict[str, Any]], Any] | None = None,
) -> None:
    """Open immutable revision modal with not_reported clearing and confirm gating."""
    from nicegui import run, ui

    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[760px] max-w-[96vw] p-5 gap-3"),
    ):
        with ui.row().classes("w-full items-center justify-between"):
            ui.label(
                f"创建不可变修订版本（{target_kind}"
                + (f" · {field_name}" if field_name else "")
                + "）"
            ).classes("text-lg font-bold")
            status_chip("human", "human_revised")

        ui.label(
            "第 1 版原始结果永远保持不可变；每次保存都会生成带有原因、作者与来源标记的新派生版本。"
        ).classes("an-info-banner w-full text-xs")

        form_state: dict[str, Any] = {
            "authority": "human",
            "confirm": False,
            "use_raw": False,
        }

        authority_sel = ui.radio(
            {"human": "人工修订（human）", "assistant": "AI 辅助修订（assistant）"},
            value="human",
        ).props("inline dense")

        confirm_cb = ui.checkbox(
            "人工已核对原文并确认此条修订（仅限人工修订且非诊断项）",
            value=False,
        ).props("dense")

        def sync_confirm_gate():
            allow = form_state["authority"] == "human" and target_kind != "issue"
            if not allow:
                confirm_cb.set_value(False)
                confirm_cb.disable()
            else:
                confirm_cb.enable()

        authority_sel.on_value_change(
            lambda e: (form_state.update(authority=e.value), sync_confirm_gate())
        )
        sync_confirm_gate()

        orig_field = (
            (original_item.get("fields") or {}).get(field_name or "", {})
            if target_kind == "record"
            else original_item
        )
        status_sel = (
            ui.select(
                FIELD_STATUS,
                value=orig_field.get("status")
                if orig_field.get("status") in FIELD_STATUS
                else "reported",
                label="科学报告状态",
            )
            .props("outlined dense")
            .classes("w-full")
        )

        nature_options = {k: v for k, v in NATURE_LABELS.items() if k is not None}
        default_nature = (
            orig_field.get("nature")
            if orig_field.get("nature") in NATURE["enum"]
            else "reported"
        )
        nature_sel = (
            ui.select(
                nature_options,
                value=default_nature,
                label="证据性质",
            )
            .props("outlined dense")
            .classes("w-full")
        )

        init_val = orig_field.get("value")
        val_str = (
            "\n".join(str(x) for x in init_val)
            if isinstance(init_val, list)
            else ""
            if init_val is None
            else str(init_val)
        )
        value_input = (
            ui.textarea("修订值", value=val_str)
            .props("outlined dense rows=2")
            .classes("w-full")
        )
        raw_input = (
            ui.input(
                "原文拼写（raw_value）",
                value=str(orig_field.get("raw_value") or ""),
            )
            .props("outlined dense")
            .classes("w-full")
        )
        unit_input = (
            ui.input(
                "单位（可选）",
                value=str(orig_field.get("unit") or ""),
            )
            .props("outlined dense")
            .classes("w-full")
        )
        context_input = (
            ui.textarea(
                "上下文与说明（context）",
                value=str(orig_field.get("context") or ""),
            )
            .props("outlined dense rows=2")
            .classes("w-full")
        )

        def on_status_change(e):
            if e.value == "not_reported":
                value_input.set_value("")
                raw_input.set_value("")
                unit_input.set_value("")
                value_input.disable()
                raw_input.disable()
                unit_input.disable()
                nature_sel.disable()
            else:
                value_input.enable()
                raw_input.enable()
                unit_input.enable()
                nature_sel.enable()

        status_sel.on_value_change(on_status_change)
        if status_sel.value == "not_reported":
            on_status_change(type("E", (), {"value": "not_reported"})())

        if target_kind != "record":
            status_sel.set_visibility(False)
            nature_sel.set_visibility(False)
            raw_input.set_visibility(False)
            unit_input.set_visibility(False)
            value_input.set_value(
                str(
                    original_item.get("statement")
                    or original_item.get("text")
                    or original_item.get("message")
                    or json.dumps(original_item, ensure_ascii=False)
                )
            )
            context_input.set_visibility(False)

        with ui.row().classes("w-full gap-2"):
            author_input = (
                ui.input("修订者署名", value="研究者")
                .props("outlined dense")
                .classes("w-48")
            )
            reason_input = (
                ui.input("修订原因（必填）").props("outlined dense").classes("grow")
            )

        with ui.expansion(
            "专家 · 直接替换原始 JSON（高级）", icon="data_object"
        ).classes("w-full"):
            raw_json_editor = (
                ui.textarea(
                    value=json.dumps(original_item, ensure_ascii=False, indent=2)
                )
                .props("outlined dense rows=6")
                .classes("w-full font-mono text-xs")
            )
            use_raw_cb = ui.checkbox("使用下方 JSON 直接替换目标项", value=False).props(
                "dense"
            )

        async def submit():
            parsed_val: Any = value_input.value
            if (
                field_type == "number"
                and isinstance(parsed_val, str)
                and parsed_val.strip()
            ):
                parsed_val = float(parsed_val)
            elif (
                field_type == "integer"
                and isinstance(parsed_val, str)
                and parsed_val.strip()
            ):
                parsed_val = int(parsed_val)
            elif (
                field_type == "boolean"
                and isinstance(parsed_val, str)
                and parsed_val.strip()
            ):
                parsed_val = parsed_val.strip().lower()

            fvals = (
                {
                    "status": status_sel.value,
                    "value": parsed_val,
                    "raw_value": raw_input.value or "",
                    "unit": unit_input.value or "",
                    "nature": nature_sel.value,
                    "context": context_input.value or "",
                }
                if target_kind == "record"
                else {
                    "statement": value_input.value,
                    "text": value_input.value,
                    "message": value_input.value,
                }
                if not use_raw_cb.value
                else None
            )
            target, replacement, safe_confirm = prepare_revision_submission(
                target_kind,
                target_key,
                original_item,
                field_name=field_name,
                field_type=field_type,
                field_values=fvals,
                raw_json_text=raw_json_editor.value if use_raw_cb.value else None,
                reason=reason_input.value or "",
                author=author_input.value or "研究者",
                authority=form_state["authority"],
                confirm=bool(confirm_cb.value),
            )
            saved = await run.io_bound(
                lambda: ctx.research.revise(
                    result_path,
                    target,
                    replacement,
                    reason=reason_input.value.strip(),
                    author=(author_input.value or "").strip() or "研究者",
                    confirm=safe_confirm,
                    human=(form_state["authority"] == "human"),
                    authority=form_state["authority"],
                )
            )
            dialog.close()
            ui.notify("已保存新的不可变修订版本", type="positive")
            if on_saved is not None:
                res = on_saved(saved)
                if hasattr(res, "__await__"):
                    await res

        with ui.row().classes("w-full justify-end gap-2 mt-2"):
            ui.button("取消", on_click=dialog.close).props("flat")
            ui.button(
                "保存新修订版本",
                icon="save",
                on_click=action_guard(submit),
            ).props("color=primary")

    dialog.open()
