"""Read-only Tabular Source Inspector for XLSX/CSV/TSV SI cell provenance (T10)."""

from __future__ import annotations

import re
from typing import Any

from aletheia_nexus.processing.results import (
    _split_tabular_rhs,
    _tabular_literal_matches,
)

from .action_guard import json_view

_COORD_RE = re.compile(r"^([A-Z]+)([1-9][0-9]*)$")
_QUOTE_REF_RE = re.compile(
    r"(?:^|[\s(:：])(?:[^\s!|]+!)?(?P<sheet>[^!\n|=]+?)!(?P<cell>[A-Z]+[1-9][0-9]*)(?:\s*=\s*(?P<rhs>.+))?"
)


def _extract_quote_claim(
    quote: str | None,
) -> tuple[str | None, str | None, str | None, bool]:
    """Extract (quoted_literal, quoted_formula, quoted_cache, has_rhs) from citation quote."""
    if not isinstance(quote, str) or not quote.strip():
        return None, None, None, False
    matched = _QUOTE_REF_RE.search(quote)
    if matched is None or matched.group("rhs") is None:
        return None, None, None, False
    lit, formula, cache = _split_tabular_rhs(matched.group("rhs"))
    return lit, formula, cache, True


def _col_index(col: str) -> int:
    val = 0
    for ch in col.upper():
        if "A" <= ch <= "Z":
            val = val * 26 + (ord(ch) - 64)
    return val


def _extract_target_sheet_cell(
    citation: dict[str, Any] | None, locator_info: dict[str, Any]
) -> tuple[str | None, str | None]:
    cit = (
        citation if isinstance(citation, dict) else (locator_info.get("citation") or {})
    )
    sheet = cit.get("sheet")
    cell = cit.get("cell")
    if not sheet and isinstance(cit.get("cell_ref"), str) and "!" in cit["cell_ref"]:
        sheet, cell = cit["cell_ref"].split("!", 1)
    if (not sheet or not cell) and isinstance(cit.get("quote"), str):
        m = _QUOTE_REF_RE.search(cit["quote"])
        if m is not None:
            sheet = sheet or m.group("sheet").strip()
            cell = cell or m.group("cell").strip()
    return (str(sheet) if sheet else None, str(cell).upper() if cell else None)


def _collect_sheet_cells(
    locator_info: dict[str, Any], sheet_name: str
) -> dict[tuple[int, str], dict[str, Any]]:
    grid: dict[tuple[int, str], dict[str, Any]] = {}
    view = locator_info.get("view")
    if isinstance(view, dict):
        for sh in view.get("sheets") or []:
            if str(sh.get("sheet") or "") != sheet_name:
                continue
            for row in sh.get("rows") or []:
                rnum = int(row["row"])
                for cell in row.get("cells") or []:
                    col = str(cell[0])
                    literal = cell[1]
                    formula = cell[3] if len(cell) > 3 else None
                    cache_state = cell[4] if len(cell) > 4 else "not_a_formula"
                    number_format = cell[5] if len(cell) > 5 else None
                    formula_attrs = cell[6] if len(cell) > 6 else None
                    is_formula = (
                        formula is not None
                        or bool(formula_attrs)
                        or (cache_state not in {None, "not_a_formula"})
                    )
                    resolved_formula = (
                        formula
                        if formula is not None
                        else ("shared" if formula_attrs else None)
                    )
                    cached_val = (
                        literal
                        if is_formula
                        and cache_state == "cached"
                        and literal is not None
                        else None
                    )
                    grid[(rnum, col)] = {
                        "row": rnum,
                        "column": col,
                        "cell": f"{col}{rnum}",
                        "cell_ref": f"{sheet_name}!{col}{rnum}",
                        "literal_value": literal,
                        "formula": resolved_formula,
                        "cached_value": cached_val,
                        "cache_state": cache_state or "not_a_formula",
                        "number_format": number_format,
                    }
        return grid

    cell_index = locator_info.get("cell_index") or {}
    cell_items = list(cell_index.values()) if isinstance(cell_index, dict) else []
    if not cell_items:
        cell_items = list(locator_info.get("cells") or [])
    for item in cell_items:
        if not isinstance(item, dict) or str(item.get("sheet") or "") != sheet_name:
            continue
        rnum = int(item.get("row") or 0)
        col = str(item.get("column") or "")
        if not rnum or not col:
            m = _COORD_RE.fullmatch(str(item.get("cell") or ""))
            if m:
                col, rnum = m.group(1), int(m.group(2))
        if rnum and col:
            grid[(rnum, col)] = {
                "row": rnum,
                "column": col,
                "cell": f"{col}{rnum}",
                "cell_ref": f"{sheet_name}!{col}{rnum}",
                "literal_value": item.get("literal_value", item.get("literal")),
                "formula": item.get("formula"),
                "cached_value": item.get("cached_value"),
                "cache_state": item.get("cache_state") or "not_a_formula",
                "number_format": item.get("number_format"),
            }
    return grid


def build_tabular_inspector_model(
    locator_info: dict[str, Any],
    *,
    citation: dict[str, Any] | None = None,
    selected_sheet: str | None = None,
    row_radius: int = 3,
    col_radius: int = 3,
) -> dict[str, Any]:
    """Build a pure-Python read-only Tabular Source Inspector view model."""
    cit = dict(citation or locator_info.get("citation") or {})
    target_sheet, target_cell = _extract_target_sheet_cell(cit, locator_info)
    target_col: str | None = None
    target_row: int | None = None
    if target_cell:
        m = _COORD_RE.fullmatch(target_cell)
        if m:
            target_col, target_row = m.group(1), int(m.group(2))

    view = locator_info.get("view")
    raw_sheets = (
        list(view.get("sheets") or [])
        if isinstance(view, dict)
        else list(locator_info.get("sheets") or [])
    )
    available_sheets = [
        str(s.get("sheet"))
        for s in raw_sheets
        if isinstance(s, dict) and s.get("sheet")
    ]
    unselected_sheets = list(locator_info.get("unselected_sheets") or [])
    unselected_names = {
        str(s.get("sheet"))
        for s in unselected_sheets
        if isinstance(s, dict) and s.get("sheet")
    }
    table_notices = list(locator_info.get("table_notices") or [])
    if (
        isinstance(cit.get("table_notice"), dict)
        and cit["table_notice"] not in table_notices
    ):
        table_notices.append(cit["table_notice"])

    active_sheet = selected_sheet
    if active_sheet not in available_sheets:
        if target_sheet and target_sheet in available_sheets:
            active_sheet = target_sheet
        elif available_sheets:
            active_sheet = available_sheets[0]
        else:
            active_sheet = target_sheet

    grid_map = _collect_sheet_cells(locator_info, active_sheet) if active_sheet else {}
    target_cell_info = (
        grid_map.get((target_row, target_col))
        if active_sheet == target_sheet and target_row and target_col
        else None
    )

    # Determine verification status & explicit 待核对 warning reasons
    disk_file_ok = bool(locator_info.get("disk_ok", locator_info.get("ok")))
    locator_ok = bool(locator_info.get("ok"))
    verification_status = str(locator_info.get("verification_status") or "missing")
    citation_reading = str(
        locator_info.get("effective_reading") or cit.get("reading") or ""
    )
    warning_reasons: list[str] = []

    target_cell_ref_str = (
        f"{target_sheet}!{target_cell}"
        if target_sheet and target_cell
        else (cit.get("cell_ref") or target_cell or "-")
    )
    quoted_literal, quoted_formula, _, has_quote_rhs = _extract_quote_claim(
        cit.get("quote")
    )
    disk_literal = (
        target_cell_info.get("literal_value")
        if target_cell_info is not None
        else locator_info.get("disk_literal_value")
    )
    claimed_literal = (
        quoted_literal
        if has_quote_rhs
        else (
            locator_info.get("cited_literal_value")
            if locator_info.get("cited_literal_value") is not None
            else cit.get("literal_value")
        )
    )
    stored_index = locator_info.get("stored_cell_index")
    stored_target_lit = None
    if isinstance(stored_index, dict) and target_cell_ref_str in stored_index:
        st_entry = stored_index[target_cell_ref_str]
        if isinstance(st_entry, dict):
            stored_target_lit = st_entry.get("literal_value", st_entry.get("literal"))

    quote_value_conflict = bool(
        has_quote_rhs
        and disk_literal is not None
        and not _tabular_literal_matches(quoted_literal, disk_literal)
    )
    cit_lit_conflict = bool(
        cit.get("literal_value") is not None
        and disk_literal is not None
        and not _tabular_literal_matches(str(cit["literal_value"]), disk_literal)
    )
    stored_index_conflict = bool(
        stored_target_lit is not None
        and disk_literal is not None
        and not _tabular_literal_matches(str(stored_target_lit), disk_literal)
    )
    formula_conflict = False
    if target_cell_info is not None and target_cell_info.get("formula") is not None:
        live_formula = str(target_cell_info["formula"]).lstrip("=")
        if quoted_formula is not None:
            formula_conflict |= str(quoted_formula).lstrip("=") != live_formula
        if cit.get("formula") is not None:
            formula_conflict |= str(cit["formula"]).lstrip("=") != live_formula

    value_mismatch = (
        verification_status == "value_mismatch"
        or quote_value_conflict
        or cit_lit_conflict
        or stored_index_conflict
        or formula_conflict
    )
    if value_mismatch:
        if verification_status == "verified":
            verification_status = "value_mismatch"
        citation_reading = "tabular-cell-mismatch"

    if verification_status == "sha256_mismatch":
        warning_reasons.append(
            "待核对：附件文件或其登记回执的 SHA-256 与历史记录不一致，禁止自动采信。"
        )
    elif verification_status == "missing_receipt":
        warning_reasons.append(
            "待核对：附件缺少 .attachment.json / .standalone.json 登记回执，无法校验来源。"
        )
    elif verification_status == "oversized":
        warning_reasons.append(
            "待核对：工作簿或表格超过资源读取上限，未生成完整单元格视图，请直接核对原附件。"
        )
    elif verification_status == "value_mismatch":
        if (
            claimed_literal is not None
            and disk_literal is not None
            and str(claimed_literal) != str(disk_literal)
        ):
            warning_reasons.append(
                f"待核对：模型/引用声称值（{claimed_literal}）与不可变原工作簿 {target_cell_ref_str} 原始字面值（{disk_literal}）不一致，禁止标为定位一致。"
            )
        else:
            warning_reasons.append(
                "待核对：引用摘录或历史索引记录的字面值/公式与不可变原工作簿单元格不一致，禁止标为定位一致。"
            )
    elif not disk_file_ok or not locator_ok or verification_status == "missing":
        warning_reasons.append(
            "待核对：未在文库中定位到匹配的不可变表格 SI 原件（可能已删除或未绑定）。"
        )

    if (
        citation_reading in {"tabular-cell-mismatch", "tabular-value-mismatch"}
        and verification_status != "value_mismatch"
    ):
        warning_reasons.append(
            "待核对：引用摘录的字面值或公式与不可变表格单元格记录不一致。"
        )
    elif citation_reading == "tabular-cell-unverified":
        warning_reasons.append(
            "待核对：引用单元格为空白、缺失缓存值或未能唯一绑定目标工作表坐标。"
        )

    if target_sheet and target_sheet in unselected_names:
        warning_reasons.append(
            f"待核对：工作表 {target_sheet} 未纳入本次读取范围（unselected_sheets）。"
        )
    elif (
        target_sheet
        and available_sheets
        and target_sheet not in available_sheets
        and not table_notices
    ):
        warning_reasons.append(f"待核对：工作簿中未找到目标工作表 {target_sheet}。")
    elif (
        disk_file_ok
        and active_sheet == target_sheet
        and target_row
        and target_col
        and target_cell_info is None
    ):
        warning_reasons.append(
            f"待核对：目标单元格 {active_sheet}!{target_cell} 在已读取工作表中为空或不存在。"
        )

    for notice in table_notices:
        detail = str(notice.get("detail") or "").strip()
        sheets_str = ", ".join(str(s) for s in (notice.get("available_sheets") or []))
        msg = f"表格范围提示（{notice.get('filename', 'SI')} · {notice.get('reason', 'limit')}）"
        if sheets_str:
            msg += f"：可用工作表 [{sheets_str}]"
        if detail:
            msg += f" — {detail}"
        if msg not in warning_reasons:
            warning_reasons.append(msg)

    locator_matched = (
        locator_ok
        and disk_file_ok
        and not value_mismatch
        and verification_status == "verified"
        and citation_reading in {"", "tabular-cell-located"}
        and not (target_sheet and target_sheet in unselected_names)
        and (target_cell_info is not None or not (target_row and target_col))
    )
    needs_review = bool(warning_reasons) or not locator_matched

    # Build surrounding grid context
    all_rows = sorted({r for r, _ in grid_map})
    all_cols = sorted({c for _, c in grid_map}, key=_col_index)
    if active_sheet == target_sheet and target_row is not None:
        win_rows = [r for r in all_rows if abs(r - target_row) <= row_radius]
        if 1 in all_rows and 1 not in win_rows:
            win_rows = [1, *win_rows]
    else:
        win_rows = all_rows[: max(1, row_radius * 2 + 1)]

    if active_sheet == target_sheet and target_col is not None:
        t_cidx = _col_index(target_col)
        win_cols = [c for c in all_cols if abs(_col_index(c) - t_cidx) <= col_radius]
        if "A" in all_cols and "A" not in win_cols:
            win_cols = ["A", *win_cols]
    else:
        win_cols = all_cols[: max(1, col_radius * 2 + 2)]

    grid_rows: list[dict[str, Any]] = []
    for rnum in win_rows:
        row_cells = []
        for col in win_cols:
            cinfo = grid_map.get((rnum, col))
            lit = cinfo.get("literal_value") if cinfo else None
            formula = cinfo.get("formula") if cinfo else None
            cache_state = cinfo.get("cache_state") if cinfo else None
            if lit is not None and lit != "":
                disp = str(lit)
            elif formula is not None:
                disp = f"={formula} [cache={cache_state}]"
            else:
                disp = ""
            is_target = bool(
                active_sheet == target_sheet
                and target_row == rnum
                and target_col == col
            )
            row_cells.append(
                {
                    "column": col,
                    "coord": f"{col}{rnum}",
                    "cell_ref": f"{active_sheet}!{col}{rnum}"
                    if active_sheet
                    else f"{col}{rnum}",
                    "display": disp,
                    "formula": formula,
                    "cache_state": cache_state,
                    "is_target": is_target,
                }
            )
        grid_rows.append(
            {
                "row": rnum,
                "is_header": rnum == 1,
                "is_target_row": bool(
                    active_sheet == target_sheet and target_row == rnum
                ),
                "cells": row_cells,
            }
        )

    # Target cell detail summary
    cell_lit = (
        target_cell_info.get("literal_value")
        if target_cell_info
        else cit.get("literal_value")
    )
    cell_formula = (
        target_cell_info.get("formula") if target_cell_info else cit.get("formula")
    )
    cell_cached = (
        target_cell_info.get("cached_value")
        if target_cell_info
        else cit.get("cached_value")
    )
    cell_cache_state = (
        target_cell_info.get("cache_state")
        if target_cell_info
        else cit.get("cache_state")
    )
    formula_note = None
    if cell_formula is not None:
        formula_note = (
            f"公式 ={cell_formula}；缓存状态={cell_cache_state or 'unknown'}"
            + (f"；缓存值={cell_cached}" if cell_cached is not None else "；无缓存值")
            + "（AN 仅保留原公式与既有缓存，不重算，不保证公式或科学内容正确）"
        )

    return {
        "parent_title": locator_info.get("parent_title") or "未知父文献",
        "parent_doi": locator_info.get("parent_doi") or "未提供 DOI",
        "parent_paper_id": locator_info.get("parent_paper_id") or "",
        "attachment_id": locator_info.get("attachment_id") or "-",
        "attachment_filename": locator_info.get("attachment_filename") or "SI 表格附件",
        "attachment_sha256": locator_info.get("attachment_sha256") or "-",
        "receipt_sha256": locator_info.get("receipt_sha256") or "-",
        "resolved_via_rename": bool(locator_info.get("resolved_via_rename")),
        "resolved_path": locator_info.get("resolved_path"),
        "verification_status": verification_status,
        "disk_ok": disk_file_ok,
        "citation_reading": citation_reading or "tabular-cell-unverified",
        "locator_badge": "定位一致" if locator_matched else "待核对",
        "needs_review": needs_review,
        "warning_reasons": warning_reasons,
        "scientific_support": str(
            cit.get("scientific_support")
            or locator_info.get("scientific_support")
            or "not-verified"
        ),
        "scientific_notice": (
            "科学结论待人工确认：定位一致仅核实不可变表格来源与单元格坐标/字面值，不代表科学结论已核实。"
        ),
        "quote": cit.get("quote"),
        "cited_literal_value": claimed_literal,
        "disk_literal_value": disk_literal,
        "available_sheets": available_sheets,
        "unselected_sheets": unselected_sheets,
        "active_sheet": active_sheet,
        "target_sheet": target_sheet,
        "target_cell": target_cell,
        "target_cell_ref": target_cell_ref_str,
        "cell_detail": {
            "literal_value": cell_lit,
            "cited_literal_value": claimed_literal,
            "formula": cell_formula,
            "cached_value": cell_cached,
            "cache_state": cell_cache_state,
            "formula_note": formula_note,
            "number_format": (
                target_cell_info.get("number_format") if target_cell_info else None
            ),
        },
        "grid_columns": win_cols,
        "grid_rows": grid_rows,
        "table_notices": table_notices,
        "warnings": list(locator_info.get("warnings") or []),
    }


def render_tabular_reader(
    ctx,
    locator_info: dict[str, Any],
    *,
    citation: dict[str, Any] | None = None,
    title: str | None = None,
    container=None,
):
    """Render the read-only Tabular Source Inspector inside the right verification pane."""
    from nicegui import ui

    initial_model = build_tabular_inspector_model(locator_info, citation=citation)
    view_state: dict[str, Any] = {"sheet": initial_model["active_sheet"]}

    def content():
        model = build_tabular_inspector_model(
            locator_info,
            citation=citation,
            selected_sheet=view_state["sheet"],
        )
        with ui.row().classes(
            "w-full items-start justify-between gap-2 pb-2 border-b border-[var(--an-border-hairline)]"
        ):
            with ui.column().classes("gap-0.5 min-w-0 grow"):
                ui.label(title or f"表格 SI · {model['attachment_filename']}").classes(
                    "font-bold text-[15px] leading-snug an-serif"
                )
                ui.label(
                    f"所属父文献：{model['parent_title']} · DOI: {model['parent_doi']}"
                ).classes("an-muted text-xs")
                ui.label(
                    f"附件：{model['attachment_filename']} · SHA-256: {model['attachment_sha256']}"
                ).classes("an-muted text-[11px] an-mono break-all")
                if model["receipt_sha256"] and model["receipt_sha256"] != "-":
                    ui.label(
                        f"登记回执 SHA-256: {model['receipt_sha256']}"
                        + (
                            "（已按不可变指纹追踪改名/移动后位置）"
                            if model["resolved_via_rename"]
                            else ""
                        )
                    ).classes("an-muted text-[11px] an-mono break-all")

        # Locator vs scientific support distinction chips
        with ui.row().classes("w-full items-center gap-2 flex-wrap"):
            loc_tone = (
                "tone-danger"
                if model["verification_status"] in {"sha256_mismatch", "value_mismatch"}
                else ("tone-warn" if model["needs_review"] else "tone-source")
            )
            with ui.element("span").classes(f"an-status-chip {loc_tone}"):
                ui.element("span").classes("an-status-dot").props("aria-hidden=true")
                ui.label(
                    f"定位核验：{model['locator_badge']}（{model['citation_reading']}）"
                )
            with ui.element("span").classes("an-status-chip tone-human"):
                ui.element("span").classes("an-status-dot").props("aria-hidden=true")
                ui.label("科学结论待人工确认（not-verified）")

        ui.label(model["scientific_notice"]).classes("an-info-banner w-full")

        if model["warning_reasons"]:
            with ui.element("div").classes("an-warn-banner w-full flex flex-col gap-1"):
                ui.label("待核对提示").classes("font-semibold text-xs")
                for reason in model["warning_reasons"]:
                    ui.label(reason).classes("text-xs")

        if model["quote"]:
            ui.label(f"引用原文摘录：{model['quote']}").classes("an-quote-block w-full")

        # Highlighted cell card
        detail = model["cell_detail"]
        with ui.element("div").classes(
            "an-inset-panel w-full flex flex-col gap-1.5 text-xs"
        ):
            with ui.row().classes(
                "w-full items-center justify-between gap-2 flex-wrap"
            ):
                ui.label(f"目标单元格：{model['target_cell_ref']}").classes(
                    "font-semibold an-mono text-[13px]"
                )
                if detail["number_format"]:
                    ui.label(f"格式：{detail['number_format']}").classes("an-meta-pill")
            lit_disp = (
                repr(detail["literal_value"])
                if detail["literal_value"] == ""
                else str(detail["literal_value"])
                if detail["literal_value"] is not None
                else "（空 / 无缓存值）"
            )
            ui.label(f"原始字面值（不可变原表）：{lit_disp}").classes(
                "font-medium an-mono"
            )
            cited_val = model.get("cited_literal_value")
            if (
                cited_val is not None
                and detail["literal_value"] is not None
                and str(cited_val) != str(detail["literal_value"])
            ):
                ui.label(
                    f"模型回答/引用声称值：{cited_val}（与原工作簿 {detail['literal_value']} 不一致，待人工核对）"
                ).classes("font-semibold an-mono text-negative")
            if detail["formula_note"]:
                ui.label(detail["formula_note"]).classes("an-muted text-[11px]")

        # Sheet selector & surrounding grid
        if model["available_sheets"]:
            with ui.row().classes(
                "w-full items-center justify-between gap-2 flex-wrap"
            ):
                ui.select(
                    model["available_sheets"],
                    value=model["active_sheet"],
                    label="工作表（Sheet）",
                    on_change=lambda e: (
                        view_state.__setitem__("sheet", e.value),
                        grid_area.refresh(),
                    ),
                ).props("outlined dense").classes("min-w-[180px]")
                if model["unselected_sheets"]:
                    unsel = ", ".join(
                        str(s.get("sheet") or "") for s in model["unselected_sheets"]
                    )
                    ui.label(f"未选入工作表：{unsel}").classes("an-muted text-[11px]")

        @ui.refreshable
        def grid_area():
            cur = build_tabular_inspector_model(
                locator_info,
                citation=citation,
                selected_sheet=view_state["sheet"],
            )
            if not cur["grid_rows"] or not cur["grid_columns"]:
                ui.label("当前工作表无可显示的单元格上下文网格。").classes(
                    "an-muted text-xs py-2"
                )
                return
            ui.label(f"只读邻近网格上下文（工作表：{cur['active_sheet']}）").classes(
                "an-section-kicker pt-1"
            )
            with ui.scroll_area().classes("w-full max-h-[42vh] an-scroll-soft"):
                with ui.element("table").classes(
                    "w-full border-collapse text-xs an-tabular"
                ):
                    with ui.element("thead"):
                        with ui.element("tr").classes("bg-[var(--an-bg-subtle)]"):
                            with ui.element("th").classes(
                                "border border-[var(--an-border-subtle)] px-2 py-1 text-left an-mono an-muted"
                            ):
                                ui.label("行\\列")
                            for col in cur["grid_columns"]:
                                with ui.element("th").classes(
                                    "border border-[var(--an-border-subtle)] px-2 py-1 text-left an-mono"
                                ):
                                    ui.label(col)
                    with ui.element("tbody"):
                        for r in cur["grid_rows"]:
                            row_cls = (
                                "bg-[var(--an-bg-subtle)]" if r["is_target_row"] else ""
                            )
                            with ui.element("tr").classes(row_cls):
                                with ui.element("td").classes(
                                    "border border-[var(--an-border-subtle)] px-2 py-1 font-semibold an-mono an-muted"
                                ):
                                    ui.label(str(r["row"]))
                                for cell in r["cells"]:
                                    cell_cls = (
                                        "border-2 border-[var(--an-primary)] bg-[var(--an-bg-hover)] font-semibold px-2 py-1 an-mono"
                                        if cell["is_target"]
                                        else "border border-[var(--an-border-subtle)] px-2 py-1 an-mono"
                                    )
                                    with ui.element("td").classes(cell_cls):
                                        ui.label(cell["display"] or "—")

        grid_area()

        if model["warnings"]:
            with ui.expansion("工作簿结构诊断与提醒", icon="info").classes(
                "an-advanced-panel w-full mt-1"
            ):
                with ui.column().classes("p-3 gap-1 text-xs"):
                    for w in model["warnings"]:
                        ui.label(w).classes("an-muted an-mono")

        json_view(
            {
                "attachment_id": model["attachment_id"],
                "attachment_filename": model["attachment_filename"],
                "attachment_sha256": model["attachment_sha256"],
                "receipt_sha256": model["receipt_sha256"],
                "verification_status": model["verification_status"],
                "citation_reading": model["citation_reading"],
                "scientific_support": model["scientific_support"],
                "target_cell_ref": model["target_cell_ref"],
                "cell_detail": model["cell_detail"],
                "table_notices": model["table_notices"],
            },
            label="表格溯源元数据（专家）",
        )

    if container is not None:
        container.clear()
        with container:
            content()
        return None

    with (
        ui.dialog() as dialog,
        ui.card().classes("an-modal-card w-[980px] max-w-[96vw] p-5 gap-3"),
    ):
        content()
        with ui.row().classes("w-full justify-end mt-2"):
            ui.button("关闭", on_click=dialog.close).props("flat")
    dialog.open()
    return dialog
